# general-purpose-yc-scraper

A single-file Python CLI that scrapes Y Combinator: pull companies for any batch from the official YC API, then scrape each company's YC page for founder names + LinkedIn URLs + open job postings, and optionally pull a plain-English product summary from each company's own website.

No headless browser, no paid API, no vendor lock-in — just `requests` + BeautifulSoup.

## What it does

1. **Pulls companies** from the YC API (`api.ycombinator.com/v0.1/companies`) for whichever batches you specify, with an optional team-size cap.
2. **Scrapes each company's YC page** (e.g. `ycombinator.com/companies/openai`) for:
   - Founder names, titles, and LinkedIn URLs (left blank if YC doesn't list one — this script does not guess or search for missing LinkedIn URLs)
   - Open job listings with direct links to each posting
3. **Optionally enriches** each company by scraping its own website for a one-line product description (meta description → og:description → first long paragraph, in that order).
4. **Optionally matches** open roles against a keyword list (e.g. `sales,growth,engineer`) and flags each founder's row with whether their company is hiring for something matching.
5. **Writes one CSV** — `yc_scrape_results.csv` — one row per founder, with everything attached.

## Install

```bash
git clone https://github.com/<your-username>/general-purpose-yc-scraper.git
cd general-purpose-yc-scraper
pip install -r requirements.txt
```

Requires Python 3.10+ (uses modern type hints like `list[dict]`).

## Usage

```bash
python3 yc_scraper.py --batches W25,S25,W26
```

That's the minimum: one or more YC batch codes, comma-separated. Everything else is optional.

### Finding batch codes

YC encodes batches as `<Season><Year>`, e.g.:

| Code | Means |
|---|---|
| `W25` | Winter 2025 |
| `S25` | Summer 2025 |
| `F25` | Fall 2025 |
| `P26` | Spring 2026 (YC labels this "Spring" on-site, but the API uses `P`) |
| `W26` | Winter 2026 |

If you're not sure of a code, check the batch filter on [ycombinator.com/companies](https://www.ycombinator.com/companies) — whatever shows in the URL when you filter by a batch is the code to use here. An invalid code just returns zero companies; the script will tell you and move on.

### All flags

```
--batches BATCHES         Required. Comma-separated YC batch codes, e.g. W25,S25,W26,P26

--max-team-size N         Skip companies with team size >= N. Default: 0 (no limit).

--job-keywords "a,b,c"    Comma-separated keywords to filter job titles against,
                          e.g. "sales,growth,marketing". Default: empty, meaning
                          every open role counts (is_hiring=Yes for any opening).

--skip-jobs               Don't scrape job listings at all (faster).

--skip-enrich             Don't scrape company websites for product summaries (faster).

--workers N               Concurrent scrape threads. Default: 8.

--output-dir DIR          Where to write the output CSV and cache file. Default: current directory.

--refresh                 Ignore the cached company list and re-fetch from the API.
```

### Examples

Pull two batches, cap team size at 20, and only flag sales/growth job openings:
```bash
python3 yc_scraper.py --batches W26,P26 --max-team-size 20 --job-keywords "sales,growth,marketing"
```

Quick company + founder pull with no job or website scraping (fastest mode):
```bash
python3 yc_scraper.py --batches F25 --skip-jobs --skip-enrich
```

Re-run after YC's site updates, ignoring the local cache:
```bash
python3 yc_scraper.py --batches W26 --refresh
```

## Output

A single file: **`yc_scrape_results.csv`**, one row per founder.

| Column | Description |
|---|---|
| `company_name` | Company name |
| `company_description` | YC's own description of the company |
| `company_website` | Company's website URL |
| `yc_batch` | Batch code (e.g. `W26`) |
| `team_size` | Team size as listed on YC |
| `location` | Company location(s), comma-separated |
| `founder_name` | Founder's full name |
| `founder_title` | Title as listed on the YC page (usually "Founder" or "CEO") |
| `linkedin_url` | Founder's LinkedIn URL — **blank if YC doesn't list one** |
| `product_summary` | One-line product description scraped from the company's own site (blank if unreachable or `--skip-enrich`) |
| `is_hiring` | `Yes` / `No` — whether the company has an open role (matching `--job-keywords` if given) |
| `job_title` | Matching job title(s), `; `-separated if more than one |
| `job_url` | Direct link(s) to the matching job posting(s), `; `-separated |

A company with two founders produces two rows — every other column is duplicated, only `founder_name` / `founder_title` / `linkedin_url` differ.

## Notes and limitations

- **LinkedIn URLs are exactly what YC publishes** — if a founder hasn't added one to their YC profile, the field is left blank. This script does not search the web to fill gaps (you'd want something like Exa or Apollo's People Match API for that, run as a separate pass on the rows where `linkedin_url` is empty).
- **No email enrichment.** This is a scraper, not an enrichment service — pair it with a tool like Apollo if you need emails.
- **Parsing is keyed to YC's current page structure** (specific CSS classes for founder cards). If YC redesigns their site, founder/job extraction may silently return fewer results until the selectors in `_parse_founders` / `_parse_jobs` are updated.
- **Be a reasonable citizen.** The default 8 concurrent workers and small per-request delays are meant to avoid hammering YC's servers. Don't crank `--workers` up arbitrarily.
- **Respect YC's Terms of Service** and LinkedIn's terms when using the data this produces — this tool only collects what's already public on YC's own pages.

## License

MIT — see [LICENSE](LICENSE).
