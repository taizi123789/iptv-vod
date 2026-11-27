import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
import ipaddress
import json
import msvcrt
import os
from pathlib import Path
import re
import subprocess
import sys
from time import sleep
from urllib.error import HTTPError
from urllib.parse import parse_qsl, urljoin, urlsplit
from urllib.request import Request, urlopen

from imageio_ffmpeg import get_ffmpeg_exe


ROOT = Path(__file__).resolve().parent
STATE = ROOT / ".state"
KINDS = ("live", "vod")
OUTPUTS = ("live.m3u", "vod.m3u", "catalog.json")
MAX_FEED_BYTES = 4 * 1024 * 1024
FEED_CACHE_MAX_AGE = timedelta(days=7)
PRIVATE_QUERY_KEYS = {
    "access_token", "auth", "authorization", "expires", "key", "password",
    "signature", "sig", "token",
}


@dataclass(frozen=True)
class Stream:
    kind: str
    name: str
    url: str
    source: str
    tvg_id: str = ""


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
    lines = content.splitlines()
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
                tvg_id = re.search(r'\btvg-id="([^"]*)"', line[:separator])
                entry = (line[separator + 1:].strip(), tvg_id[1] if tvg_id else "")
        elif line and not line.startswith("#") and entry is not None:
            yield *entry, line
            entry = None


def parse_iptv_txt(content):
    for line in content.splitlines():
        title, separator, url = line.partition(",")
        url = url.strip()
        if separator and url and url != "#genre#":
            yield title.strip(), "", url


def collect(source):
    name, kind, url = (source[key] for key in ("name", "kind", "url"))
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
            (f'{group["name"]} / {sample["name"]}', "", sample["uri"])
            for group in json.loads(content)
            for sample in group.get("samples", [])
            if "uri" in sample and "drm_scheme" not in sample
        )
    else:
        raise ValueError(f"unsupported source format {format_name}")

    candidates = []
    for title, tvg_id, entry_url in entries:
        label = f"{title} {tvg_id}".casefold()
        if selectors and not any(value in label for value in selectors):
            continue
        if any(value in label for value in excluded):
            continue
        entry_url = urljoin(base, entry_url)
        if title and public_http_url(entry_url):
            candidates.append(Stream(kind, title, entry_url, name, tvg_id))
    if not candidates:
        raise ValueError("no matching public streams in feed")
    return candidates[:source.get("limit")]


def probe(stream, ffmpeg, timeout):
    command = [
        ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin",
        "-protocol_whitelist", "http,https,tcp,tls,crypto",
        "-rw_timeout", "7000000", "-i", stream.url,
        "-map", "0:v:0", "-an", "-sn", "-dn", "-frames:v", "12",
        "-progress", "pipe:1", "-f", "null", "-",
    ]
    try:
        result = subprocess.run(command, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return "timeout"
    frames = re.findall(rb"(?m)^frame=\s*(\d+)", result.stdout)
    if result.returncode == 0 and frames and int(frames[-1]) >= 12:
        return "ok"
    return "decode_failed"


def write_atomic(path, text):
    pending = path.with_suffix(path.suffix + ".tmp")
    pending.write_text(text, encoding="utf-8", newline="\n")
    pending.replace(path)


def json_text(value):
    return json.dumps(value, ensure_ascii=False, indent=2) + "\n"


def write_catalogue(catalogue):
    for kind in KINDS:
        lines = ["#EXTM3U"]
        for stream in catalogue[kind]:
            title = " ".join(stream.name.split())
            tvg_id = stream.tvg_id.replace('"', "").replace("\r", "").replace("\n", "")
            attribute = f' tvg-id="{tvg_id}"' if tvg_id else ""
            group = " ".join(stream.source.replace('"', "").split())
            lines.extend((f'#EXTINF:-1{attribute} group-title="{group}",{title}', stream.url))
        write_atomic(ROOT / f"{kind}.m3u", "\n".join(lines) + "\n")
    write_atomic(
        ROOT / "catalog.json",
        json_text({kind: [asdict(stream) for stream in catalogue[kind]] for kind in KINDS}),
    )


def refresh():
    config = json.loads((ROOT / "sources.json").read_text(encoding="utf-8"))
    ffmpeg = get_ffmpeg_exe()
    candidates = {}
    feed_errors = []
    cache_path = STATE / "feed-cache.json"
    previous_feeds = json.loads(cache_path.read_text(encoding="utf-8")) if cache_path.exists() else {}
    current_feeds = {}
    now = datetime.now().astimezone()
    with ThreadPoolExecutor(max_workers=config["workers"]) as executor:
        downloads = [(source, executor.submit(collect, source)) for source in config["sources"]]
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
            for stream in entries:
                candidates.setdefault((stream.kind, stream.url), stream)
        write_atomic(cache_path, json_text(current_feeds))
        checks = [
            (stream, executor.submit(probe, stream, ffmpeg, config["timeout_seconds"]))
            for stream in candidates.values()
        ]
        checked = [(stream, check.result()) for stream, check in checks]

    catalogue = {kind: [] for kind in KINDS}
    for stream, status in checked:
        if status == "ok":
            catalogue[stream.kind].append(stream)
    ready = all(error["used_cache"] for error in feed_errors) and all(catalogue.values())
    if ready:
        write_catalogue(catalogue)
    report = {
        "finished_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "outputs_updated": ready,
        "feed_errors": feed_errors,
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
    git("add", "--", *OUTPUTS, check=True)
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
