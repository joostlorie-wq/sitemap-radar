#!/usr/bin/env python3
"""
sitemap-radar — treat a (competitor's) XML sitemap as a deployment changelog.

Fetches a sitemap (or sitemap index, recursing into child sitemaps, gzip
supported), snapshots every <loc>+<lastmod> pair, and diffs it against the
most recent previous snapshot for the same domain: NEW / REMOVED / UNCHANGED /
LASTMOD_CHANGED, grouped by top-level directory so patterns (a new /mens/
cluster, a location-page rollout, a directory going quiet) are visible instead
of buried in a flat URL list.

lastmod is often unreliable (many CMSs stamp it on every rebuild regardless of
real content change) — treat NEW/REMOVED as the strong signal, LASTMOD_CHANGED
as a weak one worth a spot-check, not gospel.

Usage:
    python sitemap_diff.py https://competitor.com/sitemap.xml
    python sitemap_diff.py https://competitor.com/sitemap_index.xml --group-depth 2
"""
import argparse
import csv
import gzip
import io
import json
import os
import sys
import time
from collections import defaultdict
from datetime import datetime, timezone
from urllib.parse import urlsplit
from xml.etree import ElementTree

import requests

USER_AGENT = "Mozilla/5.0 (compatible; SitemapRadar/1.0)"
HARD_MAX_SITEMAPS = 200   # safety cap on child sitemaps fetched from one index
HARD_MAX_URLS = 100_000   # safety cap on total <url> entries collected


def local_tag(elem):
    # sitemap XML uses a default namespace (http://www.sitemaps.org/schemas/sitemap/0.9)
    # that varies in prefix/casing across CMSs — match on local tag name only.
    return elem.tag.rsplit("}", 1)[-1].lower()


def fetch_xml_bytes(url, session, timeout=20):
    resp = session.get(url, timeout=timeout)
    resp.raise_for_status()
    content = resp.content
    if url.lower().endswith(".gz") or resp.headers.get("Content-Encoding") == "gzip" and content[:2] == b"\x1f\x8b":
        content = gzip.GzipFile(fileobj=io.BytesIO(content)).read()
    elif content[:2] == b"\x1f\x8b":
        content = gzip.GzipFile(fileobj=io.BytesIO(content)).read()
    return content


def parse_sitemap(xml_bytes):
    """Returns (kind, entries) where kind is 'index' or 'urlset'.
    For 'index': entries is a list of child sitemap URLs.
    For 'urlset': entries is a list of (loc, lastmod) tuples.
    """
    root = ElementTree.fromstring(xml_bytes)
    root_tag = local_tag(root)
    if root_tag == "sitemapindex":
        children = []
        for sitemap_el in root:
            if local_tag(sitemap_el) != "sitemap":
                continue
            loc = None
            for child in sitemap_el:
                if local_tag(child) == "loc":
                    loc = (child.text or "").strip()
            if loc:
                children.append(loc)
        return "index", children
    elif root_tag == "urlset":
        urls = []
        for url_el in root:
            if local_tag(url_el) != "url":
                continue
            loc = None
            lastmod = None
            for child in url_el:
                tag = local_tag(child)
                if tag == "loc":
                    loc = (child.text or "").strip()
                elif tag == "lastmod":
                    lastmod = (child.text or "").strip() or None
            if loc:
                urls.append((loc, lastmod))
        return "urlset", urls
    else:
        raise ValueError(f"Unrecognized sitemap root element: <{root_tag}>")


def collect_urls(start_url, session, delay, max_sitemaps, max_urls):
    max_sitemaps = min(max_sitemaps, HARD_MAX_SITEMAPS)
    max_urls = min(max_urls, HARD_MAX_URLS)

    to_fetch = [start_url]
    fetched_sitemaps = set()
    urls = {}  # loc -> lastmod
    truncated_sitemaps = False
    truncated_urls = False

    while to_fetch:
        if len(fetched_sitemaps) >= max_sitemaps:
            truncated_sitemaps = True
            break
        sitemap_url = to_fetch.pop(0)
        if sitemap_url in fetched_sitemaps:
            continue
        fetched_sitemaps.add(sitemap_url)

        try:
            xml_bytes = fetch_xml_bytes(sitemap_url, session)
            kind, entries = parse_sitemap(xml_bytes)
        except Exception as e:
            print(f"  ! failed to fetch/parse {sitemap_url}: {e}", file=sys.stderr)
            continue

        if kind == "index":
            print(f"  index: {sitemap_url} -> {len(entries)} child sitemap(s)", file=sys.stderr)
            to_fetch.extend(entries)
        else:
            print(f"  urlset: {sitemap_url} -> {len(entries)} url(s)", file=sys.stderr)
            for loc, lastmod in entries:
                if len(urls) >= max_urls:
                    truncated_urls = True
                    break
                urls[loc] = lastmod

        time.sleep(delay)

    return urls, truncated_sitemaps, truncated_urls


def directory_key(url, group_depth):
    path = urlsplit(url).path
    segments = [s for s in path.split("/") if s]
    if not segments:
        return "(root)"
    key_segments = segments[:group_depth]
    return "/" + "/".join(key_segments) + "/"


def load_previous_snapshot(domain_dir, before_timestamp_file):
    if not os.path.isdir(domain_dir):
        return None
    candidates = sorted(
        f for f in os.listdir(domain_dir)
        if f.endswith(".json") and f != before_timestamp_file
    )
    if not candidates:
        return None
    with open(os.path.join(domain_dir, candidates[-1]), "r", encoding="utf-8") as f:
        return candidates[-1], json.load(f)


def diff_snapshots(previous_urls, current_urls):
    prev_set = set(previous_urls)
    curr_set = set(current_urls)

    new_urls = curr_set - prev_set
    removed_urls = prev_set - curr_set
    shared_urls = curr_set & prev_set

    lastmod_changed = []
    unchanged = []
    for url in shared_urls:
        if previous_urls[url] != current_urls[url]:
            lastmod_changed.append(url)
        else:
            unchanged.append(url)

    return {
        "NEW": sorted(new_urls),
        "REMOVED": sorted(removed_urls),
        "LASTMOD_CHANGED": sorted(lastmod_changed),
        "UNCHANGED": sorted(unchanged),
    }


def write_report(output_dir, domain_slug, timestamp, diff, group_depth, previous_label, current_count, previous_count):
    report_path = os.path.join(output_dir, domain_slug, f"{timestamp}_diff.md")
    csv_path = os.path.join(output_dir, domain_slug, f"{timestamp}_diff.csv")

    by_dir = defaultdict(lambda: defaultdict(list))
    for status in ("NEW", "REMOVED", "LASTMOD_CHANGED"):
        for url in diff[status]:
            by_dir[directory_key(url, group_depth)][status].append(url)

    lines = []
    lines.append(f"# Sitemap diff — {domain_slug}")
    lines.append("")
    lines.append(f"Previous snapshot: `{previous_label}` ({previous_count} URLs)")
    lines.append(f"Current snapshot: `{timestamp}` ({current_count} URLs)")
    lines.append("")
    lines.append(f"- NEW: {len(diff['NEW'])}")
    lines.append(f"- REMOVED: {len(diff['REMOVED'])}")
    lines.append(f"- LASTMOD_CHANGED: {len(diff['LASTMOD_CHANGED'])} (unreliable signal — spot-check, don't trust blindly)")
    lines.append(f"- UNCHANGED: {len(diff['UNCHANGED'])}")
    lines.append("")
    lines.append(f"## Grouped by directory (depth {group_depth})")
    lines.append("")

    dir_summary = []
    for d, statuses in by_dir.items():
        dir_summary.append((d, len(statuses.get("NEW", [])), len(statuses.get("REMOVED", [])), len(statuses.get("LASTMOD_CHANGED", []))))
    dir_summary.sort(key=lambda row: (row[1] + row[2]), reverse=True)

    lines.append("| Directory | New | Removed | Lastmod changed |")
    lines.append("|---|---|---|---|")
    for d, n_new, n_removed, n_changed in dir_summary:
        lines.append(f"| {d} | {n_new} | {n_removed} | {n_changed} |")
    lines.append("")

    for d, n_new, n_removed, n_changed in dir_summary:
        if n_new == 0 and n_removed == 0:
            continue
        lines.append(f"### {d}")
        for url in by_dir[d].get("NEW", []):
            lines.append(f"- NEW: {url}")
        for url in by_dir[d].get("REMOVED", []):
            lines.append(f"- REMOVED: {url}")
        lines.append("")

    with open(report_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))

    with open(csv_path, "w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["status", "url", "directory"])
        for status in ("NEW", "REMOVED", "LASTMOD_CHANGED", "UNCHANGED"):
            for url in diff[status]:
                writer.writerow([status, url, directory_key(url, group_depth)])

    return report_path, csv_path


def main():
    parser = argparse.ArgumentParser(description="sitemap-radar: snapshot a sitemap and diff vs. the previous run")
    parser.add_argument("sitemap_url", help="Sitemap or sitemap-index URL, e.g. https://competitor.com/sitemap.xml")
    parser.add_argument("--output-dir", default="./snapshots", help="Base output directory")
    parser.add_argument("--domain-slug", default=None, help="Subfolder name (default: derived from domain)")
    parser.add_argument("--group-depth", type=int, default=1, help="How many path segments define a 'directory' for grouping (default 1, e.g. /mens/)")
    parser.add_argument("--delay", type=float, default=0.5, help="Minimum seconds between child-sitemap requests")
    parser.add_argument("--max-sitemaps", type=int, default=50, help=f"Max child sitemaps to fetch from an index (hard cap {HARD_MAX_SITEMAPS})")
    parser.add_argument("--max-urls", type=int, default=20000, help=f"Max total URLs to collect (hard cap {HARD_MAX_URLS})")
    args = parser.parse_args()

    domain_slug = args.domain_slug or urlsplit(args.sitemap_url).netloc.replace(":", "_")
    domain_dir = os.path.join(args.output_dir, domain_slug)
    os.makedirs(domain_dir, exist_ok=True)

    timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H%M%SZ")
    current_filename = f"{timestamp}.json"

    session = requests.Session()
    session.headers.update({"User-Agent": USER_AGENT})

    print(f"Fetching {args.sitemap_url} ...", file=sys.stderr)
    current_urls, truncated_sitemaps, truncated_urls = collect_urls(
        args.sitemap_url, session, args.delay, args.max_sitemaps, args.max_urls
    )

    if not current_urls:
        print("No URLs found — check the sitemap URL (and that it isn't behind a redirect/paywall/robots block).", file=sys.stderr)
        sys.exit(1)

    snapshot = {
        "source_url": args.sitemap_url,
        "fetched_at": datetime.now(timezone.utc).isoformat(),
        "url_count": len(current_urls),
        "truncated_sitemaps": truncated_sitemaps,
        "truncated_urls": truncated_urls,
        "urls": current_urls,
    }
    with open(os.path.join(domain_dir, current_filename), "w", encoding="utf-8") as f:
        json.dump(snapshot, f, ensure_ascii=False, indent=2)

    print(f"\nSnapshot saved: {os.path.join(domain_dir, current_filename)} ({len(current_urls)} URLs)", file=sys.stderr)
    if truncated_sitemaps:
        print(f"  WARNING: hit --max-sitemaps cap ({args.max_sitemaps}) — not all child sitemaps were fetched, raise the cap for full coverage.", file=sys.stderr)
    if truncated_urls:
        print(f"  WARNING: hit --max-urls cap ({args.max_urls}) — not all URLs were collected, raise the cap for full coverage.", file=sys.stderr)

    previous = load_previous_snapshot(domain_dir, current_filename)
    if previous is None:
        print("\nNo previous snapshot for this domain — this run is the baseline. Run again later (e.g. in a week) to see a diff.", file=sys.stderr)
        return

    previous_label, previous_snapshot = previous
    previous_urls = previous_snapshot.get("urls", {})

    diff = diff_snapshots(previous_urls, current_urls)
    report_path, csv_path = write_report(
        args.output_dir, domain_slug, timestamp, diff, args.group_depth,
        previous_label, len(current_urls), len(previous_urls),
    )

    print("\n--- Diff summary ---", file=sys.stderr)
    print(f"Previous: {previous_label} ({len(previous_urls)} URLs)", file=sys.stderr)
    print(f"Current:  {current_filename} ({len(current_urls)} URLs)", file=sys.stderr)
    print(f"NEW: {len(diff['NEW'])}  REMOVED: {len(diff['REMOVED'])}  LASTMOD_CHANGED: {len(diff['LASTMOD_CHANGED'])}  UNCHANGED: {len(diff['UNCHANGED'])}", file=sys.stderr)
    print(f"Report: {report_path}", file=sys.stderr)
    print(f"CSV: {csv_path}", file=sys.stderr)


if __name__ == "__main__":
    main()
