#!/usr/bin/env python3
"""
YC Scraper — general-purpose Y Combinator companies/founders/jobs scraper.

Pulls companies from the YC API for whichever batches you specify, scrapes
each company's YC page for founder names + LinkedIn URLs + open job listings,
and (optionally) fetches a plain-English product summary from each company's
own website.

Usage:
    python3 yc_scraper.py --batches W25,S25,W26

    python3 yc_scraper.py --batches W26 --max-team-size 20 \\
        --job-keywords "sales,growth,marketing" --output-dir ./out

    python3 yc_scraper.py --batches F25 --skip-jobs --skip-enrich

Run `python3 yc_scraper.py --help` for the full flag list.
"""

import argparse
import csv
import json
import re
import sys
import time
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests
from bs4 import BeautifulSoup

# ── Constants (not user-tunable — tied to YC's site structure, not policy) ────

YC_API_BASE = "https://api.ycombinator.com/v0.1/companies"
YC_JOBS_URL = "https://www.ycombinator.com/jobs"

SITE_TIMEOUT = 10
API_SLEEP    = 0.15

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}

FIELDNAMES = [
    "company_name", "company_description", "company_website",
    "yc_batch", "team_size", "location",
    "founder_name", "founder_title", "linkedin_url",
    "product_summary",
    "is_hiring", "job_title", "job_url",
]


# ── CLI ───────────────────────────────────────────────────────────────────────

def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="General-purpose YC company/founder/jobs scraper",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument(
        "--batches", required=True,
        help="Comma-separated YC batch codes, e.g. W25,S25,W26,P26 "
             "(P26 = Spring 2026 on the YC site). Use the same codes YC's "
             "own /companies?batch= filter accepts.",
    )
    p.add_argument(
        "--max-team-size", type=int, default=0,
        help="Skip companies with team size >= this value. 0 = no limit.",
    )
    p.add_argument(
        "--job-keywords", default="",
        help="Comma-separated keywords to filter job titles, e.g. "
             "'sales,growth,marketing'. Empty = keep all open roles.",
    )
    p.add_argument("--skip-jobs", action="store_true", help="Don't scrape job listings.")
    p.add_argument("--skip-enrich", action="store_true", help="Don't scrape company websites for product summaries.")
    p.add_argument("--workers", type=int, default=8, help="Concurrent scrape threads.")
    p.add_argument("--output-dir", default=".", help="Directory to write output files into.")
    p.add_argument("--refresh", action="store_true", help="Ignore cached raw company JSON and re-fetch from the API.")
    return p.parse_args()


def build_keyword_regex(keywords_csv: str) -> re.Pattern | None:
    keywords = [re.escape(k.strip()) for k in keywords_csv.split(",") if k.strip()]
    if not keywords:
        return None
    return re.compile(r"\b(" + "|".join(keywords) + r")\b", re.IGNORECASE)


# ── Step 1: Pull companies from YC API ───────────────────────────────────────

def fetch_companies(batches: list[str], max_team_size: int, cache_path: Path, refresh: bool, workers: int) -> list[dict]:
    if cache_path.exists() and not refresh:
        print(f"[1] Loading cached companies from {cache_path}")
        companies = json.loads(cache_path.read_text())
        print(f"    {len(companies)} companies loaded")
        return companies

    print("[1] Fetching companies from YC API …")
    all_companies = []

    for batch_code in batches:
        page = 1
        batch_companies = []
        print(f"  Batch {batch_code}:")

        while True:
            url = f"{YC_API_BASE}?batch={batch_code}&page={page}&per_page=100"
            try:
                resp = requests.get(url, headers=HEADERS, timeout=30)
                resp.raise_for_status()
                data = resp.json()
            except Exception as e:
                print(f"    ERROR on page {page}: {e}")
                break

            companies = data.get("companies", [])
            if not companies:
                if page == 1:
                    print(f"    No companies found for batch '{batch_code}' — check the batch code.")
                break

            if max_team_size > 0:
                filtered = [c for c in companies if _team_size(c) < max_team_size]
            else:
                filtered = companies
            batch_companies.extend(filtered)

            total_pages = data.get("totalPages", 1)
            print(f"    Page {page}/{total_pages}: {len(companies)} companies, {len(filtered)} kept")

            if page >= total_pages:
                break
            page += 1
            time.sleep(API_SLEEP)

        print(f"  -> {len(batch_companies)} companies kept for {batch_code}")
        all_companies.extend(batch_companies)

    # Deduplicate by slug (a company can appear in multiple batch queries if renamed)
    seen = set()
    unique = []
    for c in all_companies:
        key = c.get("slug", "") or c.get("id", "")
        if key and key not in seen:
            seen.add(key)
            unique.append(c)

    print(f"\n  Total unique companies: {len(unique)}")
    cache_path.write_text(json.dumps(unique, indent=2))
    print(f"  Saved to {cache_path}")
    return unique


def _team_size(c: dict) -> int:
    ts = c.get("teamSize") or c.get("team_size") or 0
    if isinstance(ts, str):
        m = re.search(r"\d+", ts)
        return int(m.group()) if m else 0
    return int(ts or 0)


# ── Step 2: Scrape YC company pages for founders (+ collect job listings) ─────

def scrape_companies(companies: list[dict], workers: int, scrape_jobs: bool) -> tuple[list[dict], dict[str, list[tuple[str, str]]]]:
    print(f"\n[2] Scraping {len(companies)} YC company pages for founders" +
          (" + jobs" if scrape_jobs else "") + " …")
    all_rows = []
    company_jobs: dict[str, list[tuple[str, str]]] = {}   # slug -> [(job title, job url), ...]

    def scrape_one(c: dict) -> tuple[list[dict], list[tuple[str, str]]]:
        slug   = c.get("slug", "")
        yc_url = c.get("url", f"https://www.ycombinator.com/companies/{slug}")
        try:
            resp = requests.get(yc_url, headers=HEADERS, timeout=15)
            if resp.status_code != 200:
                return [], []
            soup = BeautifulSoup(resp.text, "html.parser")
        except Exception:
            return [], []

        founders     = _parse_founders(soup)
        job_listings = _parse_jobs(soup) if scrape_jobs else []

        batch    = c.get("batch", "")
        ts       = _team_size(c)
        desc     = c.get("longDescription", "") or c.get("oneLiner", "")
        locations_list = c.get("locations") or []
        location = ", ".join(loc for loc in locations_list if loc)

        rows = []
        for f in founders:
            linkedin = f.get("linkedin", "").strip()
            rows.append({
                "company_name":        c.get("name", ""),
                "company_description": desc,
                "company_website":     c.get("website", ""),
                "yc_batch":            batch,
                "team_size":           ts,
                "location":            location,
                "founder_name":        f.get("name", ""),
                "founder_title":       f.get("title", "Founder"),
                "linkedin_url":        linkedin,
                "product_summary":     "",
                "is_hiring":           "No",
                "job_title":           "",
                "job_url":             "",
            })
        return rows, job_listings

    done = 0
    total = len(companies)

    with ThreadPoolExecutor(max_workers=workers) as ex:
        futures = {ex.submit(scrape_one, c): c for c in companies}
        for fut in as_completed(futures):
            done += 1
            if done % 50 == 0 or done == total:
                print(f"  [{done}/{total}] pages scraped …")
            c = futures[fut]
            try:
                rows, job_listings = fut.result()
                all_rows.extend(rows)
                if job_listings:
                    company_jobs[c.get("slug", "")] = job_listings
            except Exception as e:
                print(f"  ERROR scraping {c.get('name', '?')}: {e}")

    found_li   = sum(1 for r in all_rows if r["linkedin_url"])
    missing_li = sum(1 for r in all_rows if not r["linkedin_url"])
    print(f"  Extracted {len(all_rows)} founders — LinkedIn found: {found_li}, missing: {missing_li}")
    if scrape_jobs:
        print(f"  Companies with job listings: {len(company_jobs)}")
    return all_rows, company_jobs


def _parse_jobs(soup: BeautifulSoup) -> list[tuple[str, str]]:
    """Return list of (job title, full job URL) from a YC company page."""
    jobs = []
    seen = set()
    for a in soup.find_all("a", href=True):
        href = a["href"]
        if "/companies/" in href and "/jobs/" in href:
            title = a.get_text(strip=True)
            if title and title not in seen:
                seen.add(title)
                full_url = href if href.startswith("http") else f"https://www.ycombinator.com{href}"
                jobs.append((title, full_url))
    return jobs


def _parse_founders(soup: BeautifulSoup) -> list[dict]:
    """Parse founder cards from an already-fetched YC company page."""
    founders   = []
    seen_names = set()

    # Primary: find cards anchored by a LinkedIn profile link.
    # Card HTML: <div class="min-w-0 flex-1">
    #              <div class="text-xl font-bold">NAME</div>
    #              <a aria-label="LinkedIn profile" href="…">
    #              <div class="text-gray-600">TITLE</div>
    for a in soup.find_all("a", attrs={"aria-label": "LinkedIn profile"}):
        linkedin = a.get("href", "").strip()
        card = a
        for _ in range(6):
            card = card.parent
            if not card:
                break
            if card.find(class_=re.compile(r"text-xl")):
                break

        if not card:
            continue
        # Skip company LinkedIn pages — founders always have /in/ URLs
        if linkedin and "/company/" in linkedin:
            continue

        name_el  = card.find(class_=re.compile(r"text-xl"))
        title_el = card.find(class_=re.compile(r"text-gray-600"))
        name  = name_el.get_text(strip=True)  if name_el  else ""
        title = title_el.get_text(strip=True) if title_el else "Founder"

        # Skip if name looks like a company handle (single word, no space)
        if not name or name in seen_names:
            continue
        if not re.search(r" ", name):
            continue

        seen_names.add(name)
        founders.append({"name": name, "title": title, "linkedin": linkedin})

    # Fallback: founders with no LinkedIn — scan the "Active Founders" section
    # for any name cards that weren't picked up above.
    for heading in soup.find_all(string=re.compile(r"Active Founders", re.I)):
        section = heading.parent
        for _ in range(5):
            if not section:
                break
            section = section.parent
            name_els = section.find_all(class_=re.compile(r"text-xl"))
            for ne in name_els:
                name = ne.get_text(strip=True)
                if name and name not in seen_names and len(name) > 2:
                    p = ne.parent
                    title_el = p.find(class_=re.compile(r"text-gray-600")) if p else None
                    title = title_el.get_text(strip=True) if title_el else "Founder"
                    seen_names.add(name)
                    founders.append({"name": name, "title": title, "linkedin": ""})
            if founders:
                break

    return founders


# ── Step 3: Enrich company descriptions ──────────────────────────────────────

def enrich_descriptions(rows: list[dict], workers: int) -> list[dict]:
    print(f"\n[3] Enriching product summaries by scraping company websites …")

    unique_sites: dict[str, str] = {}
    for r in rows:
        site = (r.get("company_website") or "").strip()
        if site and site not in unique_sites:
            unique_sites[site] = r["company_name"]

    total = len(unique_sites)
    summaries: dict[str, str] = {}
    done = 0

    def fetch_summary(site: str) -> tuple[str, str]:
        return site, _scrape_summary(site)

    with ThreadPoolExecutor(max_workers=workers) as ex:
        futures = {ex.submit(fetch_summary, site): site for site in unique_sites}
        for fut in as_completed(futures):
            done += 1
            if done % 50 == 0 or done == total:
                print(f"  [{done}/{total}] sites scraped …")
            site, summary = fut.result()
            summaries[site] = summary

    for r in rows:
        site = (r.get("company_website") or "").strip()
        if site in summaries:
            r["product_summary"] = summaries[site]

    scraped = sum(1 for v in summaries.values() if v)
    print(f"  Got summaries for {scraped}/{total} sites")
    return rows


def _scrape_summary(url: str) -> str:
    if not url:
        return ""
    if not url.startswith("http"):
        url = "https://" + url
    try:
        resp = requests.get(url, headers=HEADERS, timeout=SITE_TIMEOUT, allow_redirects=True)
        if resp.status_code != 200:
            return ""
        soup = BeautifulSoup(resp.text, "html.parser")
        for tag in soup(["script", "style", "nav", "footer", "header", "aside"]):
            tag.decompose()
        meta = soup.find("meta", attrs={"name": re.compile(r"^description$", re.I)})
        if meta and meta.get("content", "").strip():
            return meta["content"].strip()[:300]
        og = soup.find("meta", property="og:description")
        if og and og.get("content", "").strip():
            return og["content"].strip()[:300]
        for p in soup.find_all("p"):
            text = p.get_text(" ", strip=True)
            if len(text) > 40:
                return text[:300]
        return ""
    except Exception:
        return ""


# ── Step 4: Match open roles to founders ─────────────────────────────────────

def match_hiring_signal(
    rows: list[dict],
    companies: list[dict],
    company_jobs: dict[str, list[tuple[str, str]]],
    keyword_regex: re.Pattern | None,
) -> list[dict]:
    print(f"\n[4] Matching open roles to founders …")

    slug_to_name = {c.get("slug", ""): c.get("name", "") for c in companies}

    # company_name (normalised) -> list of (title, url), keyword-filtered
    name_jobs: dict[str, list[tuple[str, str]]] = {}
    total_jobs = 0
    for slug, listings in company_jobs.items():
        total_jobs += len(listings)
        if keyword_regex:
            listings = [(t, u) for t, u in listings if keyword_regex.search(t)]
        if listings:
            company_name = slug_to_name.get(slug, slug)
            name_jobs[_norm_name(company_name)] = listings

    matched_jobs = sum(len(v) for v in name_jobs.values())
    if keyword_regex:
        print(f"  Keyword-matched: {matched_jobs} of {total_jobs} job listings")
    else:
        print(f"  {total_jobs} total job listings found (no keyword filter)")

    hits = 0
    for r in rows:
        listings = name_jobs.get(_norm_name(r["company_name"]), [])
        if listings:
            r["is_hiring"] = "Yes"
            r["job_title"] = "; ".join(t for t, _ in listings)
            r["job_url"]   = "; ".join(u for _, u in listings)
            hits += 1

    print(f"  is_hiring = Yes for {hits} founder rows")
    return rows


def _norm_name(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


# ── Output ────────────────────────────────────────────────────────────────────

def write_csv(rows: list[dict], output_dir: Path) -> Path:
    print(f"\n[5] Writing output …")

    path = output_dir / "yc_scrape_results.csv"
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=FIELDNAMES, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)

    missing_li = sum(1 for r in rows if not r["linkedin_url"])
    hiring     = sum(1 for r in rows if r["is_hiring"] == "Yes")
    print(f"  {path}: {len(rows)} rows ({missing_li} missing LinkedIn, {hiring} marked is_hiring=Yes)")
    return path


# ── Main ──────────────────────────────────────────────────────────────────────

def main():
    args = parse_args()
    batches = [b.strip() for b in args.batches.split(",") if b.strip()]
    if not batches:
        print("ERROR: --batches must contain at least one batch code.")
        sys.exit(1)

    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    cache_path = output_dir / f"yc_companies_{'_'.join(sorted(batches))}.json"

    print("=" * 60)
    print("YC SCRAPER")
    print(f"Batches: {', '.join(batches)} | Max team size: {args.max_team_size or 'no limit'}")
    print("=" * 60)

    companies = fetch_companies(batches, args.max_team_size, cache_path, args.refresh, args.workers)
    if not companies:
        print("ERROR: No companies fetched. Check your --batches codes.")
        sys.exit(1)

    rows, company_jobs = scrape_companies(companies, args.workers, scrape_jobs=not args.skip_jobs)
    if not rows:
        print("WARNING: No founders extracted — YC may have changed its page structure.")

    if not args.skip_enrich:
        rows = enrich_descriptions(rows, args.workers)

    if not args.skip_jobs:
        keyword_regex = build_keyword_regex(args.job_keywords)
        rows = match_hiring_signal(rows, companies, company_jobs, keyword_regex)

    write_csv(rows, output_dir)

    print("\n" + "=" * 60)
    print("DONE")
    print(f"  Output directory: {output_dir}")
    print("=" * 60)


if __name__ == "__main__":
    main()
