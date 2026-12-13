#!/usr/bin/env python3
"""
Extract magnet links and .torrent file links from web pages, and fetch the
JSON API endpoints (/detail and /swarms) for each link. One JSON file per link.

Install:  pip install requests beautifulsoup4

Usage:
    python extract_torrents.py https://example.com/some-page
    python extract_torrents.py -f urls.txt -d results
    python extract_torrents.py -f urls.txt -d results --combined all.json --delay 2
    python extract_torrents.py -f urls.txt -d results --no-api        # page scraping only
    python extract_torrents.py -f urls.txt -d results --no-page       # API only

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
import json
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urljoin, urlparse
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
def read_urls(path: str) -> list[str]:
    """Read URLs from a text file, skipping blanks/comments and duplicates."""
    urls, seen = [], set()
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if line not in seen:
                seen.add(line)
                urls.append(line)
    return urls


def parse_model(url: str):
    """Return (base, owner, model) from a model URL, or None if it doesn't fit."""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return None
    base = f"{parsed.scheme}://{parsed.netloc}"
    parts = [p for p in parsed.path.split("/") if p]
    if len(parts) >= 2 and parts[0].lower() == "api" and parts[1].lower() == "models":
        parts = parts[2:]
    elif parts and parts[0].lower() == "models":
        parts = parts[1:]
    if len(parts) < 2:
        return None
    return base, parts[0], parts[1]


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
    parser.add_argument("--endpoints", nargs="+", default=DEFAULT_ENDPOINTS,
                        help="API endpoints to call (default: detail swarms)")
    parser.add_argument("--no-page", action="store_true", help="Skip scraping the page HTML")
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
    args = parser.parse_args()

    if not args.url and not args.file:
        parser.error("provide a URL or use -f/--file with a list of URLs")
    if args.no_page and args.no_api:
        parser.error("--no-page and --no-api together leave nothing to do")

    urls = []
    if args.file:
        try:
            urls.extend(read_urls(args.file))
        except OSError as e:
            sys.exit(f"Could not read {args.file}: {e}")
    if args.url and args.url not in urls:
        urls.append(args.url)
    if not urls:
        sys.exit("No URLs to visit.")

    outdir = Path(args.outdir)
    outdir.mkdir(parents=True, exist_ok=True)

    session = requests.Session()
    session.headers.update(HEADERS)

    robots_cache: dict = {}
    seen_models: set = set()
    all_magnets, all_torrents = [], []
    combined, failed = [], []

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

        if model_info:
            key = (model_info[0], model_info[1].lower(), model_info[2].lower())
            if key in seen_models:
                print("    duplicate of an earlier link, skipping")
                continue
            seen_models.add(key)

        out_path = outdir / (file_stem(url, model_info) + ".json")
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
        attempts = ok = 0

        # ---- 1. Page scraping ----------------------------------------------
        if not args.no_page:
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
                    print(f"    page: ok ({len(page['magnets'])} magnet, "
                          f"{len(page['torrents'])} .torrent)")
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
                    api_url = f"{base}/api/models/{owner}/{model}/{ep}"
                    if args.respect_robots and not robots_allows(
                            robots_cache, base, api_url, HEADERS["User-Agent"]):
                        errors[ep] = "disallowed by robots.txt"
                        print(f"    {ep}: blocked by robots.txt")
                        continue
                    try:
                        data = fetch_json(session, api_url)
                        record[ep] = data
                        found = find_magnets_in_json(data)
                        add(found, magnets)
                        ok += 1
                        print(f"    {ep}: ok ({len(found)} magnet)")
                    except requests.RequestException as e:
                        errors[ep] = str(e)
                        print(f"    {ep}: failed ({e})")
                    time.sleep(0.3)

        record["magnets"] = magnets
        record["torrents"] = torrents
        if errors:
            record["errors"] = errors

        add(magnets, all_magnets)
        add(torrents, all_torrents)

        out_path.write_text(json.dumps(record, indent=2, ensure_ascii=False), encoding="utf-8")
        print(f"    total: {len(magnets)} magnet, {len(torrents)} .torrent -> saved {out_path}")
        combined.append(record)

        if attempts and ok == 0:
            failed.append(url)

        if i < len(urls):
            time.sleep(args.delay)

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
    main()
