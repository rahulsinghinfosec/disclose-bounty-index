# disclose.io bounty directory

A Python scraper and daily GitHub Actions pipeline that answers one question:

> Which companies in the [disclose.io VDP directory](https://directory.disclose.io/)
> currently offer a bounty?

It publishes a searchable, daily-updated dashboard to GitHub Pages.

**Live output:** `https://<your-github-username>.github.io/<repo>/`

---

## How detection works

The directory is a static Hugo site. Every program page contains one of two
maturity widgets. Both are treated as a bounty:

**1. `mas-chip` signals** — the format from the original request:

```html
<span class="mas-chip "
      data-maturity-attr="offers_bounty" data-maturity-state="guessed"
      title="inferred">
  <i class="mas-dot mas-dot-guessed"></i>Offers a bounty
</span>
```

Detected when `title="inferred"` (or another positive state that is not
`not_set` / `unmet`).

**2. `mat-item` checklists** — used on other program pages:

```html
<div class="mat-item" data-maturity-attr="offers_bounty"
     data-maturity-label="Offers bounty" data-maturity-verifiable="false">
  <svg class="mat-icon icon-check" ...></svg>
  <span class="met">Offers bounty</span>
  <span class="sr-only"> — met</span>
</div>
```

Detected when the checklist item is marked `met`.

### Fast path: the directory's public JSON:API

Fetching all ~28,000 detail pages every day is slow and puts unnecessary load on
the site. The directory frontend itself uses a public JSON:API:

```
https://api.disclosebot.io/v1/p/directories/adf701/organizations
```

The API returns all 28,164 organizations in 939 pages of 30 records. Its
`offers_bounty` flag gives a candidate set in about a minute. The scraper then
fetches only those candidates' HTML pages and applies the exact
`title="inferred"` / `met` rules above.

The API flag and the HTML signal normally agree. Sometimes the page's maturity
chip is `not_set` while the API still knows about a bounty from the policy
analysis (Airbnb is a good example). Those candidates are kept and labelled
`api`, so the default list is complete. They are also counted in `meta.json`
under `conflicts`.

For the strict page-confirmed set, drop `api`:

```bash
python scraper.py --evidence inferred,met
```

If the API is unavailable, `--source auto` (the default) falls back to crawling
all 28k pages from `sitemap.xml`.

### Evidence values

| `evidence` | Meaning |
|---|---|
| `inferred` | Page has `offers_bounty` with `title="inferred"` |
| `met` | Page's checklist entry for `offers_bounty` is `met` |
| `api` | API says bounty; page did not show an inferred/met signal (included by default) |

## Quick start

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# Full run using the fast API path (~1-2 minutes)
python scraper.py --out docs

# Strict page-confirmed set (drop API-only candidates)
python scraper.py --out docs --evidence inferred,met

# Only the strict title="inferred" set
python scraper.py --out docs --evidence inferred

# Force the original full HTML crawl (~28,000 pages)
python scraper.py --out docs --source html --concurrency 6

# Test quickly (still fetches the API index, but checks only 20 candidates)
python scraper.py --out docs --limit 20

# Preview the dashboard locally
python -m http.server 8000 --directory docs
# open http://localhost:8000
```

Run the parser tests without touching the network:

```bash
python -m unittest discover -s tests -v
```

### CLI options

| Option | Default | Description |
|---|---|---|
| `--out` | `docs` | Output directory |
| `--source` | `auto` | `auto`, `api`, or `html` |
| `--concurrency` | `8` | Parallel API/sitemap requests |
| `--detail-concurrency` | `4` | Parallel HTML detail requests |
| `--limit` | `0` | Process only the first N pages/candidates (0 = all) |
| `--verify-details` | on | Check API candidates against their HTML pages |
| `--no-verify-details` | — | Skip HTML checks; requires `--evidence api` |
| `--timeout` | `30` | Per-request read timeout in seconds |
| `--evidence` | `inferred,met,api` | Evidence types to include; drop `api` for the strict page-confirmed set |
| `--user-agent` | built-in | HTTP User-Agent; set it to your repo URL |
| `--template` | `templates/index.html` | Dashboard template |

The scraper retries transient `429`/`502`/`503`/`504` responses with
exponential backoff, honours `Retry-After`, pauses all workers together when the
origin is struggling, and keeps yesterday's confirmed entry if a known bounty
page fails to load.

## Output files

| File | Contents |
|---|---|
| `docs/index.html` | Searchable dashboard (GitHub Pages entry point) |
| `docs/data/bounties.json` | Current bounty programs |
| `docs/data/bounties.csv` | Spreadsheet-friendly export |
| `docs/data/meta.json` | Run metadata, counts, conflicts, failed URLs |
| `docs/data/history.json` | Last 365 daily runs with additions/removals |

Example `bounties.json`:

```json
{
  "generated_at": "2026-12-04T12:00:00+00:00",
  "source": "https://api.disclosebot.io/v1/p/directories/adf701/organizations",
  "source_mode": "api",
  "count": 1270,
  "programs": [
    {
      "name": "Atlassian",
      "slug": "atlassian-93e9df",
      "url": "https://directory.disclose.io/o/atlassian-93e9df",
      "evidence": "inferred",
      "state": "guessed",
      "maturity_level": 5,
      "maturity_score": 100.0,
      "claimed": false
    }
  ]
}
```

## GitHub Pages setup

1. Create a new GitHub repository and push this project to the default branch:

   ```bash
   git init
   git add .
   git commit -m "Initial bounty directory scraper"
   git branch -M main
   git remote add origin https://github.com/<you>/<repo>.git
   git push -u origin main
   ```

2. In the repository, open **Settings → Pages**.
3. Under **Build and deployment → Source**, choose **GitHub Actions**.
   Do **not** choose "Deploy from a branch"; the workflow deploys a Pages
   artifact directly.
4. Open **Actions → Update bounty directory → Run workflow** to do the first run
   without waiting for the schedule.
5. When the run finishes, GitHub prints the Pages URL, and the workflow's
   `github-pages` environment contains it.

The workflow runs daily at **03:17 UTC** and can also be started manually. It:

- installs dependencies and runs `scraper.py`,
- commits the refreshed files in `docs/` (so the daily history is preserved),
- uploads `docs/` as a Pages artifact,
- deploys it to GitHub Pages.

If the default branch is protected against direct pushes, either allow
`github-actions[bot]` to push or remove the "Commit updated data" step. The
Pages deployment still works without it.

## Runtime and politeness

- API path: 939 API requests + ~1,270 detail checks. Typically **2–4 minutes**.
- HTML fallback: ~28,000 requests. At the default concurrency of 6–8, expect
  roughly **15–40 minutes**, depending on the origin.
- The workflow has a 90-minute timeout and fails visibly if more than 2% of
  pages cannot be fetched during a full HTML crawl.
- The site's `robots.txt` explicitly allows bots, including AI agents. Keep
  concurrency modest and use a descriptive `--user-agent` with your repo URL.

The API only accepts requests carrying the directory's browser origin. The
scraper sends `Origin: https://directory.disclose.io`, exactly as the site's own
frontend does. No credentials or private data are used.

## Project layout

```text
.
├── .github/workflows/daily.yml   # tests + daily scrape + commit + Pages deploy
├── scraper.py                    # API fast path, HTML parser, outputs
├── templates/index.html          # dashboard template
├── tests/test_parser.py          # offline parser tests
├── requirements.txt
└── docs/                         # generated output (published to Pages)
    ├── index.html
    └── data/
        ├── bounties.json
        ├── bounties.csv
        ├── meta.json
        └── history.json
```

## Disclaimer

This project is not affiliated with disclose.io. Program data can change or be
inferred incorrectly by the source directory; always verify a program's current
policy and reward terms on the company's own page before relying on it.
