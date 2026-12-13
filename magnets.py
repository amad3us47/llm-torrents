#!/usr/bin/env python3
"""
Extract magnet links and .torrent file links from a web page.

Install:  pip install requests beautifulsoup4
Usage:    python extract_torrents.py https://example.com/some-page
          python extract_torrents.py https://example.com/page -o links.txt
"""

import argparse
import re
import sys
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    )
}

MAGNET_RE = re.compile(r"magnet:\?xt=urn:btih:[^\s\"'<>]+", re.IGNORECASE)


def fetch(url: str) -> str:
    resp = requests.get(url, headers=HEADERS, timeout=15)
    resp.raise_for_status()
    return resp.text


def extract_links(html: str, base_url: str) -> dict:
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

    return {"magnets": sorted(magnets)}


def main():
    parser = argparse.ArgumentParser(description="Extract torrent links from a page")
    parser.add_argument("url", help="Page URL to scrape")
    parser.add_argument("-o", "--output", help="Save results to this text file")
    args = parser.parse_args()

    try:
        html = fetch(args.url)
    except requests.RequestException as e:
        sys.exit(f"Failed to fetch page: {e}")

    result = extract_links(html, args.url)
    all_links = result["magnets"]

    print(f"Magnet links: {len(result['magnets'])}")
    for link in all_links:
        print(link)

    if args.output and all_links:
        with open(args.output, "w", encoding="utf-8") as f:
            f.write("\n".join(all_links))
        print(f"\nSaved to {args.output}")


if __name__ == "__main__":
    main()
