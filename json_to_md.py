#!/usr/bin/env python3
"""
Convert the JSON results from extract_torrents.py into a Markdown file that
reads well on GitHub (awesome-list style).

Each model shows its name and magnet link(s) directly. Everything else
(details, swarms, source page, .torrent files) is given as links.

No extra packages needed (standard library only).

Usage:
    python json_to_md.py -i results -o README.md
    python json_to_md.py -i all.json -o README.md --style table
    python json_to_md.py -i results -o README.md --title "Awesome Model Torrents" \
        --description "A curated list of model magnet links."

Input (-i) can be:
    - a folder of per-link .json files (the "results" folder), or
    - a combined JSON file (the --combined output of extract_torrents.py)

Styles:
    list   (default) one section per model, magnet in a copyable code block
    table  one row per model: | Model | Magnet | Links |
"""

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse

# Keys in a record that are NOT API endpoints
KNOWN_KEYS = {
    "source_url", "fetched_at", "owner", "model",
    "page", "magnets", "torrents", "errors", "info_hashes", "swarm_details",
}

ENDPOINT_LABELS = {"detail": "Details", "swarms": "Swarms"}


# --------------------------------------------------------------------------
# Loading
# --------------------------------------------------------------------------
def as_records(data) -> list[dict]:
    if isinstance(data, list):
        return [d for d in data if isinstance(d, dict) and "source_url" in d]
    if isinstance(data, dict) and "source_url" in data:
        return [data]
    return []


def load_records(path: str) -> list[dict]:
    p = Path(path)
    if not p.exists():
        sys.exit(f"Input not found: {path}")

    files = sorted(p.glob("*.json")) if p.is_dir() else [p]
    records = []
    for f in files:
        try:
            records.extend(as_records(json.loads(f.read_text(encoding="utf-8"))))
        except (OSError, ValueError) as e:
            print(f"warning: could not read {f}: {e}", file=sys.stderr)

    # De-duplicate (a combined file inside the results folder would repeat records)
    unique = {}
    for r in records:
        unique[display_name(r).lower()] = r
    return list(unique.values())


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------
def display_name(rec: dict) -> str:
    if rec.get("owner") and rec.get("model"):
        return f"{rec['owner']}/{rec['model']}"
    p = urlparse(rec["source_url"])
    return (p.netloc + p.path).strip("/") or rec["source_url"]


def is_api_url(url: str) -> bool:
    return "/api/" in urlparse(url).path.lower()


def page_url(rec: dict):
    """The model's page: https://host/owner/model (built from the record), else the source page."""
    if rec.get("owner") and rec.get("model"):
        p = urlparse(rec["source_url"])
        return (f"{p.scheme}://{p.netloc}/{quote(str(rec['owner']), safe='-._~')}/"
                f"{quote(str(rec['model']), safe='-._~')}")
    url = rec["source_url"]
    return None if is_api_url(url) else url


def api_links(rec: dict) -> list[tuple[str, str]]:
    """Links to every API endpoint that was fetched for this model."""
    if not (rec.get("owner") and rec.get("model")):
        return []
    p = urlparse(rec["source_url"])
    base = f"{p.scheme}://{p.netloc}"
    endpoints = [k for k in rec if k not in KNOWN_KEYS]
    # detail first, swarms second, anything else after
    endpoints.sort(key=lambda k: (k not in ENDPOINT_LABELS, list(ENDPOINT_LABELS).index(k)
                                  if k in ENDPOINT_LABELS else 99, k))
    return [
        (ENDPOINT_LABELS.get(ep, ep.replace("_", " ").title()),
         f"{base}/api/models/{rec['owner']}/{rec['model']}/{ep}")
        for ep in endpoints
    ]


def all_links(rec: dict) -> list[tuple[str, str]]:
    links = []
    page = page_url(rec)
    if page:
        links.append(("Page", page))
    links.extend(api_links(rec))
    links.extend(webseed_links(rec))
    for i, t in enumerate(rec.get("torrents", []), 1):
        label = ".torrent" if len(rec.get("torrents", [])) == 1 else f".torrent {i}"
        links.append((label, t))
    return links


def magnet_label(magnet: str) -> str:
    """A short human label for a magnet: its display name, else part of its hash."""
    q = parse_qs(urlparse(magnet).query)
    dn = (q.get("dn") or [""])[0].strip()
    if dn:
        return dn
    xt = (q.get("xt") or [""])[0]
    return xt.split(":")[-1][:12] if xt else "magnet"


def btih(magnet: str) -> str:
    for xt in parse_qs(urlparse(magnet).query).get("xt", []):
        if xt.lower().startswith("urn:btih:"):
            return xt.split(":")[-1].lower()
    return ""


def magnet_entries(rec: dict) -> list[dict]:
    """
    Magnets to show for a model. Entries from the /swarms API come first and are
    labelled with their revision / license / review date; any other magnets
    (e.g. found on the page) follow.
    """
    entries, seen = [], set()
    for d in rec.get("swarm_details") or []:
        m = d.get("magnet")
        if not m or btih(m) in seen:
            continue
        seen.add(btih(m))
        parts = []
        rev = str(d.get("revision") or "")
        if rev:
            parts.append(f"revision {rev[:7]}")
        if d.get("license"):
            parts.append(str(d["license"]))
        if d.get("reviewed_at"):
            parts.append(f"reviewed {str(d['reviewed_at'])[:10]}")
        entries.append({"magnet": m, "label": " · ".join(parts), "rev": rev[:7]})
    for m in rec.get("magnets", []):
        if btih(m) in seen and btih(m):
            continue
        seen.add(btih(m))
        entries.append({"magnet": m, "label": "", "rev": ""})
    if len(entries) > 1:
        for e in entries:
            if not e["label"]:
                e["label"] = magnet_label(e["magnet"])
    return entries


def webseed_links(rec: dict) -> list[tuple[str, str]]:
    """Web-seed (ws=) URLs embedded in the magnets, as links."""
    entries = magnet_entries(rec)
    links = []
    for e in entries:
        for ws in parse_qs(urlparse(e["magnet"]).query).get("ws", []):
            label = "Web seed" if len(entries) == 1 or not e["rev"] else f"Web seed {e['rev']}"
            links.append((label, ws))
    return links


def esc(text: str) -> str:
    """Escape characters that would break Markdown link text / table cells."""
    for ch in ("\\", "[", "]", "|", "<", ">", "*", "_", "`"):
        text = text.replace(ch, "\\" + ch)
    return text


def group_key(name: str) -> str:
    c = name[:1]
    if c.isalpha():
        return c.upper()
    if c.isdigit():
        return "0-9"
    return "Other"


def anchor(key: str) -> str:
    return key.lower()  # "A" -> "a", "0-9" -> "0-9", "Other" -> "other"


def links_line(links: list[tuple[str, str]]) -> str:
    return " · ".join(f"[{esc(label)}]({url})" for label, url in links)


# --------------------------------------------------------------------------
# Rendering
# --------------------------------------------------------------------------
def render_entry_list(rec: dict) -> str:
    name = display_name(rec)
    page = page_url(rec)
    title = f"[{esc(name)}]({page})" if page else esc(name)
    out = [f"### {title}", ""]

    entries = magnet_entries(rec)
    for idx, e in enumerate(entries, 1):
        head = "**🧲 Magnet**" if len(entries) == 1 else f"**🧲 Magnet {idx}**"
        if e["label"]:
            head += f" — {esc(e['label'])}"
        out += [head, "", "```text", e["magnet"], "```", ""]
    if not entries:
        out += ["_No magnet link found._", ""]

    links = [l for l in all_links(rec) if not (page and l[1] == page)]
    if links:
        out += ["**Links:** " + links_line(links), ""]
    return "\n".join(out)


def render_row_table(rec: dict) -> str:
    name = display_name(rec)
    page = page_url(rec)
    title = f"[{esc(name)}]({page})" if page else esc(name)
    cells = []
    for e in magnet_entries(rec):
        code = "`" + e["magnet"].replace("|", "%7C").replace("`", "%60") + "`"
        cells.append((f"{esc(e['label'])}: " if e["label"] else "") + code)
    cell = "<br>".join(cells) or "–"
    links = [l for l in all_links(rec) if not (page and l[1] == page)]
    return f"| {title} | {cell} | {links_line(links) or '–'} |"


def build_markdown(records, title, description, style, include_empty) -> str:
    if not include_empty:
        records = [r for r in records if r.get("magnets")]
    records = sorted(records, key=lambda r: display_name(r).lower())

    groups: dict[str, list[dict]] = {}
    for r in records:
        groups.setdefault(group_key(display_name(r)), []).append(r)

    def sort_key(k):
        return (2, k) if k == "Other" else ((1, k) if k == "0-9" else (0, k))

    keys = sorted(groups, key=sort_key)
    total_magnets = sum(len(r.get("magnets", [])) for r in records)
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    md = [f"# {title}", ""]
    if description:
        md += [f"> {description}", ""]
    md += [
        f"**{len(records)} models · {total_magnets} magnet links** · Last updated {today}",
        "",
        "> **How to use:** copy a magnet link and paste it into your torrent client "
        "(e.g. *File → Add Magnet Link*). GitHub does not make `magnet:` links "
        "clickable, so they are shown as copyable text.",
        "",
    ]

    if not records:
        md += ["_No entries yet._", ""]
        return "\n".join(md)

    md += ["## Contents", "", " · ".join(f"[{k}](#{anchor(k)})" for k in keys), "", "---", ""]

    for k in keys:
        md += [f"## {k}", ""]
        if style == "table":
            md += ["| Model | Magnet | Links |", "|---|---|---|"]
            md += [render_row_table(r) for r in groups[k]]
            md += [""]
        else:
            for r in groups[k]:
                md += [render_entry_list(r)]
        if style == "list":
            md += ["---", ""]

    md += ["_Generated with `json_to_md.py`._", ""]
    return "\n".join(md)


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser(description="Convert torrent JSON results to a GitHub Markdown list")
    ap.add_argument("-i", "--input", default="results",
                    help="Folder of .json files or a combined .json file (default: results)")
    ap.add_argument("-o", "--output", default="README.md", help="Markdown file to write (default: README.md)")
    ap.add_argument("--title", default="Model Magnet Links", help="Title at the top of the file")
    ap.add_argument("--description", default="", help="One-line description under the title")
    ap.add_argument("--style", choices=["list", "table"], default="list",
                    help="Layout: list (default) or table")
    ap.add_argument("--include-empty", action="store_true",
                    help="Also list models that have no magnet link")
    args = ap.parse_args()

    records = load_records(args.input)
    if not records:
        sys.exit("No records found in the input.")

    md = build_markdown(records, args.title, args.description, args.style, args.include_empty)
    Path(args.output).write_text(md, encoding="utf-8")

    shown = [r for r in records if r.get("magnets")] if not args.include_empty else records
    print(f"Wrote {args.output}: {len(shown)} model(s) from {len(records)} record(s).")


if __name__ == "__main__":
    main()
