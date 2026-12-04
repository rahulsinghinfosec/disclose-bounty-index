#!/usr/bin/env python3
"""Find VDP programs that offer a bounty in directory.disclose.io.

Two data paths are supported:

  * API (fast, default): the directory's public JSON:API returns all ~28k
    organizations in 939 pages of 30. Its offers_bounty flag is used to pick
    candidates, then each candidate's HTML page is fetched to confirm the
    signal. This is the same data that renders the directory.
  * HTML (fallback / --source html): crawl sitemap.xml and parse every program
    page. Each page renders one of two maturity widgets:

      - "mas-chip" signals, where a bounty is identified by:
            data-maturity-attr="offers_bounty" ... title="inferred"
      - "mat-item" checklists, where a bounty is identified by:
            data-maturity-attr="offers_bounty" ... <span class="met">Offers bounty</span>

The API flag and the HTML signal normally agree, but the page's maturity chip
can be "not_set" while the API still knows about a bounty from the policy
analysis (for example Airbnb). Those candidates are included with evidence
"api". Use --evidence inferred,met to keep only page-confirmed entries.

Outputs (inside --out, default ./docs):
  data/bounties.json   current bounty programs
  data/bounties.csv    spreadsheet-friendly export
  data/meta.json       run metadata / counts
  data/history.json    daily counts and additions/removals
  index.html           static dashboard for GitHub Pages
"""

from __future__ import annotations

import argparse
import csv
import html as html_lib
import json
import os
import random
import re
import sys
import threading
import time
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

import requests
from requests.adapters import HTTPAdapter

BASE_URL = "https://directory.disclose.io"
SITEMAP_URL = f"{BASE_URL}/sitemap.xml"
# Public JSON:API used by the directory frontend. It requires the directory's
# Origin header (the API rejects other origins), but needs no credentials.
API_URL = "https://api.disclosebot.io/v1/p/directories/adf701/organizations"
API_ORIGIN = BASE_URL
API_PAGE_SIZE = 30
DEFAULT_USER_AGENT = (
    "disclose-bounty-index/1.0 "
    "(polite daily crawler; +https://github.com/OWNER/REPO)"
)
PROGRAM_SUFFIX = " - VDP Programs - disclose.io"

_thread_local = threading.local()
_user_agent = DEFAULT_USER_AGENT
_timeout = 30.0
_pause_lock = threading.Lock()
_pause_until = 0.0


def _respect_global_pause() -> None:
    """Make all workers back off together when the origin is struggling."""
    with _pause_lock:
        wait = _pause_until - time.time()
    if wait > 0:
        time.sleep(wait)


def _trigger_global_pause(seconds: float) -> None:
    global _pause_until
    with _pause_lock:
        _pause_until = max(_pause_until, time.time() + seconds)
    _respect_global_pause()


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------

def _session() -> requests.Session:
    session = getattr(_thread_local, "session", None)
    if session is None:
        session = requests.Session()
        adapter = HTTPAdapter(pool_connections=4, pool_maxsize=32, max_retries=0)
        session.mount("https://", adapter)
        session.headers.update(
            {
                "User-Agent": _user_agent,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9",
            }
        )
        _thread_local.session = session
    return session


class PermanentFetchError(RuntimeError):
    """A 4xx response that should not be retried."""


def fetch_text(
    url: str,
    attempts: int = 4,
    headers: dict[str, str] | None = None,
) -> str:
    """GET a URL with retries, exponential backoff and Retry-After support."""
    delay = 1.0
    last_error: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            _respect_global_pause()
            response = _session().get(
                url,
                timeout=(10, _timeout),
                headers=headers or {},
            )
            if response.status_code == 429:
                retry_after = response.headers.get("Retry-After", "")
                wait = float(retry_after) if retry_after.isdigit() else delay
                print(f"    rate limited (429); sleeping {wait:.1f}s", flush=True)
                _trigger_global_pause(min(wait, 30.0))
                delay *= 2
                continue
            if response.status_code in {502, 503, 504}:
                _trigger_global_pause(min(delay, 10.0))
                raise requests.RequestException(
                    f"upstream returned HTTP {response.status_code}"
                )
            if 400 <= response.status_code < 500:
                raise PermanentFetchError(
                    f"HTTP {response.status_code} for {url}"
                )
            response.raise_for_status()
            text = response.text
            # Cloudflare occasionally returns a 200 with a tiny error body.
            if len(text) < 200 and "Service temporarily unavailable" in text:
                _trigger_global_pause(min(delay, 10.0))
                raise requests.RequestException("upstream returned an error page")
            return text
        except PermanentFetchError:
            raise
        except requests.RequestException as exc:
            last_error = exc
            if attempt == attempts:
                break
            time.sleep(delay + random.uniform(0, 0.5))
            delay *= 2
    raise RuntimeError(f"failed to fetch {url}: {last_error}")


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------

@dataclass
class Program:
    name: str
    slug: str
    url: str
    evidence: str  # "inferred", "met", or "api"
    state: str     # raw machine state, e.g. "guessed"
    stale: bool = False
    maturity_level: int | None = None
    maturity_score: float | None = None
    claimed: bool | None = None

    def to_dict(self) -> dict:
        data = asdict(self)
        if not data["stale"]:
            del data["stale"]
        return {key: value for key, value in data.items() if value is not None}


def clean_text(value: str) -> str:
    value = re.sub(r"<[^>]+>", " ", value)
    value = html_lib.unescape(value)
    return re.sub(r"\s+", " ", value).strip()


def extract_name(page: str, slug: str) -> str:
    match = re.search(
        r'<div class="org-header-name">\s*<h2[^>]*>(.*?)</h2>',
        page,
        re.DOTALL,
    )
    if not match:
        match = re.search(
            r'<meta property="og:title" content="([^"]*)"',
            page,
        )
    if not match:
        match = re.search(r"<title>(.*?)</title>", page, re.DOTALL)
    if match:
        name = clean_text(match.group(1))
        if name.endswith(PROGRAM_SUFFIX):
            name = name[: -len(PROGRAM_SUFFIX)].strip()
        if name and name.lower() not in {"vdp programs", "page not found"}:
            return name
    return slug.rsplit("-", 1)[0].replace("-", " ").strip() or slug


def extract_canonical(page: str, slug: str) -> str:
    match = re.search(r'<link rel="canonical" href="([^"]+)"', page)
    if match:
        url = html_lib.unescape(match.group(1))
        if url.startswith(("https://", "http://")):
            return url
    return f"{BASE_URL}/o/{slug}"


def detect_bounty(page: str) -> tuple[bool, str, str]:
    """Return (offers_bounty, evidence, raw_state).

    Supports both maturity widget renderings used by the directory. A page
    can contain both, so evaluate every signal and prefer a positive one.
    """
    negative_state = ""
    chip_evidence = ""
    chip_state = ""
    met_evidence = ""
    met_state = ""

    # --- Variant 1: mas-chip signal -------------------------------------
    for tag in re.finditer(
        r"<span\b[^>]*\bdata-maturity-attr=\"offers_bounty\"[^>]*>",
        page,
        re.DOTALL,
    ):
        raw_tag = tag.group(0)
        if "mas-chip" not in raw_tag:
            continue
        state_match = re.search(r'data-maturity-state="([^"]*)"', raw_tag)
        title_match = re.search(r'title="([^"]*)"', raw_tag)
        state = html_lib.unescape(state_match.group(1)) if state_match else ""
        title = html_lib.unescape(title_match.group(1)) if title_match else ""
        normalised = (title or state).strip().lower()
        if normalised in {"not set", "not_set", "unmet", "no", "false", ""}:
            negative_state = state
            continue
        # "inferred" is the documented signal. Any other positive state
        # (e.g. declared/verified) is also a bounty.
        chip_evidence = "inferred" if normalised == "inferred" else normalised
        chip_state = state
        break

    # --- Variant 2: mat-item checklist ----------------------------------
    for tag in re.finditer(
        r"<div\b[^>]*\bdata-maturity-attr=\"offers_bounty\"[^>]*>",
        page,
        re.DOTALL,
    ):
        raw_tag = tag.group(0)
        if "mat-item" not in raw_tag:
            continue
        end = page.find("</div>", tag.end())
        block = page[tag.end() : end if end != -1 else tag.end() + 2000]
        met = re.search(r'<span class="(met|unmet)"', block)
        if not met:
            continue
        if met.group(1) == "met":
            met_evidence = "met"
            met_state = "met"
            break
        negative_state = negative_state or met.group(1)

    if chip_evidence:
        return True, chip_evidence, chip_state
    if met_evidence:
        return True, met_evidence, met_state
    return False, "", negative_state


def scrape_program(url: str) -> Program | None:
    slug = url.rstrip("/").rsplit("/", 1)[-1]
    page = fetch_text(url)
    offers_bounty, evidence, state = detect_bounty(page)
    if not offers_bounty:
        return None
    return Program(
        name=extract_name(page, slug),
        slug=slug,
        url=extract_canonical(page, slug),
        evidence=evidence,
        state=state,
    )


def program_urls() -> list[str]:
    xml = fetch_text(SITEMAP_URL)
    locations = re.findall(r"<loc>\s*(.*?)\s*</loc>", xml, re.DOTALL)
    urls: list[str] = []
    seen: set[str] = set()
    for location in locations:
        location = html_lib.unescape(location.strip())
        path = urlparse(location).path.strip("/")
        # Program pages are exactly one path segment: /some-company-abc123
        if not path or "/" in path:
            continue
        if path in {"pagefind", "uploads", "css", "js", "tags", "categories"}:
            continue
        url = f"{BASE_URL}/o/{path}"
        if url not in seen:
            seen.add(url)
            urls.append(url)
    return urls


# ---------------------------------------------------------------------------
# Fast path: the directory's public JSON:API
# ---------------------------------------------------------------------------

def api_page(page: int) -> dict:
    url = (
        f"{API_URL}?page[number]={page}"
        f"&page[size]={API_PAGE_SIZE}&sort=name"
    )
    text = fetch_text(
        url,
        headers={
            "Accept": "application/vnd.api+json",
            # The API allowlists the directory's browser origin.
            "Origin": API_ORIGIN,
        },
    )
    payload = json.loads(text)
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
        raise TypeError(f"unexpected API payload for page {page}")
    return payload


def _program_from_api(org: dict) -> Program | None:
    if not isinstance(org, dict):
        return None
    attributes = org.get("attributes") or {}
    slug = attributes.get("slug")
    if not slug or attributes.get("offers_bounty") is not True:
        return None
    name = attributes.get("name") or str(slug)
    return Program(
        name=str(name),
        slug=str(slug),
        url=f"{BASE_URL}/o/{slug}",
        evidence="api",
        state="offers_bounty=true",
        maturity_level=attributes.get("maturity_level"),
        maturity_score=attributes.get("maturity_score"),
        claimed=attributes.get("claimed"),
    )


def fetch_api_programs(concurrency: int) -> tuple[list[Program], int, int]:
    """Return (bounty programs, total organizations, API page count)."""
    first = api_page(1)
    pagination = (first.get("meta") or {}).get("pagination") or {}
    last = int(pagination.get("last") or 1)
    records = int(pagination.get("records") or 0)
    print(f"[+] Directory API: {records} organizations across {last} pages")

    programs: list[Program] = []
    seen_slugs: set[str] = set()
    all_slugs: set[str] = set()
    failed_pages: list[int] = []

    def collect(payload: dict) -> None:
        for org in payload.get("data") or []:
            attributes = org.get("attributes") or {}
            slug = attributes.get("slug")
            if slug:
                all_slugs.add(str(slug))
            program = _program_from_api(org)
            if program and program.slug not in seen_slugs:
                seen_slugs.add(program.slug)
                programs.append(program)

    collect(first)
    if last > 1:
        with ThreadPoolExecutor(max_workers=max(1, concurrency)) as pool:
            futures = {
                pool.submit(api_page, page): page for page in range(2, last + 1)
            }
            for index, future in enumerate(as_completed(futures), start=1):
                page = futures[future]
                try:
                    collect(future.result())
                except Exception as exc:  # noqa: BLE001
                    failed_pages.append(page)
                    print(f"    ! API page {page}: {exc}", file=sys.stderr, flush=True)
                if index % 100 == 0 or index == last - 1:
                    print(
                        f"    {index}/{last - 1} API pages "
                        f"({len(programs)} bounty candidates)",
                        flush=True,
                    )

    # Retry any failed page once, serially, before giving up on the API.
    for page in list(failed_pages):
        try:
            collect(api_page(page))
            failed_pages.remove(page)
        except Exception as exc:  # noqa: BLE001
            print(f"    ! API page {page} retry failed: {exc}", file=sys.stderr, flush=True)

    if failed_pages:
        raise RuntimeError(
            f"directory API incomplete: {len(failed_pages)} page(s) failed"
        )
    if records and abs(len(all_slugs) - records) > max(5, records // 100):
        raise RuntimeError(
            f"directory API returned {len(all_slugs)} unique organizations, "
            f"expected {records}"
        )
    return programs, records or len(all_slugs), last


def verify_api_details(
    programs: list[Program],
    concurrency: int,
) -> tuple[list[str], list[str], int]:
    """Check each API bounty candidate against its HTML page.

    Returns (failed urls, conflicting urls, verified count). A conflict means
    the API says bounty but the HTML page does not. The HTML result is used for
    the inferred/met classification; conflicts stay as "api" evidence and are
    included by default so the list remains complete.
    """
    if not programs:
        return [], [], 0
    print(f"[+] Verifying {len(programs)} bounty candidates against HTML pages")
    failures: list[str] = []
    conflicts: list[str] = []
    verified = 0
    started = time.time()

    def check(program: Program) -> tuple[Program, bool, str, str, str]:
        page = fetch_text(program.url, attempts=3)
        offers_bounty, evidence, state = detect_bounty(page)
        name = extract_name(page, program.slug)
        return program, offers_bounty, evidence, state, name

    with ThreadPoolExecutor(max_workers=max(1, min(concurrency, 6))) as pool:
        futures = {pool.submit(check, program): program for program in programs}
        for index, future in enumerate(as_completed(futures), start=1):
            program = futures[future]
            try:
                program, offers_bounty, evidence, state, name = future.result()
            except Exception as exc:  # noqa: BLE001
                failures.append(program.url)
                print(f"    ! {program.url}: {exc}", file=sys.stderr, flush=True)
                continue
            if offers_bounty:
                program.evidence = evidence
                program.state = state
                if name:
                    program.name = name
                verified += 1
            else:
                # API says bounty, page does not. Keep the API verdict and
                # label it "api" so the strict inferred/met filter can drop it.
                program.evidence = "api"
                program.state = "api_only"
                conflicts.append(program.url)
            if index % 100 == 0 or index == len(programs):
                print(
                    f"    {index}/{len(programs)} checked "
                    f"({verified} confirmed, {len(conflicts)} conflicts, "
                    f"{len(failures)} failures, "
                    f"~{(time.time() - started):.0f}s)",
                    flush=True,
                )
    return failures, conflicts, verified


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------

def load_json(path: Path, default):
    try:
        with path.open("r", encoding="utf-8") as handle:
            return json.load(handle)
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def write_json(path: Path, payload) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2, ensure_ascii=False)
        handle.write("\n")


def write_csv(path: Path, programs: Iterable[Program]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(
            ["name", "url", "evidence", "state", "maturity_level", "maturity_score"]
        )
        for program in programs:
            writer.writerow(
                [
                    program.name,
                    program.url,
                    program.evidence,
                    program.state,
                    program.maturity_level if program.maturity_level is not None else "",
                    program.maturity_score if program.maturity_score is not None else "",
                ]
            )


def previous_programs(out_dir: Path) -> list[Program]:
    payload = load_json(out_dir / "data" / "bounties.json", {})
    programs = payload.get("programs", []) if isinstance(payload, dict) else []
    result = []
    for item in programs:
        try:
            result.append(
                Program(
                    name=item["name"],
                    slug=item.get("slug") or item["url"].rstrip("/").rsplit("/", 1)[-1],
                    url=item["url"],
                    evidence=item.get("evidence", ""),
                    state=item.get("state", ""),
                )
            )
        except (KeyError, TypeError):
            continue
    return result


def update_history(path: Path, entry: dict) -> dict:
    history = load_json(path, {"runs": []})
    if not isinstance(history, dict) or not isinstance(history.get("runs"), list):
        history = {"runs": []}
    runs = [run for run in history["runs"] if run.get("date") != entry["date"]]
    runs.append(entry)
    runs = sorted(runs, key=lambda run: run.get("date", ""))[-365:]
    history = {"runs": runs}
    write_json(path, history)
    return history


def render_dashboard(template_path: Path, out_path: Path, payload: dict) -> None:
    template = template_path.read_text(encoding="utf-8")
    data_json = json.dumps(payload, ensure_ascii=False).replace("</", "<\\/")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(template.replace("__DATA_JSON__", data_json), encoding="utf-8")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", default="docs", help="output directory (default: docs)")
    parser.add_argument(
        "--source",
        choices=("auto", "api", "html"),
        default="auto",
        help=(
            "data source: auto tries the public JSON:API then falls back to "
            "the HTML sitemap; html performs the full 28k-page crawl "
            "(default: auto)"
        ),
    )
    parser.add_argument(
        "--concurrency",
        type=int,
        default=8,
        help="parallel API/sitemap requests (default: 8; keep this polite)",
    )
    parser.add_argument(
        "--detail-concurrency",
        type=int,
        default=4,
        help="parallel HTML detail requests (default: 4; keep this polite)",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=0,
        help=(
            "only process the first N pages/candidates (0 = all); "
            "useful for testing"
        ),
    )
    parser.add_argument(
        "--verify-details",
        action=argparse.BooleanOptionalAction,
        default=True,
        help=(
            "when using the API, fetch each bounty candidate's HTML page to "
            "classify it as inferred/met (default: true)"
        ),
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=30.0,
        help="per-request read timeout in seconds (default: 30)",
    )
    parser.add_argument(
        "--evidence",
        default="inferred,met,api",
        help=(
            "comma-separated evidence types to include; drop 'api' for the "
            "strict inferred/met-only set (default: inferred,met,api)"
        ),
    )
    parser.add_argument(
        "--user-agent",
        default=os.environ.get("SCRAPER_USER_AGENT", DEFAULT_USER_AGENT),
        help="HTTP User-Agent (set your repo URL in it)",
    )
    parser.add_argument(
        "--template",
        default=str(Path(__file__).with_name("templates") / "index.html"),
        help="dashboard template path",
    )
    args = parser.parse_args()

    global _user_agent, _timeout
    _user_agent = args.user_agent
    _timeout = args.timeout

    allowed_evidence = {
        item.strip().lower() for item in args.evidence.split(",") if item.strip()
    }
    if not allowed_evidence:
        parser.error("--evidence must contain at least one value")

    out_dir = Path(args.out).resolve()
    started = datetime.now(timezone.utc)
    previous = previous_programs(out_dir)

    programs: list[Program] = []
    failures: list[str] = []
    urls: list[str] = []
    scanned = 0
    api_records = 0
    verified = 0
    conflicts = 0
    conflict_urls: list[str] = []
    source_mode = "html"
    page_start = time.time()

    if args.source in {"api", "auto"}:
        try:
            print("[+] Trying the directory JSON:API fast path...")
            programs, scanned, _ = fetch_api_programs(args.concurrency)
            api_records = scanned
            source_mode = "api"
            if args.limit:
                programs = programs[: args.limit]
            if args.verify_details:
                failures, conflict_urls, verified = verify_api_details(
                    programs,
                    args.detail_concurrency,
                )
                conflicts = len(conflict_urls)
            elif "api" not in allowed_evidence:
                print(
                    "[!] --no-verify-details cannot produce inferred/met "
                    "evidence; add --evidence api or enable verification",
                    file=sys.stderr,
                )
                return 1

            programs = [
                program
                for program in programs
                if program.evidence in allowed_evidence
            ]

            # If a detail page failed to load, keep yesterday's confirmed
            # entry instead of dropping a known bounty.
            if failures:
                failed_slugs = {
                    url.rstrip("/").rsplit("/", 1)[-1] for url in failures
                }
                known = {program.slug for program in programs}
                retained = 0
                for program in previous:
                    if (
                        program.slug in failed_slugs
                        and program.slug not in known
                        and program.evidence in allowed_evidence
                    ):
                        program.stale = True
                        programs.append(program)
                        known.add(program.slug)
                        retained += 1
                if retained:
                    print(
                        f"[+] retained {retained} previous entries for "
                        "failed detail pages"
                    )

            print(
                f"[+] API path: {len(programs)} bounty programs "
                f"({verified} HTML-confirmed, {conflicts} conflicts, "
                f"{len(failures)} detail failures)"
            )
        except Exception as exc:  # noqa: BLE001
            if args.source == "api":
                print(f"[!] Directory API failed: {exc}", file=sys.stderr)
                return 1
            print(
                f"[!] Directory API unavailable ({exc}); "
                "falling back to the HTML sitemap crawl",
                file=sys.stderr,
            )
            programs = []
            failures = []
            scanned = 0
            verified = 0
            conflicts = 0
            source_mode = "html"

    if source_mode == "html":
        print(f"[+] Source: {SITEMAP_URL}")
        urls = program_urls()
        if args.limit:
            urls = urls[: args.limit]
        print(f"[+] {len(urls)} program pages to scan")

        with ThreadPoolExecutor(max_workers=max(1, args.concurrency)) as pool:
            futures = {pool.submit(scrape_program, url): url for url in urls}
            for index, future in enumerate(as_completed(futures), start=1):
                url = futures[future]
                scanned += 1
                try:
                    program = future.result()
                    if program and program.evidence in allowed_evidence:
                        programs.append(program)
                except Exception as exc:  # noqa: BLE001 - keep the run going
                    failures.append(url)
                    print(f"    ! {url}: {exc}", file=sys.stderr, flush=True)

                if index % 500 == 0 or index == len(urls):
                    elapsed = time.time() - page_start
                    rate = index / elapsed if elapsed else 0
                    remaining = (len(urls) - index) / rate if rate else 0
                    print(
                        f"    {index}/{len(urls)} pages "
                        f"({len(programs)} bounties, {len(failures)} failures, "
                        f"~{remaining:.0f}s left)",
                        flush=True,
                    )

        # Keep yesterday's entry for a page that failed today, rather than
        # silently dropping a known bounty program.
        if failures:
            failed_slugs = {url.rstrip("/").rsplit("/", 1)[-1] for url in failures}
            known = {program.slug for program in programs}
            retained = 0
            for program in previous:
                if (
                    program.slug in failed_slugs
                    and program.slug not in known
                    and program.evidence in allowed_evidence
                ):
                    program.stale = True
                    programs.append(program)
                    retained += 1
            if retained:
                print(f"[+] retained {retained} previous entries for failed pages")

    programs.sort(key=lambda program: (program.name.casefold(), program.url))
    generated_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    today = started.date().isoformat()

    current_urls = {program.url for program in programs}
    previous_urls = {program.url for program in previous}
    added = [
        {"name": program.name, "url": program.url}
        for program in programs
        if program.url not in previous_urls
    ]
    removed = [
        {"name": program.name, "url": program.url}
        for program in previous
        if program.url not in current_urls
    ]

    evidence_counts: dict[str, int] = {}
    for program in programs:
        evidence_counts[program.evidence] = evidence_counts.get(program.evidence, 0) + 1

    source_url = API_URL if source_mode == "api" else SITEMAP_URL
    meta = {
        "generated_at": generated_at,
        "source": source_url,
        "source_mode": source_mode,
        "scanned": scanned,
        "api_records": api_records or scanned,
        "failed": len(failures),
        "failed_urls": failures[:100],
        "bounty_count": len(programs),
        "evidence_counts": evidence_counts,
        "stale_count": sum(1 for program in programs if program.stale),
        "verified_details": verified,
        "conflicts": conflicts,
        "conflict_urls": conflict_urls[:100],
        "evidence_filter": sorted(allowed_evidence),
    }

    write_json(
        out_dir / "data" / "bounties.json",
        {
            "generated_at": generated_at,
            "source": source_url,
            "source_mode": source_mode,
            "count": len(programs),
            "programs": [program.to_dict() for program in programs],
        },
    )
    write_csv(out_dir / "data" / "bounties.csv", programs)
    write_json(out_dir / "data" / "meta.json", meta)
    update_history(
        out_dir / "data" / "history.json",
        {
            "date": today,
            "generated_at": generated_at,
            "source_mode": source_mode,
            "count": len(programs),
            "scanned": scanned,
            "failed": len(failures),
            "added": added,
            "removed": removed,
        },
    )

    if (out_dir / ".nojekyll").exists() is False:
        (out_dir / ".nojekyll").write_text("", encoding="utf-8")

    render_dashboard(
        Path(args.template),
        out_dir / "index.html",
        {
            "generated_at": generated_at,
            "count": len(programs),
            "scanned": scanned,
            "failed": len(failures),
            "source_mode": source_mode,
            "verified_details": verified,
            "conflicts": conflicts,
            "evidence_counts": evidence_counts,
            "added": added,
            "removed": removed,
            "programs": [program.to_dict() for program in programs],
        },
    )

    elapsed = time.time() - page_start
    print(
        f"[+] Done in {elapsed:.0f}s: {len(programs)} bounty programs "
        f"({evidence_counts}), {len(failures)} failures"
    )
    print(f"[+] Dashboard: {out_dir / 'index.html'}")

    # A high failure rate means today's HTML result is not trustworthy. Keep
    # the generated files for inspection but fail the job so it is visible.
    if (
        source_mode == "html"
        and urls
        and len(failures) > max(25, int(len(urls) * 0.02))
    ):
        print(
            f"[!] Failure rate too high ({len(failures)}/{len(urls)}); "
            "marking run as failed",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
