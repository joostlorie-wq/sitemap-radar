# sitemap-radar

Treat a competitor's XML sitemap as a **deployment changelog**.

A site changes its sitemap every time it ships something. Compare two snapshots a week apart and you can see what was added structurally (a new category, a location-page rollout, a new content cluster), often before it shows up in rankings.

## What it does

- Fetches a sitemap or sitemap index (follows child sitemaps, supports gzip)
- Saves a JSON snapshot of every `loc` + `lastmod` pair
- Diffs against the previous snapshot of the same domain: `NEW`, `REMOVED`, `LASTMOD_CHANGED`
- Groups changes per directory, so patterns stand out instead of a flat URL list
- Writes a Markdown report and a CSV

## Usage

```bash
pip install -r requirements.txt
python sitemap_diff.py https://example.com/sitemap.xml --group-depth 1
```

| Flag | Default | Meaning |
|---|---|---|
| `--group-depth` | 1 | Path segments that define a "directory" (`/mens/linen/` groups under `/mens/` at depth 1) |
| `--output-dir` | `./snapshots` | Where snapshots and reports go |
| `--max-sitemaps` / `--max-urls` | 50 / 20000 | Safety caps; the script warns when one is hit |

The first run on a domain only stores a baseline. Run it again a week later to get the diff.

## Reading the output

Treat `NEW` / `REMOVED` as the strong signal. `lastmod` is unreliable, because many CMSs stamp every page on each rebuild. Treat `LASTMOD_CHANGED` as a weak hint that deserves a spot-check, never as proof.

## Idea

Inspired by an SEO tip on LinkedIn, turned into a repeatable process. Scheduling it weekly (cron or GitHub Actions) gives you a competitor changelog for free.
