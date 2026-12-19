#!/usr/bin/env python3
"""
Extract magnet links and .torrent file links from web pages, and fetch the
JSON API endpoints (/detail and /swarms) for each link. One JSON file per link.

Install:  pip install requests beautifulsoup4

Usage (default = use the /swarms API to get the magnet links):
    python extract_torrents.py -f urls.txt -d results
    python extract_torrents.py https://pirateface.co/xpmir/some-model
    python extract_torrents.py -f urls.txt -d results --dry-run       # just show the converted API URLs
    python extract_torrents.py -f urls.txt -d results --combined all.json --delay 2
    python extract_torrents.py -f urls.txt -d results --full          # also scrape page + call /detail

Any of these URL forms is converted to the /swarms API automatically:
    https://pirateface.co/xpmir/cross-encoder-ettin-17m-Hinge
        -> https://pirateface.co/api/models/xpmir/cross-encoder-ettin-17m-Hinge/swarms
    https://pirateface.co/api/models/xpmir/cross-encoder-ettin-17m-DistillRankNET/swarms
        -> (same URL, already the swarms API)
    page URLs with extra parts (/tree/main, ?query, #anchor), /detail API URLs,
    bare "pirateface.co/owner/model", and several URLs on one line.

Duplicates: a link is skipped ONLY when the exact same URL string appears twice.
Different URLs for the same model (page, /detail, /swarms, /tree/main ...) are
all processed; if they map to the same output file, later ones get a short
hash suffix (owner__model__a1b2c3d4.json) so nothing is overwritten.

urls.txt: one full URL per line (blank lines and lines starting with # are ignored)
    https://pirateface.co/y22ma/alibaba-modernbert-router
    https://pirateface.co/api/models/someuser/another-model/detail

For every line the script:
  1. downloads the page and pulls out magnet / .torrent links
  2. calls {host}/api/models/{owner}/{model}/detail and /swarms
  3. searches those JSON responses for magnet links too
  4. saves everything to  <outdir>/<owner>__<model>.json
  5. writes all unique magnet links to <outdir>/magnets.txt
"""

import argparse
import hashlib
import json
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from collections import Counter
from urllib.parse import parse_qs, quote, unquote, urljoin, urlparse
from urllib.robotparser import RobotFileParser

import requests
from bs4 import BeautifulSoup

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    )
}

MAGNET_RE = re.compile(r"magnet:\?xt=urn:btih:[^\s\"'<>\\]+", re.IGNORECASE)
DEFAULT_ENDPOINTS = ["detail", "swarms"]


# --------------------------------------------------------------------------
# Input helpers
# --------------------------------------------------------------------------
URL_RE = re.compile(r"https?://[^\s,;\"'<>\)\]]+", re.IGNORECASE)
BARE_RE = re.compile(r"^[A-Za-z0-9.-]+\.[A-Za-z]{2,}(:\d+)?(/\S*)?$")


def urls_from_line(line: str) -> list:
    """
    Every URL in a line. Handles several URLs on one line (space/comma separated),
    Markdown links, and bare 'domain.tld/path' entries (https:// is added).
    """
    found = [u.rstrip(".,;:!?") for u in URL_RE.findall(line)]
    if found:
        return found
    out = []
    for token in re.split(r"[\s,;]+", line.strip()):
        if token and BARE_RE.match(token):
            out.append("https://" + token)
    return out


def read_urls(path: str) -> list:
    """Read URLs from a text file, skipping blanks/comments and exact-duplicate URLs."""
    urls, seen = [], set()
    with open(path, "r", encoding="utf-8-sig") as f:
        for n, raw in enumerate(f, 1):
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            found = urls_from_line(line)
            if not found:
                print(f"warning: line {n} ignored (no URL found): {line[:80]}", file=sys.stderr)
            for u in found:
                if u not in seen:
                    seen.add(u)
                    urls.append(u)
    return urls


def parse_model(url: str):
    """
    (base, owner, model) from ANY page or API URL of a model, else None.
        https://host/owner/model                      (page)
        https://host/owner/model/tree/main?x=1#y      (page with extra parts)
        https://host/api/models/owner/model/swarms    (API, any endpoint)
        https://host/models/owner/model
    """
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return None
    base = f"{parsed.scheme}://{parsed.netloc}"
    parts = [unquote(p) for p in parsed.path.split("/") if p]
    if len(parts) >= 2 and parts[0].lower() == "api" and parts[1].lower() == "models":
        parts = parts[2:]
    elif parts and parts[0].lower() == "models":
        parts = parts[1:]
    if len(parts) < 2:
        return None
    return base, parts[0], parts[1]


def api_url_for(base: str, owner: str, model: str, endpoint: str) -> str:
    """Build  {base}/api/models/{owner}/{model}/{endpoint}"""
    return (f"{base}/api/models/{quote(owner, safe='-._~')}/"
            f"{quote(model, safe='-._~')}/{endpoint}")


def file_stem(url: str, model_info) -> str:
    if model_info:
        _, owner, model = model_info
        raw = f"{owner}__{model}"
    else:
        p = urlparse(url)
        raw = f"{p.netloc}{p.path}".strip("/") or p.netloc
    return re.sub(r"[^A-Za-z0-9._-]+", "_", raw)


# --------------------------------------------------------------------------
# Network helpers
# --------------------------------------------------------------------------
def fetch(session: requests.Session, url: str, retries: int = 2, timeout: int = 20):
    """GET a URL with retries. Returns the Response object."""
    last_err = None
    for attempt in range(retries + 1):
        try:
            resp = session.get(url, timeout=timeout)
            resp.raise_for_status()
            return resp
        except requests.RequestException as e:
            last_err = e
            status = getattr(getattr(e, "response", None), "status_code", None)
            if status and 400 <= status < 500 and status != 429:
                break  # don't retry 404/403 etc.
            if attempt < retries:
                time.sleep(1.5 * (attempt + 1))
    raise last_err


def fetch_json(session: requests.Session, url: str):
    resp = fetch(session, url)
    try:
        return resp.json()
    except ValueError:
        return {"_raw_text": resp.text}  # not JSON, keep it so nothing is lost


def robots_allows(cache: dict, base: str, url: str, ua: str) -> bool:
    if base not in cache:
        rp = RobotFileParser()
        rp.set_url(f"{base}/robots.txt")
        try:
            rp.read()
        except Exception:
            rp = None
        cache[base] = rp
    rp = cache[base]
    return True if rp is None else rp.can_fetch(ua, url)


# --------------------------------------------------------------------------
# Extraction
# --------------------------------------------------------------------------
def extract_links(html: str, base_url: str) -> dict:
    """Find magnet and .torrent links in an HTML page (or any text)."""
    soup = BeautifulSoup(html, "html.parser")
    magnets, torrents = set(), set()

    # 1. Links in <a href="...">
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        if href.lower().startswith("magnet:"):
            magnets.add(href)
        else:
            full = urljoin(base_url, href)
            if urlparse(full).path.lower().endswith(".torrent"):
                torrents.add(full)

    # 2. Magnet links sitting anywhere in the raw HTML (scripts, text, etc.)
    for m in MAGNET_RE.findall(html):
        magnets.add(m.replace("&amp;", "&"))

    return {"magnets": sorted(magnets), "torrents": sorted(torrents)}


def find_magnets_in_json(obj) -> list[str]:
    """Recursively search any JSON structure (keys and values) for magnet links."""
    found = []
    if isinstance(obj, str):
        found.extend(m.replace("&amp;", "&") for m in MAGNET_RE.findall(obj))
    elif isinstance(obj, dict):
        for k, v in obj.items():
            found.extend(find_magnets_in_json(k))
            found.extend(find_magnets_in_json(v))
    elif isinstance(obj, list):
        for v in obj:
            found.extend(find_magnets_in_json(v))
    return found


# --------------------------------------------------------------------------
# /swarms response parsing
# --------------------------------------------------------------------------
def _pick(d: dict, *names):
    """First non-empty value among several key spellings (ignores case, _ and -)."""
    norm = {re.sub(r"[_-]", "", k).lower(): v for k, v in d.items() if isinstance(k, str)}
    for n in names:
        v = norm.get(re.sub(r"[_-]", "", n).lower())
        if v not in (None, ""):
            return v
    return None


def parse_swarms(data) -> list:
    """
    Normalise the /swarms response. Expected shape: a list of swarm objects
      [{"id", "revision", "magnet", "infohash", "infohashV2", "license", "reviewedAt"}, ...]
    Also accepts {"swarms": [...]} / {"items": [...]} or a single object.
    """
    items = data
    if isinstance(data, dict):
        for key in ("swarms", "items", "data", "results"):
            if isinstance(data.get(key), list):
                items = data[key]
                break
        else:
            items = [data]
    if not isinstance(items, list):
        return []

    out = []
    for it in items:
        if not isinstance(it, dict):
            continue
        magnet = _pick(it, "magnet", "magnet_uri", "magnetUri", "magnet_link")
        if not (isinstance(magnet, str) and magnet.lower().startswith("magnet:")):
            magnet = None
        entry = {
            "revision": _pick(it, "revision", "rev", "commit"),
            "infohash": _pick(it, "infohash", "info_hash"),
            "infohash_v2": _pick(it, "infohashV2", "info_hash_v2"),
            "license": _pick(it, "license"),
            "reviewed_at": _pick(it, "reviewedAt", "reviewed_at"),
            "magnet": magnet.replace("&amp;", "&") if magnet else None,
        }
        if entry["magnet"] or entry["infohash"]:
            out.append(entry)
    return out


def add_magnet(m: str, target: list) -> bool:
    """Append a magnet unless one with the same info hash (or identical text) exists."""
    h = btih_of(m)
    if h and any(btih_of(x) == h for x in target):
        return False
    if m in target:
        return False
    target.append(m)
    return True


# --------------------------------------------------------------------------
# Building magnets from info hashes (APIs often return only the hash)
# --------------------------------------------------------------------------
HEX40_RE = re.compile(r"^[0-9a-fA-F]{40}$")
B32_RE = re.compile(r"^[A-Za-z2-7]{32}$")
HASH_KEY_RE = re.compile(r"(info[_-]?hash|btih|torrent[_-]?hash|magnet[_-]?hash)", re.IGNORECASE)
NAME_KEYS = ("name", "title", "display_name", "dn", "filename", "model", "id")
TRACKER_KEYS = ("trackers", "tracker", "announce", "announce_list", "announce-list")
TRACKER_URL_RE = re.compile(r"^(udp|https?|wss?)://", re.IGNORECASE)


def is_infohash(v) -> bool:
    return isinstance(v, str) and bool(HEX40_RE.match(v) or B32_RE.match(v))


def btih_of(magnet: str) -> str:
    xt = (parse_qs(urlparse(magnet).query).get("xt") or [""])[0]
    return xt.split(":")[-1].lower()


def _strings_in(v):
    if isinstance(v, str):
        yield v
    elif isinstance(v, (list, tuple)):
        for x in v:
            yield from _strings_in(x)


def build_magnet(h: str, name, trackers) -> str:
    uri = f"magnet:?xt=urn:btih:{h}"
    if name:
        uri += f"&dn={quote(name)}"
    for t in trackers:
        uri += f"&tr={quote(t, safe='')}"
    return uri


def find_hash_magnets(obj, default_name=None, extra_keys=(), cli_trackers=()) -> dict:
    """
    Walk any JSON and build magnet links from info hashes.
    Looks at keys like info_hash / infohash / btih / torrent_hash (plus any
    names in extra_keys), and at dict keys that are themselves 40-char hashes.
    Returns {hash: magnet_uri}.
    """
    pattern = HASH_KEY_RE.pattern
    if extra_keys:
        pattern += "|" + "|".join(re.escape(k) for k in extra_keys)
    key_re = re.compile(pattern, re.IGNORECASE)
    results = {}

    def walk(node, inherited_name):
        if isinstance(node, dict):
            name = None
            for nk in NAME_KEYS:
                v = node.get(nk)
                if isinstance(v, str) and v.strip() and len(v) < 200 and not is_infohash(v):
                    name = v.strip()
                    break
            name = name or inherited_name

            trackers = list(cli_trackers)
            for tk in TRACKER_KEYS:
                for t in _strings_in(node.get(tk, [])):
                    if TRACKER_URL_RE.match(t) and t not in trackers:
                        trackers.append(t)

            for k, v in node.items():
                if isinstance(k, str) and HEX40_RE.match(k):
                    h = k.lower()
                    results.setdefault(h, build_magnet(h, name, trackers))
                if isinstance(k, str) and key_re.search(k):
                    for sv in _strings_in(v):
                        if is_infohash(sv):
                            h = sv.lower() if HEX40_RE.match(sv) else sv.upper()
                            results.setdefault(h, build_magnet(h, name, trackers))
                if isinstance(v, (dict, list)):
                    walk(v, name)
        elif isinstance(node, list):
            for x in node:
                walk(x, inherited_name)

    walk(obj, default_name)
    return results


def scan_candidates(obj, path="$", out=None, limit=25) -> list:
    """For --debug: list places in the JSON that look like hashes / magnets / torrents."""
    if out is None:
        out = []
    if len(out) >= limit:
        return out
    key_hint = re.compile(r"hash|magnet|torrent|btih|announce|tracker", re.IGNORECASE)
    if isinstance(obj, dict):
        for k, v in obj.items():
            sub = f"{path}.{k}"
            if isinstance(k, str) and HEX40_RE.match(k):
                out.append((sub, "(dict key looks like an info hash)"))
            if isinstance(v, str) and (key_hint.search(str(k)) or is_infohash(v)
                                       or "magnet:" in v or v.lower().endswith(".torrent")):
                out.append((sub, v[:90]))
            elif isinstance(v, (dict, list)):
                if key_hint.search(str(k)):
                    out.append((sub, f"<{type(v).__name__} with {len(v)} item(s)>"))
                scan_candidates(v, sub, out, limit)
            if len(out) >= limit:
                break
    elif isinstance(obj, list):
        for i, v in enumerate(obj[:5]):  # first few items are enough to see the shape
            scan_candidates(v, f"{path}[{i}]", out, limit)
    return out


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------
def main():
    parser = argparse.ArgumentParser(
        description="Extract torrent links from pages and fetch their API JSON")
    parser.add_argument("url", nargs="?", help="Single page URL to process")
    parser.add_argument("-f", "--file", help="Text file with one URL per line")
    parser.add_argument("-d", "--outdir", default="results",
                        help="Folder for per-link JSON files (default: results)")
    parser.add_argument("-o", "--output",
                        help="Also save all unique links (magnets + .torrent) to this text file")
    parser.add_argument("--combined", help="Also write every record to this single JSON file")
    parser.add_argument("--endpoints", nargs="+", default=None,
                        help="API endpoints to call (default: swarms; with --full: detail swarms)")
    parser.add_argument("--full", action="store_true",
                        help="Also scrape the page HTML and call /detail (default is /swarms only)")
    parser.add_argument("--with-page", action="store_true",
                        help="Also scrape the page HTML for magnet / .torrent links")
    parser.add_argument("--dry-run", action="store_true",
                        help="Only print each input URL and the API URL it converts to; no requests")
    parser.add_argument("--no-page", action="store_true", help="Never scrape the page HTML")
    parser.add_argument("--no-api", action="store_true", help="Skip the API endpoints")
    parser.add_argument("--magnets-only", action="store_true",
                        help="Leave .torrent file links out of the -o text file")
    parser.add_argument("--magnets-out", default="magnets.txt",
                        help="Magnet list written inside outdir (default: magnets.txt)")
    parser.add_argument("--delay", type=float, default=1.0,
                        help="Seconds to wait between links (default: 1.0)")
    parser.add_argument("--skip-existing", action="store_true",
                        help="Skip links whose JSON file already exists (resume)")
    parser.add_argument("--respect-robots", action="store_true",
                        help="Check robots.txt and skip requests it disallows")
    parser.add_argument("--swarms-only", action="store_true",
                        help="Call ONLY the /swarms API (this is now the default)")
    parser.add_argument("--no-build", action="store_true",
                        help="Do NOT build magnet links from info hashes found in the API JSON")
    parser.add_argument("--hash-keys", nargs="+", default=[],
                        help="Extra JSON key names that hold an info hash (e.g. --hash-keys hash sha1)")
    parser.add_argument("--tracker", nargs="+", default=[],
                        help="Tracker URL(s) to append to magnets built from info hashes")
    parser.add_argument("--debug", action="store_true",
                        help="Show what each API response contains (keys and hash-like values)")
    args = parser.parse_args()

    if not args.url and not args.file:
        parser.error("provide a URL or use -f/--file with a list of URLs")
    if args.swarms_only:  # kept for compatibility; /swarms-only is the default now
        args.full = args.with_page = args.no_api = False
        args.endpoints = ["swarms"]
    if args.endpoints is None:
        args.endpoints = list(DEFAULT_ENDPOINTS) if args.full else ["swarms"]
    scrape_page = (args.full or args.with_page) and not args.no_page
    if not scrape_page and args.no_api:
        parser.error("nothing to do: --no-api needs --with-page (or --full) to scrape the page")

    urls = []
    if args.file:
        try:
            urls.extend(read_urls(args.file))
        except OSError as e:
            sys.exit(f"Could not read {args.file}: {e}")
    if args.url and args.url not in urls:  # only an identical URL string is a duplicate
        urls.append(args.url)
    if not urls:
        sys.exit("No URLs to visit.")

    outdir = Path(args.outdir)
    if not args.dry_run:
        outdir.mkdir(parents=True, exist_ok=True)

    session = requests.Session()
    session.headers.update(HEADERS)

    robots_cache: dict = {}
    used_stems: set = set()  # output file names already taken in this run
    all_magnets, all_torrents = [], []
    combined, failed = [], []
    total_ok = total_attempts = 0
    error_counter = Counter()

    def add(items, target):
        for x in items:
            if x not in target:
                target.append(x)

    for i, url in enumerate(urls, 1):
        print(f"[{i}/{len(urls)}] {url}")

        if not re.match(r"^https?://", url, re.IGNORECASE):
            print("    skipped: line must be a full URL starting with http:// or https://")
            failed.append(url)
            continue

        model_info = parse_model(url)

        if not model_info and not scrape_page:
            print("    skipped: could not find owner/model in this URL "
                  "(expected https://host/owner/model)")
            failed.append(url)
            continue

        if model_info and not args.no_api:
            for ep in args.endpoints:
                print(f"    -> {api_url_for(*model_info, ep)}")

        if args.dry_run:
            continue

        # Different URLs for the same model map to the same file name; give the
        # later ones a short hash of the full URL so nothing is overwritten.
        stem = file_stem(url, model_info)
        if stem in used_stems:
            stem += "__" + hashlib.sha1(url.encode("utf-8")).hexdigest()[:8]
        used_stems.add(stem)
        out_path = outdir / (stem + ".json")

        if args.skip_existing and out_path.exists():
            print(f"    exists, skipping ({out_path.name})")
            try:
                old = json.loads(out_path.read_text(encoding="utf-8"))
                combined.append(old)
                add(old.get("magnets", []), all_magnets)
                add(old.get("torrents", []), all_torrents)
            except (OSError, ValueError):
                pass
            continue

        record = {
            "source_url": url,
            "fetched_at": datetime.now(timezone.utc).isoformat(),
        }
        if model_info:
            record["owner"], record["model"] = model_info[1], model_info[2]

        errors = {}
        magnets, torrents = [], []
        hashes = []
        attempts = ok = 0

        # ---- 1. Page scraping ----------------------------------------------
        if scrape_page:
            attempts += 1
            parsed_url = urlparse(url)
            base = f"{parsed_url.scheme}://{parsed_url.netloc}"
            if args.respect_robots and not robots_allows(
                    robots_cache, base, url, HEADERS["User-Agent"]):
                errors["page"] = "disallowed by robots.txt"
                print("    page: blocked by robots.txt")
            else:
                try:
                    html = fetch(session, url).text
                    page = extract_links(html, url)
                    record["page"] = page
                    add(page["magnets"], magnets)
                    add(page["torrents"], torrents)
                    ok += 1
                    hint = ""
                    if not page["magnets"] and not page["torrents"]:
                        hint = " - nothing in the HTML; the page may be built by JavaScript"
                    print(f"    page: ok ({len(page['magnets'])} magnet, "
                          f"{len(page['torrents'])} .torrent){hint}")
                except requests.RequestException as e:
                    errors["page"] = str(e)
                    print(f"    page: failed ({e})")

        # ---- 2. API endpoints ----------------------------------------------
        if not args.no_api:
            if not model_info:
                print("    api: skipped (could not find owner/model in URL)")
            else:
                base, owner, model = model_info
                for ep in args.endpoints:
                    attempts += 1
                    api_url = api_url_for(base, owner, model, ep)
                    if args.respect_robots and not robots_allows(
                            robots_cache, base, api_url, HEADERS["User-Agent"]):
                        errors[ep] = "disallowed by robots.txt"
                        print(f"    {ep}: blocked by robots.txt")
                        continue
                    try:
                        data = fetch_json(session, api_url)
                        record[ep] = data
                        found = find_magnets_in_json(data)

                        swarm_count = 0
                        if ep == "swarms":
                            details = parse_swarms(data)
                            swarm_count = len(details)
                            for d in details:
                                if not d["magnet"] and d["infohash"] and not args.no_build:
                                    d["magnet"] = build_magnet(d["infohash"], model, args.tracker)
                                if d["magnet"]:
                                    add_magnet(d["magnet"], magnets)
                            if details:
                                record["swarm_details"] = details
                        for m in found:
                            add_magnet(m, magnets)

                        built = 0
                        if not args.no_build:
                            have = {btih_of(m) for m in magnets}
                            for h, m in find_hash_magnets(
                                    data, model, args.hash_keys, args.tracker).items():
                                if h.lower() not in have:
                                    magnets.append(m)
                                    have.add(h.lower())
                                    hashes.append(h)
                                    built += 1

                        ok += 1
                        extra = f" + {built} built from info hashes" if built else ""
                        swarms_note = f", {swarm_count} swarm(s) listed" if ep == "swarms" else ""
                        print(f"    {ep}: ok ({len(found)} magnet{swarms_note}{extra})")
                        if isinstance(data, dict) and "_raw_text" in data:
                            print(f"      ! {ep} did not return JSON (login page or bot check?): "
                                  f"{data['_raw_text'][:100]!r}")
                        if args.debug:
                            if isinstance(data, dict):
                                print(f"      keys: {list(data)[:15]}")
                            elif isinstance(data, list):
                                print(f"      list of {len(data)} item(s)")
                            for path_, val in scan_candidates(data):
                                print(f"      {path_} = {val}")
                    except requests.RequestException as e:
                        errors[ep] = str(e)
                        print(f"    {ep}: failed ({e})")
                    time.sleep(0.3)

        record["magnets"] = magnets
        record["torrents"] = torrents
        if hashes:
            record["info_hashes"] = hashes
        if errors:
            record["errors"] = errors
            for msg in errors.values():
                error_counter[str(msg)[:90]] += 1
        total_ok += ok
        total_attempts += attempts

        add(magnets, all_magnets)
        add(torrents, all_torrents)

        out_path.write_text(json.dumps(record, indent=2, ensure_ascii=False), encoding="utf-8")
        print(f"    total: {len(magnets)} magnet, {len(torrents)} .torrent -> saved {out_path}")
        combined.append(record)

        if attempts and ok == 0:
            failed.append(url)

        if i < len(urls):
            time.sleep(args.delay)

    if args.dry_run:
        print(f"\nDry run: {len(urls)} URL(s) checked, no requests made.")
        if failed:
            print(f"{len(failed)} URL(s) could not be converted:")
            for u in failed:
                print(f"  {u}")
        return

    # ---- Summary / outputs --------------------------------------------------
    print(f"\nMagnet links (unique): {len(all_magnets)}")
    for m in all_magnets:
        print(m)

    if all_magnets:
        mpath = outdir / args.magnets_out
        mpath.write_text("\n".join(all_magnets) + "\n", encoding="utf-8")
        print(f"\nMagnets saved to {mpath}")
    else:
        print("\nNo magnet links found.")
        print(f"Requests succeeded: {total_ok}/{total_attempts}")
        if error_counter:
            print("Errors seen:")
            for msg, n in error_counter.most_common(5):
                print(f"  {n}x {msg}")
        if total_attempts and total_ok == 0:
            print("-> Every request failed, so there was nothing to extract from. "
                  "Check the errors above (403 = blocked/login, 404 = wrong path, "
                  "connection errors = network/DNS).")
        else:
            print("-> The requests worked but contained no magnet links or info hashes.\n"
                  "   Re-run ONE link with --debug to see what the API returns, e.g.:\n"
                  "   python extract_torrents.py URL -d debug_out --debug\n"
                  "   If the hash is under an unusual key, pass it with --hash-keys KEYNAME.")

    if args.output:
        lines = list(all_magnets) + ([] if args.magnets_only else all_torrents)
        if lines:
            with open(args.output, "w", encoding="utf-8") as f:
                f.write("\n".join(lines) + "\n")
            print(f"All links saved to {args.output}")

    if args.combined:
        Path(args.combined).write_text(
            json.dumps(combined, indent=2, ensure_ascii=False), encoding="utf-8")
        print(f"Combined JSON: {args.combined}")

    if failed:
        print(f"\n{len(failed)} link(s) fully failed or were skipped:")
        for u in failed:
            print(f"  {u}")


if __name__ == "__main__":
    time.sleep(1)
    main()
