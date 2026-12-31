import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta, timezone
from html import unescape
from hashlib import sha256
from http.client import HTTPException
import ipaddress
from itertools import islice, zip_longest
import json
import msvcrt
import os
from pathlib import Path
import re
import subprocess
import sys
from time import monotonic, sleep
import unicodedata
from urllib.error import HTTPError
from urllib.parse import parse_qsl, quote, unquote, urlencode, urljoin, urlsplit
from urllib.request import Request, urlopen

from imageio_ffmpeg import get_ffmpeg_exe


ROOT = Path(__file__).resolve().parent
STATE = ROOT / ".state"
KINDS = ("live", "vod")
OUTPUTS = ("live.m3u", "live.txt", "vod.m3u", "catalog.json", "tivplay.json", "tivplay.m3u",
           "vod-progress.json", "README.md")
BEIJING_TIME = timezone(timedelta(hours=8))
MAX_FEED_BYTES = 4 * 1024 * 1024
FEED_CACHE_MAX_AGE = timedelta(days=7)
VOD_VERIFICATION_MAX_AGE = timedelta(days=7)
LIVE_VERIFICATION_MAX_AGE = timedelta(hours=48)
TIVPLAY_IMPORT_LIMIT = 1_000
TIVPLAY_OUTPUTS = ("tivplay.m3u", "tivplay.json")
ZENTV_CHANNELS = "https://raw.githubusercontent.com/27Aaron/ZenTV/HEAD/app/src/main/assets/channels.json"
ZENTV_ALIASES = {
    "CGTN法语频道": "CGTN 法语", "CGTN俄语频道": "CGTN 俄语",
    "CGTN阿拉伯语频道": "CGTN 阿语", "CGTN西班牙语频道": "CGTN 西语",
    "CGTN外语纪录频道": "CGTN 纪录", "中国教育电视台1频道": "CETV-1",
    "CCTV8K": "CCTV-8K",
}
SATELLITE_GROUP = "卫视频道"
MAINLAND_GROUPS = {
    "国产剧", "大陆剧", "国产电视剧", "中国大陆剧", "大陆综艺", "中国综艺", "国产综艺",
    "国产动漫", "中国动漫", "大陆动漫",
}
MAINLAND_AREAS = {"大陆", "中国大陆", "中国内地", "内地", "中国"}
PRIVATE_QUERY_KEYS = {
    "access_token", "auth", "authorization", "expires", "key", "password",
    "signature", "sig", "token",
}
ADULT_METADATA = re.compile(
    r"成人|色情|情色|限制級|限制级|深夜福利|伦理片|倫理片|擦边短剧|里番|裏番|无码|無碼|"
    r"(?<![a-z0-9])(?:adult|adults|nsfw|xxx|porn\w*|erotic\w*|hentai|18\s*\+|r18|jav|"
    r"playboy|penthouse|hustler|brazzers|red[\W_]*light)(?![a-z0-9])",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Stream:
    kind: str
    name: str
    url: str
    source: str
    tvg_id: str = ""
    group: str = ""
    tvg_name: str = ""
    verified_at: str = ""
    area: str = ""
    checked_at: str = ""
    title: str = ""


def is_adult(*fields):
    return any(ADULT_METADATA.search(unicodedata.normalize("NFKC", unescape(unquote(field)))) for field in fields)


def channel_key(label):
    label = unicodedata.normalize("NFKC", label).casefold().strip()
    label = re.sub(r"\[[^]]*\]|\((?:\d{3,4}p|4k|8k|hd|sd)\)", "", label)
    if re.fullmatch(r"cctv[\s_-]*4k", label):
        return "cctv4k"
    label = re.sub(r"[\s_-]*(?:\d{3,4}p|4k|8k|hd|sd|高清|超清|标清)$", "", label.strip())
    return re.sub(r"[\s_\-‐–]+", "", label)


def channel_rules():
    groups = json.loads((ROOT / "channels.json").read_text(encoding="utf-8"))
    aliases = {}
    order = {}
    for group, channels in groups.items():
        for name, other_names in channels.items():
            order[name] = len(order)
            for alias in (name, *other_names):
                key = channel_key(alias)
                if key in aliases and aliases[key] != (group, name):
                    raise ValueError(f"ambiguous channel alias: {alias}")
                aliases[key] = (group, name)
    return aliases, order


def approved_stream(stream, aliases, key=channel_key):
    if is_adult(stream.name, stream.tvg_id, stream.tvg_name, stream.group, stream.source, stream.url):
        return None
    if stream.kind == "vod":
        return stream
    match = aliases.get(key(stream.name)) or aliases.get(key(stream.tvg_id))
    if match is None:
        return None
    group, name = match
    return replace(stream, name=name, group=group, tvg_id=name, tvg_name="")


def tivplay_compatible(stream):
    parts = urlsplit(stream.url)
    return parts.scheme == "https" and not parts.fragment and len(stream.url) <= 2048


def mainland_vod(area, group):
    regions = re.split(r"[\s、,，/／;；|]+", unicodedata.normalize("NFKC", area))
    return any(region in MAINLAND_AREAS for region in regions) or (not area and group in MAINLAND_GROUPS)


def live_candidates(entries, upgrade_hosts):
    secure = []
    fallback = []
    for stream in entries:
        if tivplay_compatible(stream):
            secure.append(stream)
            continue
        fallback.append(stream)
        parts = urlsplit(stream.url)
        if parts.scheme == "http" and parts.netloc in upgrade_hosts:
            secure.append(replace(stream, url=parts._replace(scheme="https").geturl()))
    return secure + fallback


def public_http_url(url):
    try:
        parts = urlsplit(url)
        host = parts.hostname
        if parts.scheme not in {"http", "https"} or not host or parts.username is not None:
            return False
        if any(char.isspace() or ord(char) < 32 for char in url):
            return False
        host = host.rstrip(".")
        if host == "localhost" or host.endswith((".localhost", ".local", ".internal")):
            return False
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            if "." not in host or re.fullmatch(r"[0-9.]+", host):
                return False
        else:
            if not address.is_global or address.is_multicast:
                return False
        return not any(
            key.casefold() in PRIVATE_QUERY_KEYS or key.casefold().startswith(("x-amz-", "x-goog-"))
            for key, _ in parse_qsl(parts.query)
        )
    except ValueError:
        return False


def read_feed(url):
    request = Request(url, headers={"User-Agent": "StreamCatalogue/1.0"})
    for attempt in range(3):
        try:
            with urlopen(request, timeout=12) as response:
                body = response.read(MAX_FEED_BYTES + 1)
                if len(body) > MAX_FEED_BYTES:
                    raise ValueError("feed exceeds size limit")
                return response.url, body.decode("utf-8-sig")
        except OSError as error:
            if attempt == 2 or (isinstance(error, HTTPError) and 400 <= error.code < 500 and error.code != 429):
                raise
            sleep(attempt + 1)


def parse_m3u(content):
    lines = content.lstrip().splitlines()
    if not lines or not lines[0].startswith("#EXTM3U"):
        raise ValueError("missing M3U header")
    entry = None
    for line in lines[1:]:
        line = line.strip()
        if line.startswith("#EXTINF:"):
            separator = next(
                (match.start() for match in re.finditer(r'"[^"]*"|,', line) if match[0] == ","),
                None,
            )
            entry = None
            if separator is not None:
                attributes = {
                    item[1]: item[2] if item[2] is not None else item[3].strip()
                    for item in re.finditer(
                        r'([\w-]+)=(?:"([^"]*)"|([^"]*?)(?=\s+[\w-]+=|$))',
                        line[:separator],
                    )
                }
                entry = (
                    line[separator + 1:].strip(),
                    attributes.get("tvg-id", ""),
                    attributes.get("group-title", ""),
                    attributes.get("tvg-name", ""),
                )
        elif line.startswith("#EXTGRP:") and entry is not None:
            title, tvg_id, group, tvg_name = entry
            entry = (title, tvg_id, f"{group} {line[8:]}", tvg_name)
        elif line and not line.startswith("#") and entry is not None:
            yield *entry, line
            entry = None


def parse_iptv_txt(content):
    group = ""
    for line in content.splitlines():
        title, separator, url = line.partition(",")
        url = url.strip()
        if url.casefold() == "#genre#":
            group = title.strip()
        elif separator and url:
            yield title.strip(), "", group, "", url


def listed_url(source):
    if "index_url" not in source:
        return source["url"]
    _, index = read_feed(source["index_url"])
    links = {
        quote(unquote(link), safe=":/@+")
        for link in re.findall(r'https://[^\s<>"\]\[|)]+', index)
        if re.fullmatch(source["index_link"], unquote(link))
    }
    if not links:
        raise ValueError("no approved subscription link in upstream index")
    return max(links)


def cms_streams(item, source):
    title = str(item.get("vod_name") or "").strip()
    group = str(item.get("type_name") or "").strip()
    area = str(item.get("vod_area") or "").strip()
    labels = [str(item.get(key) or "") for key in (
        "vod_sub", "vod_class", "vod_tag", "vod_remarks", "vod_play_from", "vod_play_note",
    )]
    if not title or not mainland_vod(area, group) or group in {"伦理", "倫理", "福利", "写真", "福利片", "伦理片", "倫理片"}:
        return []
    if is_adult(title, group, *labels):
        return []

    streams = []
    for line in str(item.get("vod_play_url") or "").split("$$$"):
        for entry in line.split("#"):
            episode, delimiter, url = entry.partition("$")
            if not delimiter:
                url, episode = episode, ""
            url = unescape(url.strip())
            episode = episode.strip()
            if not public_http_url(url) or is_adult(episode, url):
                continue
            name = f"{title} {episode}" if episode and episode != "正片" else title
            stream = Stream("vod", name, url, source, group=group, area=area, title=title)
            if tivplay_compatible(stream):
                streams.append(stream)
    streams.sort(key=lambda stream: not urlsplit(stream.url).path.lower().endswith((".m3u8", ".mp4", ".mpd")))
    return streams


def cms_request(url, **params):
    separator = "&" if "?" in url else "?"
    _, body = read_feed(f"{url}{separator}{urlencode(params)}")
    data = json.loads(body)
    if not isinstance(data, dict) or not isinstance(data.get("list"), list):
        raise ValueError("invalid Apple CMS response")
    return data


def cms_page(source, page, category=None, hours=None):
    params = {"ac": "detail", "pg": page}
    if category:
        params["t"] = category
    if hours:
        params["h"] = hours
    data = cms_request(source["url"], **params)
    shows = [cms_streams(item, source["name"]) for item in data["list"] if isinstance(item, dict)]
    streams = {stream.url: stream for batch in zip_longest(*shows) for stream in batch if stream is not None}
    return list(streams.values()), max(1, int(data.get("pagecount") or 1))


def collect_cms(source, progress, known, budget):
    categories = source.get("categories", {})
    keys = ["all", *categories]
    states = {key: progress.get(key, [1, 0]) for key in keys}
    candidates = {}
    errors = []
    # Walk the general library and the mainland categories independently so older titles get turns.
    for key in keys:
        page, offset = states[key]
        remaining = budget // len(keys)
        for _ in range(3):
            try:
                streams, last_page = cms_page(source, page, categories.get(key))
            except (OSError, ValueError, TypeError) as error:
                errors.append(f"{key}/{page}: {error}")
                break
            unseen = [stream for stream in streams[offset:] if stream.url not in known and stream.url not in candidates]
            selected = unseen[:remaining]
            candidates.update((stream.url, stream) for stream in selected)
            remaining -= len(selected)
            if len(unseen) > len(selected):
                offset = next(i for i, stream in enumerate(streams) if stream.url == unseen[len(selected)].url)
                break
            page, offset = (page + 1 if page < last_page else 1), 0
            if page == 1 or not remaining:
                break
        states[key] = [page, offset]
    try:
        recent, _ = cms_page(source, 1, hours=48)
    except (OSError, ValueError, TypeError) as error:
        errors.append(f"recent: {error}")
    else:
        recent = [stream for stream in recent if stream.url not in known and stream.url not in candidates]
        candidates.update((stream.url, stream) for stream in recent[:budget // 5])
    return list(candidates.values()), states, errors


def collect(source):
    name, kind = (source[key] for key in ("name", "kind"))
    url = listed_url(source)
    format_name = source["format"]
    selectors = [value.casefold() for value in source.get("match", [])]
    excluded = [value.casefold() for value in source.get("exclude", [])]
    if kind not in KINDS or not public_http_url(url):
        raise ValueError("invalid category or source URL")
    if format_name == "direct":
        return [Stream(kind, name, url, source.get("group", name))]
    base, content = read_feed(url)
    if format_name == "m3u":
        entries = parse_m3u(content)
    elif format_name == "iptv-txt":
        entries = parse_iptv_txt(content)
    elif format_name == "media3":
        entries = (
            (f'{group["name"]} / {sample["name"]}', "", group["name"], "", sample["uri"])
            for group in json.loads(content)
            for sample in group.get("samples", [])
            if "uri" in sample and "drm_scheme" not in sample
        )
    else:
        raise ValueError(f"unsupported source format {format_name}")

    candidates = []
    for title, tvg_id, group, tvg_name, entry_url in entries:
        label = f"{title} {tvg_id}".casefold()
        if selectors and not any(value in label for value in selectors):
            continue
        if any(value in label for value in excluded):
            continue
        entry_url = urljoin(base, entry_url)
        if title and public_http_url(entry_url) and not is_adult(title, tvg_id, group, tvg_name, entry_url):
            candidates.append(Stream(kind, title, entry_url, name, tvg_id, group, tvg_name))
    if not candidates:
        raise ValueError("no matching public streams in feed")
    return candidates


def probe(stream, ffmpeg, timeout):
    command = [
        ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin",
        "-protocol_whitelist", "http,https,tcp,tls,crypto",
        "-rw_timeout", "7000000", "-i", stream.url,
        "-map", "0:v:0", "-an", "-sn", "-dn", "-t", "2",
        "-progress", "pipe:1", "-f", "null", "-",
    ]
    try:
        result = subprocess.run(command, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return "timeout"
    frames = re.findall(rb"(?m)^frame=\s*(\d+)", result.stdout)
    elapsed = re.findall(rb"(?m)^out_time_us=(\d+)", result.stdout)
    if result.returncode == 0 and frames and elapsed and int(frames[-1]) >= 12 and int(elapsed[-1]) >= 1_800_000:
        return "ok"
    status = re.search(rb"(?:HTTP error|Server returned)\s+(\d{3})", result.stderr, re.IGNORECASE)
    if status:
        return "http_" + status[1].decode("ascii")
    if re.search(rb"timed?\s*out|connection (?:reset|refused)|could not resolve", result.stderr, re.IGNORECASE):
        return "connection_failed"
    return "decode_failed"


def write_atomic(path, text):
    pending = path.with_suffix(path.suffix + ".tmp")
    pending.write_text(text, encoding="utf-8", newline="\n")
    pending.replace(path)


def json_text(value):
    return json.dumps(value, ensure_ascii=False, indent=2) + "\n"


def update_readme(finished_at):
    path = ROOT / "README.md"
    original = path.read_text(encoding="utf-8")
    timestamp = finished_at.astimezone(BEIJING_TIME).strftime("%Y-%m-%d %H:%M:%S")
    updated, count = re.subn(
        r"(?m)^\*\*更新时间\*\* [^\n]*$",
        f"**更新时间** {timestamp}（北京时间）",
        original,
    )
    if count != 1:
        raise ValueError("README.md must contain one '更新时间' line")
    if updated != original:
        write_atomic(path, updated)


def write_m3u(filename, streams):
    lines = ["#EXTM3U"]
    for stream in streams:
        title = " ".join(stream.name.split())
        tvg_id = stream.tvg_id.replace('"', "").replace("\r", "").replace("\n", "")
        attribute = f' tvg-id="{tvg_id}"' if tvg_id else ""
        group = " ".join((stream.group or stream.source).replace('"', "").split())
        lines.extend((f'#EXTINF:-1{attribute} group-title="{group}",{title}', stream.url))
    write_atomic(ROOT / filename, "\n".join(lines) + "\n")


def tivplay_key(label):
    # Preserve the standalone 8K service while still merging CCTV16(4K).
    return "cctv8k" if re.fullmatch(r"cctv[\s_-]*8k", label.strip(), re.I) else channel_key(label)


def zentv_rules(aliases, order):
    # ZenTV ships [name, pid, cnlid], not durable media URLs.
    cache = STATE / "zentv-channels.json"
    for origin in ("upstream", "cache"):
        try:
            body = read_feed(ZENTV_CHANNELS)[1] if origin == "upstream" else cache.read_text(encoding="utf-8")
            data = json.loads(body)
            if not all(isinstance(data[group], list) and data[group] for group in ("央视", "卫视")):
                raise ValueError("unexpected ZenTV channel groups")
            targets = {}
            for group in ("央视", "卫视"):
                for row in data[group]:
                    if not isinstance(row, list) or len(row) < 3:
                        raise ValueError("unexpected ZenTV channel record")
                    label, pid, cnlid = map(str, row[:3])
                    if not pid.isdecimal() or not cnlid.isdecimal() or is_adult(label):
                        continue
                    name = ZENTV_ALIASES.get(label, label)
                    match = aliases.get(tivplay_key(name))
                    if name in {"CCTV-8K", "CETV-1", "国学频道"}:
                        match = ("央视频道" if name == "CCTV-8K" else "地方频道", name)
                    if match:
                        targets.setdefault(match, set()).update({tivplay_key(label), tivplay_key(name), pid, cnlid})
            if not targets:
                raise ValueError("empty ZenTV channel mapping")
        except (OSError, HTTPException, ValueError, KeyError, TypeError):
            continue
        if origin == "upstream":
            write_atomic(cache, body)
        for match, keys in targets.items():
            order.setdefault(match[1], len(order))
            for key in keys:
                aliases.setdefault(key, match)
        return {name for _, name in targets}, f"{origin} {sha256(body.encode()).hexdigest()[:12]}"
    return set(), "unavailable"


def tivplay_channel(entry, aliases):
    if not tivplay_compatible(entry) or not public_http_url(entry.url):
        return None
    stream = approved_stream(entry, aliases, tivplay_key)
    if not stream:
        return None
    parts = urlsplit(stream.url)
    host = parts.hostname
    if any(k.lower() in {"msisdn", "securitykey", "client_ip"} for k, _ in parse_qsl(parts.query)):
        return None
    if host == "espanol-liveali.cgtn.com" and stream.name != "CGTN 西语":
        return None
    # These upstream labels have been checked against the actual station logos.
    if host == "shangyan-livod-cdn.cmsrict.com" and parts.path.startswith("/gitv_live/G_SHANXI-HQ/"):
        return replace(stream, name="陕西卫视", tvg_id="陕西卫视", group=SATELLITE_GROUP)
    if host in {"www.yangshipin.cn", "player.cntv.cn", "m1b2.worldcast.tv"}:
        return None
    if host == "event.pull.hebtv.com" and parts.path.startswith("/jishi/cp"):
        return None
    if stream.name == "CCTV-2" and host == "p2.bdstatic.com":
        return None
    if stream.name == "CETV-1" and parts.path == "/hls/wcetv318.m3u8":
        return None
    if stream.group == SATELLITE_GROUP:
        if host == "l.cztvcloud.com" and stream.name != "浙江卫视":
            return None
        if host == "stream2.jlntv.cn" and stream.name not in {"吉林卫视", "延边卫视"}:
            return None
    return stream


def tivplay_probe(stream, ffmpeg, timeout):
    # The APK resolves the URL before playback and rejects HTTP redirects.
    started = monotonic()
    try:
        with urlopen(Request(stream.url, headers={"User-Agent": "okhttp/4.12.0"}), timeout=6) as response:
            if not response.url.startswith("https://") or not public_http_url(response.url):
                return None
            prefix = response.read(64).lstrip().lower()
            if not prefix or prefix.startswith((b"<!doctype", b"<html", b"{")):
                return None
    except (OSError, HTTPException, ValueError):
        return None
    if probe(stream, ffmpeg, timeout) != "ok":
        return None
    return monotonic() - started


def tivplay_live(catalogue, config, feeds, executor, ffmpeg):
    aliases, order = channel_rules()
    targets, version = zentv_rules(aliases, order)
    hosts = set(config["live_https_upgrade_hosts"]) | {"go.kdsvip.top", "k.061899.xyz"}
    candidates = {}
    previous = ROOT / "tivplay.json"
    saved = json.loads(previous.read_text(encoding="utf-8"))["live"] if previous.exists() else []
    for entry in [*catalogue["live"], *(Stream("live", source="TivPlay", **s) for s in saved)]:
        stream = tivplay_channel(entry, aliases)
        if stream:
            candidates.setdefault(stream.url, stream)
    # Look beyond the general per-feed limits for channels in the ZenTV asset.
    extra = Counter()
    for entries in feeds:
        for entry in live_candidates(entries, hosts):
            parts = urlsplit(entry.url)
            if entry.url in candidates:
                continue
            stream = tivplay_channel(entry, aliases)
            if not stream or (stream.name not in targets and stream.group != SATELLITE_GROUP):
                continue
            if extra[stream.name] >= 4 and parts.hostname not in {"shangyan-livod-cdn.cmsrict.com", "k.061899.xyz", "cdn6.bkpcp.top"}:
                continue
            candidates[stream.url] = stream
            extra[stream.name] += 1

    checks = [(s, executor.submit(tivplay_probe, s, ffmpeg, config["timeout_seconds"]))
              for s in candidates.values()]
    best = {}
    for stream, check in checks:
        elapsed = check.result()
        if elapsed is None:
            continue
        # Avoid short-lived signed links when an unsigned stream plays.
        query = {key.lower() for key, _ in parse_qsl(urlsplit(stream.url).query)}
        temporary = bool(query & {"authtoken", "auth_token", "auth_key", "sign", "wssecret", "txtime", "timestamp"})
        # Prefer the direct HLS provider verified on the TV over indirect redirects.
        direct = urlsplit(stream.url).hostname == "shangyan-livod-cdn.cmsrict.com"
        priority = (temporary, not direct, elapsed)
        if stream.name not in best or priority < best[stream.name][0]:
            best[stream.name] = priority, stream
    groups = {"央视频道": 0, SATELLITE_GROUP: 1, "地方频道": 2, "港澳台频道": 3}
    live = sorted((s for _, s in best.values()), key=lambda s: (groups[s.group], order[s.name]))
    return live, {
        "zentv_version": version,
        "zentv_matched": len(targets.intersection(best)),
        "zentv_missing": sorted(targets.difference(best)),
        "tivplay_candidates": len(checks),
    }


def tivplay_vod(streams, limit, config, executor, ffmpeg):
    # Fill the import window with distinct episodes. Otherwise TivPlay continues
    # scanning the multi-route lists linked after tivplay.m3u in the README.
    names = set()
    urls = set()
    programs = {}

    def add(stream):
        names.add(stream.name)
        urls.add(stream.url)
        title = stream.title or re.sub(r" 第[\d一二三四五六七八九十百零两]+[集期话話].*$", "", stream.name)
        programs.setdefault(title, []).append(stream)

    # Recheck a sample of each VOD host. Region-specific failures can affect a
    # whole host even when the last catalogue refresh succeeded elsewhere.
    samples = {}
    for stream in streams:
        if tivplay_compatible(stream) and public_http_url(stream.url):
            sample = samples.setdefault(urlsplit(stream.url).hostname, [])
            if len(sample) < 3:
                sample.append((stream.url, executor.submit(probe, stream, ffmpeg, config["timeout_seconds"])))
    failed = {url for checks in samples.values() for url, check in checks if check.result() != "ok"}
    available = {host for host, checks in samples.items() if any(url not in failed for url, _ in checks)}
    for stream in streams:
        if (stream.name in names or stream.url in urls or stream.url in failed or not tivplay_compatible(stream)
                or not public_http_url(stream.url) or not mainland_vod(stream.area, stream.group)
                or urlsplit(stream.url).hostname not in available
                or stream.checked_at != stream.verified_at or approved_stream(stream, {}) is None):
            continue
        add(stream)

    if len(names) < limit:
        # Use the same CMS filters and working hosts, without advancing the full catalogue.
        hosts = Counter(urlsplit(url).hostname for url in urls)
        sources = [s for s in config["sources"] if s["kind"] == "vod" and s.get("categories")]
        pages = [executor.submit(cms_page, source, page, source["categories"][key])
                 for source in sources for key in ("series", "variety", "animation") if key in source["categories"]
                 for page in (1, 5)]
        extras = {}
        for page in pages:
            try:
                items, _ = page.result()
            except (OSError, HTTPException, ValueError, TypeError):
                continue
            for stream in items:
                if stream.name not in names and stream.url not in urls and hosts[urlsplit(stream.url).hostname]:
                    extras.setdefault(stream.name, stream)
        candidates = iter(sorted(extras.values(), key=lambda s: -hosts[urlsplit(s.url).hostname]))
        budget = min(500, 2 * (limit - len(names)) + 32)
        while len(names) < limit and budget:
            batch = list(islice(candidates, min(budget, limit - len(names) + 4)))
            if not batch:
                break
            budget -= len(batch)
            checks = [executor.submit(probe, s, ffmpeg, config["timeout_seconds"]) for s in batch]
            for stream, check in zip(batch, checks):
                if check.result() == "ok" and stream.url not in urls:
                    add(stream)
    vod = (s for batch in zip_longest(*programs.values()) for s in batch if s is not None)
    return list(islice(vod, limit))


def tivplay_entries(catalogue, config, feeds, ffmpeg):
    with ThreadPoolExecutor(max_workers=config["workers"]) as executor:
        live, report = tivplay_live(catalogue, config, feeds, executor, ffmpeg)
        vod = tivplay_vod(catalogue["vod"], max(0, TIVPLAY_IMPORT_LIMIT - len(live)), config, executor, ffmpeg)
    return {"live": live, "vod": vod}, report


def write_catalogue(catalogue):
    for kind in KINDS:
        write_m3u(f"{kind}.m3u", catalogue[kind])
    lines = []
    group = None
    for stream in catalogue["live"]:
        if stream.group != group:
            group = stream.group
            lines.append(f"{group},#genre#")
        lines.append(f"{stream.name},{stream.url}")
    write_atomic(ROOT / "live.txt", "\n".join(lines) + "\n" if lines else "")
    write_atomic(
        ROOT / "catalog.json",
        json_text({kind: [asdict(stream) for stream in catalogue[kind]] for kind in KINDS}),
    )


def write_tivplay(tivplay):
    write_m3u("tivplay.m3u", tivplay["live"] + tivplay["vod"])
    write_atomic(ROOT / "tivplay.json", json_text({
        kind: [
            {"name": stream.name, "url": stream.url, "group": stream.group, "tvg_id": stream.tvg_id}
            for stream in tivplay[kind]
        ]
        for kind in KINDS
    }))


def tivplay_feeds(config, current_feeds, errors):
    sources = [s for s in config["sources"] if s["kind"] == "live" and s.get("channels")
               and s["format"] != "direct"]
    with ThreadPoolExecutor(max_workers=config["workers"]) as executor:
        downloads = {}
        for source in sources:
            key = json.dumps(source, ensure_ascii=False, sort_keys=True)
            if current_feeds is None:
                downloads[source["name"]] = executor.submit(collect, source)
            elif key in current_feeds:
                yield [Stream(**entry) for entry in current_feeds[key]["entries"]]
        for name, download in downloads.items():
            try:
                yield download.result()
            except (OSError, HTTPException, ValueError, KeyError, TypeError) as error:
                errors.append({"source": name, "error": str(error), "used_cache": False})


def refresh(tivplay_only=False):
    config = json.loads((ROOT / "sources.json").read_text(encoding="utf-8"))
    ffmpeg = get_ffmpeg_exe()
    aliases, order = channel_rules()
    candidates = {}
    feed_errors = []
    cache_path = STATE / "feed-cache-v2.json"
    previous_feeds = json.loads(cache_path.read_text(encoding="utf-8")) if cache_path.exists() else {}
    current_feeds = {}
    upgrade_hosts = set(config.get("live_https_upgrade_hosts", []))
    sources = config["sources"]
    now = datetime.now().astimezone()
    stamp = now.isoformat(timespec="seconds")
    catalogue_path = ROOT / "catalog.json"
    progress_path = ROOT / "vod-progress.json"
    progress = json.loads(progress_path.read_text(encoding="utf-8")) if progress_path.exists() else {}
    previous = json.loads(catalogue_path.read_text(encoding="utf-8")) if catalogue_path.exists() else {"live": [], "vod": []}
    if tivplay_only:
        catalogue = {kind: [Stream(**entry) for entry in previous[kind]] for kind in KINDS}
        return finish_refresh(catalogue, config, None, ffmpeg, feed_errors, [], 0, None)
    live_sources = {source["name"]: source for source in sources if source["kind"] == "live"}
    recent_live = {
        stream.url: stream for stream in map(lambda entry: Stream(**entry), previous["live"])
        if stream.source in live_sources
        and (stream.name in live_sources[stream.source].get("channels", [])
             or stream.group == SATELLITE_GROUP)
        and stream.verified_at and now - datetime.fromisoformat(stream.verified_at) <= LIVE_VERIFICATION_MAX_AGE
        and tivplay_compatible(stream) and approved_stream(stream, aliases) is not None
    }
    vod_sources = {source["name"]: source for source in sources if source["format"] == "apple-cms"}
    archive = {
        stream.url: stream for stream in map(lambda entry: Stream(**entry), previous["vod"])
        if stream.source in vod_sources and mainland_vod(stream.area, stream.group)
        and tivplay_compatible(stream) and approved_stream(stream, aliases) is not None
    }
    with ThreadPoolExecutor(max_workers=config["workers"]) as executor:
        downloads = [(source, executor.submit(collect, source)) for source in sources if source["kind"] == "live"]
        vod_downloads = {
            name: executor.submit(collect_cms, source, progress.get(name, {}), set(archive), config["vod_probe_per_source"])
            for name, source in vod_sources.items()
        }
        for source, download in downloads:
            key = json.dumps(source, ensure_ascii=False, sort_keys=True)
            try:
                entries = download.result()
            except (OSError, ValueError, KeyError, TypeError) as error:
                cached = previous_feeds.get(key)
                usable = bool(cached and now - datetime.fromisoformat(cached["fetched_at"]) <= FEED_CACHE_MAX_AGE)
                feed_errors.append({"source": source["name"], "error": str(error), "used_cache": usable})
                if not usable:
                    continue
                current_feeds[key] = cached
                entries = [Stream(**entry) for entry in cached["entries"]]
            else:
                if source["format"] != "direct":
                    current_feeds[key] = {"fetched_at": now.isoformat(), "entries": [asdict(entry) for entry in entries]}
            if source["kind"] == "live":
                entries = live_candidates(entries, upgrade_hosts)
            accepted = 0
            per_channel = Counter()
            for entry in entries:
                stream = approved_stream(entry, aliases)
                if stream is None:
                    continue
                if source.get("channels") and stream.name not in source["channels"]:
                    continue
                if source.get("https_only") and not tivplay_compatible(stream):
                    continue
                key = (stream.kind, stream.url)
                if key in candidates or per_channel[stream.name] >= source.get("per_channel", 4):
                    continue
                candidates[key] = stream
                per_channel[stream.name] += 1
                accepted += 1
                if accepted >= source.get("limit", 100):
                    break
        for name, download in vod_downloads.items():
            try:
                entries, progress[name], errors = download.result()
            except (OSError, ValueError, KeyError, TypeError) as error:
                feed_errors.append({"source": name, "error": str(error), "used_cache": False})
                continue
            for error in errors:
                feed_errors.append({"source": name, "error": error, "used_cache": False})
            for stream in entries:
                candidates.setdefault(("vod", stream.url), stream)
        oldest = sorted(archive.values(), key=lambda stream: stream.checked_at or stream.verified_at)
        for stream in oldest[:config["vod_recheck_per_run"]]:
            candidates.setdefault(("vod", stream.url), stream)
        for stream in recent_live.values():
            candidates.setdefault(("live", stream.url), stream)
        write_atomic(cache_path, json_text(current_feeds))
        checks = [
            (stream, executor.submit(probe, stream, ffmpeg, config["timeout_seconds"]))
            for stream in candidates.values()
        ]
        checked = [(stream, check.result()) for stream, check in checks]

    catalogue = {kind: [] for kind in KINDS}
    per_channel = Counter()
    retained_vod = 0
    preferred_sources = config.get("live_preferred_sources", {})
    for stream, status in sorted(
        checked, key=lambda result: (
            result[0].kind == "live" and not tivplay_compatible(result[0]),
            result[0].source != preferred_sources.get(result[0].name, result[0].source),
        )
    ):
        if approved_stream(stream, aliases) is None:
            continue
        if stream.kind == "vod":
            if status == "ok":
                archive[stream.url] = replace(stream, verified_at=stamp, checked_at=stamp)
            elif stream.url in archive:
                last_success = stream.verified_at
                expired = not last_success or now - datetime.fromisoformat(last_success) > VOD_VERIFICATION_MAX_AGE
                if status in {"http_404", "http_410"} or expired:
                    archive.pop(stream.url)
                else:
                    archive[stream.url] = replace(stream, checked_at=stamp)
                    retained_vod += 1
            continue
        elif status == "ok":
            stream = replace(stream, verified_at=stamp, checked_at=stamp)
        elif stream.url in recent_live and status not in {"http_404", "http_410"}:
            stream = replace(recent_live[stream.url], checked_at=stamp)
        else:
            continue
        if stream.kind == "live":
            if per_channel[stream.name] >= config.get("live_routes_per_channel", 5):
                continue
            per_channel[stream.name] += 1
        catalogue[stream.kind].append(stream)
    catalogue["live"].sort(key=lambda stream: order[stream.name])
    catalogue["vod"] = list(archive.values())
    return finish_refresh(catalogue, config, current_feeds, ffmpeg, feed_errors, checked, retained_vod, progress)


def tivplay_problem(tivplay):
    live = {s.name for s in tivplay["live"]}
    if len(live) != len(tivplay["live"]):
        return "duplicate live channels"
    if len({s.url for group in tivplay.values() for s in group}) != TIVPLAY_IMPORT_LIMIT:
        return "incomplete import would expose backup playlists"
    path = ROOT / "tivplay.json"
    if path.exists():
        previous = {s["name"] for s in json.loads(path.read_text(encoding="utf-8"))["live"]}
        core = {f"CCTV-{n}" for n in range(1, 18)} | {"CCTV-5+", "辽宁卫视", "黑龙江卫视"}
        missing = (core & previous) - live
        if missing:
            return "missing previously playable channels: " + ", ".join(sorted(missing))
        if len(live) < 0.9 * len(previous):
            return "over 10% of live channels lost"
    return ""


def finish_refresh(catalogue, config, current_feeds, ffmpeg, feed_errors, checked, retained_vod, progress):
    aliases, order = channel_rules()
    feeds = tivplay_feeds(config, current_feeds, feed_errors)
    tivplay, tivplay_report = tivplay_entries(catalogue, config, feeds, ffmpeg)
    tivplay_counts = {kind: len(streams) for kind, streams in tivplay.items()}
    tivplay_satellite = {stream.name for stream in tivplay["live"] if stream.group == SATELLITE_GROUP}
    missing_satellite = sorted({
        name for group, name in aliases.values() if group == SATELLITE_GROUP
    } - tivplay_satellite, key=order.__getitem__)
    problem = tivplay_problem(tivplay)
    if problem:
        print(f"::warning::Keeping previous TivPlay files: {problem}")
    ready = all(tivplay_counts.values()) and (not problem or progress is not None)
    if ready and progress is not None:
        write_catalogue(catalogue)
        write_atomic(ROOT / "vod-progress.json", json_text(progress))
    if ready and not problem:
        write_tivplay(tivplay)
    finished_at = datetime.now().astimezone()
    if ready and progress is not None:
        update_readme(finished_at)
    report = {
        **tivplay_report,
        "tivplay_skipped": problem,
        "finished_at": finished_at.isoformat(timespec="seconds"),
        "outputs_updated": ready,
        "feed_errors": feed_errors,
        "published_counts": {kind: len(catalogue[kind]) for kind in KINDS},
        "tivplay_counts": tivplay_counts,
        "tivplay_satellite_count": len(tivplay_satellite),
        "tivplay_missing_satellite": missing_satellite,
        "retained_vod_routes": retained_vod,
        "tivplay_live_channel_count": len({
            stream.name for stream in tivplay["live"]
        }),
        "live_channel_count": len({s.name for s in catalogue["live"]}),
        "counts": {
            kind: dict(Counter(status for stream, status in checked if stream.kind == kind))
            for kind in KINDS
        },
        "checks": [
            {"kind": stream.kind, "name": stream.name, "source": stream.source, "result": status}
            for stream, status in checked
        ],
    }
    write_atomic(STATE / "latest.json", json_text(report))
    print(json.dumps(tivplay_report | {"tivplay_counts": tivplay_counts}, ensure_ascii=False))
    print(json.dumps(report["counts"], ensure_ascii=False))
    if not ready:
        print("Refresh incomplete. See .state/latest.json.", file=sys.stderr)
    return ready


def publish(tivplay_only=False):
    outputs = TIVPLAY_OUTPUTS if tivplay_only else OUTPUTS
    env = os.environ | {"GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never"}

    def git(*args, **kwargs):
        return subprocess.run(
            ["git", *args], cwd=ROOT, env=env, text=True, timeout=120, **kwargs
        )

    git("remote", "get-url", "origin", check=True, capture_output=True)
    branch = git("symbolic-ref", "--short", "HEAD", check=True, capture_output=True).stdout.strip()
    git("rev-parse", "--verify", "HEAD", check=True, capture_output=True)
    git("add", "-A", "--", *outputs, check=True)
    diff = git("diff", "--cached", "--quiet", "--", *outputs)
    if diff.returncode == 1:
        git("commit", "--only", "-m", "Update verified stream playlists", "--", *outputs, check=True)
    else:
        diff.check_returncode()
    for attempt in range(3):
        try:
            git("-c", "http.version=HTTP/1.1", "push", "origin", f"HEAD:refs/heads/{branch}", check=True)
            break
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
            if attempt == 2:
                raise
            sleep(5 * (attempt + 1))


@contextmanager
def run_lock():
    STATE.mkdir(exist_ok=True)
    with (STATE / "refresh.lock").open("a+b") as lock:
        lock.seek(0)
        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        try:
            yield
        finally:
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)


def main():
    parser = argparse.ArgumentParser(description="Refresh local stream playlists.")
    parser.add_argument("--publish", action="store_true", help="Commit and push generated playlists.")
    parser.add_argument("--tivplay-only", action="store_true", help="Rebuild only the TivPlay imports.")
    args = parser.parse_args()
    try:
        with run_lock():
            if not refresh(args.tivplay_only):
                return 1
            if args.publish:
                publish(args.tivplay_only)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"Refresh failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
