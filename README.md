# wayparam

[![wayparam on the Snap Store](https://snapcraft.io/wayparam/badge.svg)](https://snapcraft.io/wayparam)
[![PyPI](https://img.shields.io/pypi/v/wayparam?color=A81D33)](https://pypi.org/project/wayparam/)
[![BlackArch](https://img.shields.io/badge/BlackArch-available-1793D1?logo=archlinux&logoColor=white)](https://github.com/BlackArch/blackarch/tree/master/packages/wayparam)

**See which pages and parameters a site has exposed over the years, without sending it a single request.**

wayparam searches public web archives (the Wayback Machine, Common Crawl or both), removes images and other noise, and turns thousands of archived addresses into a short list of endpoints and query parameters. It can also tell when each parameter first and last appeared, and what changed between two periods.

![wayparam in a terminal: a search, then the history of each parameter](https://raw.githubusercontent.com/aleff-github/wayparam/main/docs/assets/demo.gif)

```bash
pipx install wayparam
wayparam -d example.com
```

It is a passive OSINT tool: it only talks to the archives, never to the target.

## Why wayparam

- **It is about parameters, not only URLs.** Values are masked, duplicates merged, and `--params`, `--timeline` and `--changes` show how the surface of a site evolved.
- **It respects the archives.** The Wayback Machine allows about 30 requests per minute and blocks those who insist. wayparam stays below that by default and says in plain language what went wrong when an archive does not answer.
- **It does not lose work.** An interrupted search continues where it stopped, and a failed one never replaces earlier results.
- **It treats archived data as hostile.** Anyone can get an address archived: control characters and forged lines never reach your terminal or your files.
- **It fits in a pipeline.** Clean stdout, TXT or JSONL, and an optional [local web page](#web-interface-optional) for those who prefer clicking.

### Compared with similar tools

From the documentation of each project and, for the sources of waybackurls, its code. December 2026. A dash means that it is not mentioned.

| | wayparam | [ParamSpider](https://github.com/devanshbatham/ParamSpider) | [waybackurls](https://github.com/tomnomnom/waybackurls) | [gau](https://github.com/lc/gau) | [waymore](https://github.com/xnl-h4ck3r/waymore) |
|---|---|---|---|---|---|
| Sources | Wayback, Common Crawl | Wayback | Wayback, Common Crawl (a 2018 index), VirusTotal | Wayback, Common Crawl, OTX, URLScan | the same as gau, plus VirusTotal, GhostArchive, Intelligence X |
| Masks parameter values | yes | yes | – | – | – |
| First and last time a parameter was seen | yes | – | – | – | – |
| Changes between two periods | yes | – | – | – | – |
| Continues an interrupted URL search | yes | – | – | – | – |
| Downloads the archived pages | – | – | – | – | yes |
| Written in | Python | Python | Go | Go | Python |

**Use something else** if you want as many URLs as possible from as many sources as possible ([waymore](https://github.com/xnl-h4ck3r/waymore), [gau](https://github.com/lc/gau)) or the content of the archived pages (waymore). wayparam started as a rewrite of ParamSpider and owes it the idea.

---

## Key features

- **Multi-source archive collection**: Wayback CDX (default), Common Crawl CDXJ, or both
- **Opt-in source provenance**: preserve the same normalized endpoint once per archive source in JSONL
- **Async + concurrency** for speed on multiple domains
- **Rate limiting** (`--rps`) to be polite with Wayback/CDX
- **Retry + backoff** and clearer error messages
- **Interrupted searches continue** where they stopped, and a failed one never overwrites earlier results
- **Lossless CDX pagination** with automatic block-mode fallback
- **Historical intelligence**: first/last seen, capture counts, status/MIME distributions, parameter prevalence
- **Temporal surface intelligence**: year/month timelines of archived endpoint and parameter activity
- **Surface topology intelligence**: host/path grouping with observed parameter-set variants and parameter co-occurrence
- **Versioned evidence reports**: combine historical views in one JSONL bundle from a single archive metadata pass
- Filters “boring” URLs by:
  - extension blacklist/whitelist
  - optional path regex exclusion
- **Canonicalization & normalization**
  - drop fragments
  - normalize host/ports
  - sort parameters
  - mask parameter values (default placeholder: `FUZZ`)
  - optional tracking parameter removal (utm_*, gclid, fbclid, …)
- Output:
  - per-domain files (default)
  - **stdout streaming** for pipelines (`--stdout`)
  - `txt` or `jsonl` output (`--format`)

---

## Installation

### From PyPI (recommended)

```bash
pipx install wayparam     # isolated, keeps the CLI on your PATH
# or
pip install wayparam
```

### BlackArch Linux

wayparam is officially available in the BlackArch Linux repository.

```bash
sudo pacman -S wayparam
```

On an existing Arch Linux installation with the BlackArch repository enabled, the same package can be installed directly with `pacman`.

### Snap (Linux)

```bash
sudo snap install wayparam
```

The snap is strictly confined: it can write only inside your home directory, so
run it from a directory under `$HOME` (or point `-o/--outdir` there). To also
write to mounted media: `sudo snap connect wayparam:removable-media`.

### apt (Debian/Ubuntu/Kali)

A `.deb` is attached to each [GitHub release](https://github.com/aleff-github/wayparam/releases)
and installs the `wayparam(1)` manpage alongside the CLI:

```bash
sudo apt install ./wayparam_<version>_all.deb
```

An apt repository (Launchpad PPA) is not published yet. The Debian packaging
lives in `debian/`; see [Packaging & distribution](docs/packaging-readiness.md)
for how it is built and what it would take to publish one.

### Web interface (optional)

The same searches from a page in your browser, served by your own computer:

![The wayparam web interface listing the archived URLs of a domain](https://raw.githubusercontent.com/aleff-github/wayparam/main/docs/assets/web-ui.png)

The CLI never depends on it. The GitHub releases ship it as a separate `.deb`,
`wayparam-gui`.

```bash
wayparam-gui                       # with pipx or pip; in the snap: wayparam.gui
```

It prints a URL containing a per-run token and opens the page in your browser
(without putting the token in the process list, which other users can read):

```
wayparam UI: http://127.0.0.1:8765/?t=<token>
```

On Linux it also refuses connections from other users of the same machine.
It binds to **loopback only** (127.0.0.1 by default), requires that token on
every request, and rejects unexpected `Host` headers — it performs outbound requests on behalf of
whoever can reach it, so it is deliberately not reachable from the network. To
use it on a remote box, forward the port instead:

```bash
ssh -L 8765:127.0.0.1:8765 user@host   # then run wayparam-gui there
```

Inside the snap, open the printed URL yourself: a confined snap cannot launch
the host browser.

### From source

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate
# macOS/Linux: source .venv/bin/activate
python -m pip install -U pip
pip install -e .
```

### Development install (tests + lint)

```bash
pip install -e ".[dev]"
```

---

## Quick start

### 1) Single domain (writes to `results/`)

```bash
wayparam -d example.com
```

### 2) List of domains

```bash
wayparam -l domains.txt
```

### 3) Stream to stdout (for piping), no files

```bash
wayparam -d example.com --stdout --no-files
```

### 4) JSONL output (great for tooling)

```bash
wayparam -d example.com --stdout --no-files --format jsonl
```

### 5) Include subdomains, at half the default request rate

```bash
wayparam -d example.com --include-subdomains --rps 0.2
```

### 6) Customize filtering (extensions + path regex)

```bash
wayparam -d example.com --ext-blacklist ".png,.jpg,.css,.js" --exclude-path-regex "^/static/"
```

### 7) Query Common Crawl instead of Wayback

```bash
wayparam -d example.com --source commoncrawl
```

### 8) Combine Wayback + Common Crawl

```bash
wayparam -d example.com --source wayback,commoncrawl
```

The source order is the priority order. Results are deduplicated across providers; in JSONL, `source` records the provider that found a normalized URL first.

### 9) Preserve complete source provenance

```bash
wayparam -d example.com --source wayback,commoncrawl --provenance --format jsonl --stdout --no-files
```

By default, the first configured provider wins when the same normalized URL appears in several archives. With `--provenance`, Wayparam keeps one JSONL record per source while still deduplicating repeated variants inside each source. This mode is intentionally JSONL-only because TXT output cannot carry provenance.

### 10) Compare archive coverage

```bash
wayparam -d example.com --source wayback,commoncrawl --source-summary --format jsonl --stdout --no-files
```

`--source-summary` reports the normalized-URL union, per-source counts, source-exclusive counts, URLs shared by at least two sources, and the intersection present in every selected source. It requires at least two archive sources. When `--max-results` is used, the same cap is applied independently to each selected source, preventing an earlier provider from exhausting the whole comparison budget. A capped summary is still marked incomplete and should be treated as a bounded sample, not complete archive coverage.

### 11) Historical endpoint intelligence

```bash
wayparam -d example.com --history --stdout --no-files --format jsonl
```

### 12) Parameter history or a domain summary

```bash
wayparam -d example.com --params
wayparam -d example.com --summary --format jsonl
```

### 13) Temporal surface timeline

```bash
wayparam -d example.com --timeline --timeline-granularity year
wayparam -d example.com --timeline --timeline-granularity month --format jsonl --stdout --no-files
```

Each bucket reports accepted captures, normalized URLs observed in that period, URLs first observed in that period, parameter names observed, and parameter names first observed. The default granularity is `year`.

### 14) Compare two historical periods

```bash
wayparam -d example.com --changes 2020 2024 --format jsonl --stdout --no-files
wayparam -d example.com --changes 202401 202501
```

`--changes` compares two periods at the same granularity and reports a summary plus deterministic URL/parameter records classified as `added`, `removed` or `persisted`. Here, `removed` means “observed in the baseline archive bucket but not in the comparison bucket”; it does **not** prove that the endpoint or parameter disappeared from the live site.

### 15) Inspect archived surface topology

```bash
wayparam -d example.com --topology --format jsonl --stdout --no-files
```

`--topology` groups normalized archive evidence by host and path, then reports observed schemes, capture counts, first/last seen, the union of parameter names and deterministic parameter-set variants. This is structural archive evidence only; it does not claim that a route or parameter combination is currently deployed.

### 16) Inspect parameter co-occurrence

```bash
wayparam -d example.com --cooccurrence --format jsonl --stdout --no-files
```

`--cooccurrence` emits one record for each unordered pair of parameter names observed together on the same normalized endpoint variant, including represented URL count, distinct host/path routes, capture count and first/last seen. It is descriptive archive evidence only and does not assign risk or exploitability.

### 17) Build a versioned evidence report

```bash
wayparam -d example.com --report --format jsonl --stdout --no-files
wayparam -d example.com --report --report-changes 2020 2024 --format jsonl
```

`--report` performs one uncollapsed Wayback metadata pass and emits a
`wayparam-evidence-report/v1` JSONL bundle containing summary, endpoint history,
parameter history, timeline, topology and co-occurrence records. Optional
`--report-changes` adds a two-period comparison to the same bundle. The manifest
records generator version, included sections and completeness/bounded-run context.

Historical modes retrieve capture metadata and automatically disable CDX collapse so that first/last seen, capture counts and temporal activity are meaningful. They can therefore transfer substantially more data than a normal URL run; use `--from`, `--to`, filters or `--max-results` to bound the analysis.

---

## How it works (under the hood)

1. **Input parsing**

   * `-d/--domain` for a single host
   * `-l/--list` for multiple hosts (one per line, supports comments and basic normalization)

2. **Query configured archive providers**

   * Wayback remains the default and keeps its lossless `auto` pagination behavior
   * Common Crawl resolves `latest` from `collinfo.json` or uses explicitly pinned crawl IDs
   * Common Crawl walks CDXJ ZipNum pages and serializes/rate-limits requests by default
   * `matchType=host` is used by default, or `matchType=domain` with `--include-subdomains`
   * When several providers are selected, normalized URLs are deduplicated across them in source order

3. **Filter “boring” URLs**

   * Drops URLs that look like static assets (by extension), with optional whitelist mode
   * Optional regex filters can exclude paths (e.g., `/static/`, `/assets/`, …)

4. **Canonicalize + normalize**

   * Removes fragments (`#...`)
   * Normalizes default ports (`:80`, `:443`)
   * Parses query string and:

     * replaces values with a placeholder (default `FUZZ`)
     * optionally drops tracking parameters
     * sorts parameters for stable output
   * Deduplicates results

5. **Output**

   * By default writes per-domain results into `results/`
   * `--stdout` streams machine-readable output
   * Diagnostics (hints, logs, stats) go to **stderr** (safe for pipelines)

---

## Output behavior (important for pipelines)

* **stdout**: only results (URLs or JSONL) when `--stdout` is enabled
* **stderr**: logs, errors, hints (VPN/proxy), optional stats, and a live
  progress line — the progress line is drawn **only when stderr is a terminal**,
  so redirecting or piping stderr stays clean

This means you can safely do:

```bash
wayparam -d example.com --stdout --no-files | sort -u > urls.txt
```

---

## Common options

### Archive sources

* `--source wayback` (default)
* `--source commoncrawl`
* `--source wayback,commoncrawl` (ordered priority)
* `--provenance --format jsonl` to keep one normalized record per selected archive source
* `--source-summary` to compare union, overlap and source-exclusive normalized URLs
* `--cc-index latest` or a crawl such as `CC-MAIN-2026-39` (repeatable)
* `--cc-page-size 5` (compressed Common Crawl index blocks per page)
* `--cc-rps 1` (Common Crawl request rate; default intentionally conservative)
* `--cc-filter status:200` (repeatable Common Crawl-native CDXJ filter)

See [Archive sources](docs/sources.md) for provider behavior and caveats.

### Wayback/CDX

* `--include-subdomains`
* `--from 2019` / `--to 2021` (or full timestamps like `20190101000000`)
* `--filter statuscode:200` (repeatable)
* `--no-collapse` (more duplicates, more data)
* `--pagination auto|blocks|resume` — how to walk a multi-page result. The
  default `auto` is **lossless**: the CDX `resumeKey` walk drops one URL at each
  page boundary while `collapse` is on, so wayparam probes with one request and
  switches to the block API only when the result actually spans pages.
* `--block-size 9` (CDX index blocks per request in block mode)

### Historical analysis

* `--history` — aggregate first/last seen, capture counts, status codes and MIME types per normalized URL
* `--params` — aggregate endpoint/capture prevalence per query-parameter name
* `--summary` — one historical summary record per domain
* `--timeline` — aggregate archived endpoint/parameter activity into time buckets
* `--timeline-granularity year|month` — choose timeline bucket size (default: year)
* `--changes BASELINE COMPARISON` — compare two YYYY or YYYYMM archive buckets
* `--topology` — group archived normalized URL evidence by host/path and parameter-set variants
* `--cooccurrence` — aggregate unordered parameter pairs observed on the same archived endpoint variants
* `--report --format jsonl` — emit the versioned evidence bundle from one historical pass
* `--report-changes BASELINE COMPARISON` — optionally include temporal change evidence in a report

These views are mutually exclusive. In historical modes, `--max-results` caps accepted capture rows before aggregation.

### Normalization

* `--placeholder X`
* `--keep-values` (not recommended if you share logs)
* `--drop-tracking` / `--no-drop-tracking`
* `--all-urls` (include URLs without query parameters)

### Filtering

* `--ext-blacklist ".png,.jpg,.css,.js"`
* `--ext-whitelist ".php,.asp,.aspx"`
* `--exclude-path-regex "regex"` (repeatable)

### Performance / network

* `--max-results 500` (global cap on emitted URLs; `--limit` / `--page-size` only control the CDX page size)
* `--concurrency 8`
* `--rps 0.4` (requests per second to Wayback; the default stays under its limit of about 30 per minute)
* `--timeout 65`
* `--retries 4`
* `--proxy http://127.0.0.1:8080`

---

## Troubleshooting: when the archive does not answer

wayparam prints a hint with the likely cause and what to do. In short, for Wayback:

| You see | It means | Do |
|---|---|---|
| `status=429` | you, or others behind the same IP/VPN, exceed about 30 requests per minute | wait a few minutes; keep `--rps` at 0.4 or lower |
| `status=503` | the Internet Archive is overloaded or offline: **not** a block | try later, or `--source commoncrawl` |
| `status=504`, `ReadTimeout` | the query is too slow to serve | narrow it with `--from` / `--to` |
| `ConnectTimeout`, `ConnectError` | no connection: network, blocked VPN exit, or a firewall block after ignored 429s (one hour, doubling) | check in a browser; wait before retrying |
| `status=403` | the address is refused, or the site is excluded from the archive | try without VPN/proxy |

wayparam stays under the limit by default. It counts requests per run, not per
machine: use `-l domains.txt` instead of starting it once per domain in a loop.
See [the documentation](docs/troubleshooting.md) for details and sources.

---

## Man page

A manual page is included:

```bash
man ./man/wayparam.1
```

---

## Testing

Install dev dependencies and run:

```bash
pip install -e ".[dev]"
pytest -q
```

The test suite includes **httpx-level integration tests** using `httpx.MockTransport` (no network).

---

## License

wayparam is **free software** released under the **GNU General Public License, version 3 only (`GPL-3.0-only`)**.
See the `LICENSE` file for details.

---

## Acknowledgements

* Inspired by **ParamSpider** (same objective: fetch Wayback URLs, filter noise, focus on parameterized endpoints).
* Thanks to the OSINT / security community for patterns and workflows around URL collection and parameter discovery.

---

## Disclaimer

Use responsibly and lawfully. This tool queries public web archive indexes and does not actively scan targets, but your downstream usage of collected URLs may have legal and ethical implications depending on context.
