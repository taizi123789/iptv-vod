import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta, timezone
from html import unescape
import ipaddress
from itertools import zip_longest
import json
import msvcrt
import os
from pathlib import Path
import re
import subprocess
import sys
from time import sleep
import unicodedata
from urllib.error import HTTPError
from urllib.parse import parse_qsl, quote, unquote, urlencode, urljoin, urlsplit
from urllib.request import Request, urlopen

from imageio_ffmpeg import get_ffmpeg_exe


ROOT = Path(__file__).resolve().parent
STATE = ROOT / ".state"
KINDS = ("live", "vod")
OUTPUTS = ("live.m3u", "live.txt", "vod.m3u", "catalog.json", "tivplay.json", "README.md")
BEIJING_TIME = timezone(timedelta(hours=8))
MAX_FEED_BYTES = 4 * 1024 * 1024
FEED_CACHE_MAX_AGE = timedelta(days=7)
VOD_VERIFICATION_MAX_AGE = timedelta(days=7)
PRIVATE_QUERY_KEYS = {
    "access_token", "auth", "authorization", "expires", "key", "password",
    "signature", "sig", "token",
}
ADULT_METADATA = re.compile(
    r"成人|色情|情色|限制級|限制级|深夜福利|伦理片|倫理片|里番|裏番|无码|無碼|"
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


def approved_stream(stream, aliases):
    if is_adult(stream.name, stream.tvg_id, stream.tvg_name, stream.group, stream.source, stream.url):
        return None
    if stream.kind == "vod":
        return stream
    match = aliases.get(channel_key(stream.name))
    if match is None:
        return None
    group, name = match
    return replace(stream, name=name, group=group, tvg_id=name, tvg_name="")


def tivplay_compatible(stream):
    parts = urlsplit(stream.url)
    return parts.scheme == "https" and not parts.fragment and len(stream.url) <= 2048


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
    labels = [str(item.get(key) or "") for key in (
        "vod_sub", "vod_class", "vod_tag", "vod_remarks", "vod_play_from", "vod_play_note",
    )]
    if not title or group in {"伦理", "倫理", "福利", "写真", "福利片", "伦理片", "倫理片"}:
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
            streams.append(Stream("vod", name, url, source, group=group))
    streams.sort(key=lambda stream: not urlsplit(stream.url).path.lower().endswith((".m3u8", ".mp4", ".mpd")))
    return streams


def collect_cms(source, url):
    shows = []
    title = source.get("search_title")
    for page in range(1, source["pages"] + 1):
        params = {"ac": "detail", "pg": page}
        if title:
            params["wd"] = title
        query = urlencode(params)
        separator = "&" if "?" in url else "?"
        _, body = read_feed(f"{url}{separator}{query}")
        data = json.loads(body)
        entries = data.get("list") if isinstance(data, dict) else None
        if not isinstance(entries, list):
            raise ValueError("invalid Apple CMS response")
        if not entries:
            break
        for entry in entries:
            if isinstance(entry, dict) and (not title or str(entry.get("vod_name", "")).strip() == title):
                streams = cms_streams(entry, source["name"])
                if streams:
                    shows.append(streams)
        if title and shows:
            break
    if not shows:
        raise ValueError("no matching public streams in Apple CMS feed")
    # CMS update pages can be dominated by shorts. Give currently updated domestic series the first slots.
    shows.sort(key=lambda streams: streams[0].group not in {"国产剧", "大陆剧", "国产电视剧", "中国大陆剧"})
    # Give each show a chance before longer series fill the source's probe allowance.
    return [stream for batch in zip_longest(*shows) for stream in batch if stream is not None]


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
    if format_name == "apple-cms" and kind == "vod":
        return collect_cms(source, url)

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


def write_catalogue(catalogue):
    for kind in KINDS:
        lines = ["#EXTM3U"]
        for stream in catalogue[kind]:
            title = " ".join(stream.name.split())
            tvg_id = stream.tvg_id.replace('"', "").replace("\r", "").replace("\n", "")
            attribute = f' tvg-id="{tvg_id}"' if tvg_id else ""
            group = " ".join((stream.group or stream.source).replace('"', "").split())
            lines.extend((f'#EXTINF:-1{attribute} group-title="{group}",{title}', stream.url))
        write_atomic(ROOT / f"{kind}.m3u", "\n".join(lines) + "\n")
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
    write_atomic(ROOT / "tivplay.json", json_text({
        kind: [
            {"name": stream.name, "url": stream.url, "group": stream.group, "tvg_id": stream.tvg_id}
            for stream in catalogue[kind] if tivplay_compatible(stream)
        ]
        for kind in KINDS
    }))


def refresh():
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
    searches = [
        source | {"search_title": title, "pages": 3, "limit": 120, "per_channel": 2}
        for title in config.get("vod_search_titles", [])
        for source in sources if source["format"] == "apple-cms"
    ]
    now = datetime.now().astimezone()
    catalogue_path = ROOT / "catalog.json"
    previous_vod = {}
    if catalogue_path.exists():
        for entry in json.loads(catalogue_path.read_text(encoding="utf-8"))["vod"]:
            verified_at = entry.get("verified_at")
            if verified_at and now - datetime.fromisoformat(verified_at) <= VOD_VERIFICATION_MAX_AGE:
                previous_vod[entry["url"]] = verified_at
    with ThreadPoolExecutor(max_workers=config["workers"]) as executor:
        downloads = [(source, executor.submit(collect, source)) for source in searches + sources]
        for source, download in downloads:
            key = json.dumps(source, ensure_ascii=False, sort_keys=True)
            try:
                entries = download.result()
            except (OSError, ValueError, KeyError, TypeError) as error:
                cached = previous_feeds.get(key)
                usable = bool(cached and now - datetime.fromisoformat(cached["fetched_at"]) <= FEED_CACHE_MAX_AGE)
                label = f'{source["name"]} · {source["search_title"]}' if "search_title" in source else source["name"]
                feed_errors.append({"source": label, "error": str(error), "used_cache": usable})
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
        write_atomic(cache_path, json_text(current_feeds))
        checks = [
            (stream, executor.submit(probe, stream, ffmpeg, config["timeout_seconds"]))
            for stream in candidates.values()
        ]
        checked = [(stream, check.result()) for stream, check in checks]

    catalogue = {kind: [] for kind in KINDS}
    per_channel = Counter()
    retained_vod = 0
    for stream, status in sorted(
        checked, key=lambda result: result[0].kind == "live" and not tivplay_compatible(result[0])
    ):
        if approved_stream(stream, aliases) is None:
            continue
        if stream.kind == "vod":
            if status == "ok":
                stream = replace(stream, verified_at=now.isoformat(timespec="seconds"))
            elif stream.url in previous_vod and status not in {"http_404", "http_410"}:
                stream = replace(stream, verified_at=previous_vod[stream.url])
                retained_vod += 1
            else:
                continue
        elif status != "ok":
            continue
        if stream.kind == "live":
            if per_channel[stream.name] >= config.get("live_routes_per_channel", 5):
                continue
            per_channel[stream.name] += 1
        catalogue[stream.kind].append(stream)
    catalogue["live"].sort(key=lambda stream: order[stream.name])
    tivplay_counts = {
        kind: sum(tivplay_compatible(stream) for stream in catalogue[kind]) for kind in KINDS
    }
    ready = all(tivplay_counts.values())
    if ready:
        write_catalogue(catalogue)
    finished_at = datetime.now().astimezone()
    if ready:
        update_readme(finished_at)
    report = {
        "finished_at": finished_at.isoformat(timespec="seconds"),
        "outputs_updated": ready,
        "feed_errors": feed_errors,
        "published_counts": {kind: len(catalogue[kind]) for kind in KINDS},
        "tivplay_counts": tivplay_counts,
        "retained_vod_routes": retained_vod,
        "tivplay_live_channel_count": len({
            stream.name for stream in catalogue["live"] if tivplay_compatible(stream)
        }),
        "live_channel_count": len(per_channel),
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
    print(json.dumps(report["counts"], ensure_ascii=False))
    if not ready:
        print("Refresh incomplete. See .state/latest.json.", file=sys.stderr)
    return ready


def publish():
    env = os.environ | {"GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never"}

    def git(*args, **kwargs):
        return subprocess.run(
            ["git", *args], cwd=ROOT, env=env, text=True, timeout=120, **kwargs
        )

    git("remote", "get-url", "origin", check=True, capture_output=True)
    branch = git("symbolic-ref", "--short", "HEAD", check=True, capture_output=True).stdout.strip()
    git("rev-parse", "--verify", "HEAD", check=True, capture_output=True)
    git("add", "-A", "--", *OUTPUTS, check=True)
    diff = git("diff", "--cached", "--quiet", "--", *OUTPUTS)
    if diff.returncode == 1:
        git("commit", "--only", "-m", "Update verified stream playlists", "--", *OUTPUTS, check=True)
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
    args = parser.parse_args()
    try:
        with run_lock():
            if not refresh():
                return 1
            if args.publish:
                publish()
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"Refresh failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
