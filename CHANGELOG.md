# Changelog

## Unreleased
- A search that fails no longer empties the results of an earlier one. Results are collected in `NAME.partial` and replace the earlier file only when the search succeeds; the same goes for analyses and source summaries
- An interrupted search continues where it stopped when the same command is run again, instead of asking the archive for everything once more. `--restart` starts over
- Web UI: retries and block size can be set, as the advice shown after a failure suggests
- New README with a demonstration, a screenshot of the web UI and a comparison with similar tools

## 1.1.0

Security and reliability release; upgrading is recommended. What may need attention:
- Runs over many domains take longer, because requests to Wayback now stay within its limit. `--rps 0` restores the old behaviour, at the risk of a block
- `sudo wayparam` continues as the calling user, and `sudo -u ACCOUNT wayparam` is refused: see the documentation for the deliberate way to do it
- Existing result files that are symbolic or hard links are no longer overwritten

Security:
- Archived data can no longer inject terminal escape sequences or forge records: control characters, line separators and bidirectional controls are percent-encoded in URLs and TXT fields and `\u`-escaped in JSONL. Index rows are split on LF only
- Requests are restricted to HTTPS `archive.org` and `commoncrawl.org` hosts; redirects or advertised endpoints pointing elsewhere are refused
- `--cooccurrence` and `--report` skip endpoints with more than 100 parameters, with a warning: one crafted 15 KB URL used to need over 1.6 GB. The number of distinct pairs is capped at 500,000 per domain. Index rows are limited to 1 Mi characters
- A `sudo`, `doas` or `pkexec` rule for wayparam no longer lends the target user's file access: started as root, both commands continue as the calling user before reading or writing anything; started as another unprivileged account or with a borrowed group, they refuse. This closes reading root-only files through `--list` and creating or overwriting files through `--outdir`
- Result files are never written through symbolic links, hard links or special files planted in the output directory
- Web UI: on Linux, connections from other local users are refused even with a valid token
- Web UI: the token is no longer visible to other local users in the browser's command line
- Web UI: URLs name the bound address instead of `localhost`, where another user could be listening on `::1`; running as root prints a warning
- Web UI: stricter Content-Security-Policy, `Referrer-Policy: no-referrer`, a timeout for stalled requests, and malformed requests get an error response instead of a traceback
- An invalid `--proxy` is a usage error that never prints the credentials it contains

Archive limits:
- Wayback requests are limited to 24 per minute by default (`--rps 0.4`). The Internet Archive allows about 30 per minute for each IP address and blocks clients that ignore it; wayparam had no limit by default. Runs over many domains take longer as a consequence
- After a 429, all requests pause for as long as the archive asks, or one minute, and there is one further attempt. `Retry-After` used to be cut to 12 seconds
- When a service is offline or asks to stop, the remaining domains are no longer attempted
- Failures are explained in plain language: what happened, why, and what to do, for each cause (rate limit, service offline, query too slow, firewall block, excluded site, DNS, TLS, proxy...), in the web UI too. Every failure used to be blamed on a VPN
- The command line lists the domains whose results are missing or incomplete
- A query that is too slow for one page is read in blocks instead of being repeated
- `--block-size` defaults to 9 instead of 100, and `--timeout` to 65 seconds instead of 30, following how the archive works
- Wayback requests identify themselves as wayparam instead of a random browser

Performance:
- Filtering and canonicalizing URLs takes about half the time, a whole run 35-50% less
- Very long domain lists no longer create one task per domain up front
- Web UI: large result sets are rendered in batches instead of forcing a layout per record

Fixed:
- A URL with an unpaired surrogate no longer aborts a Common Crawl domain
- Permanent HTTP errors such as 400 or 403 are reported at once instead of being retried
- Retries now respect `--rps` and `--cc-rps`
- Pressing Stop or closing the page cancels every web UI run promptly, including analyses, unless result files are still to be written; a closed pipe cancels the remaining domains
- An unwritable output directory is reported without a traceback
- Redirected output is always UTF-8: on Windows, or under another locale, an archived URL with non-ASCII characters used to abort the domain or the program
- A last row that is not an HTTP URL, such as `dns:example.com`, is no longer mistaken for a pagination cursor and lost
- An unusable `--user-agent` is a usage error
- Hosts containing blanks or control characters are rejected; inline comments after a host are accepted
- The web UI no longer performs a reverse DNS lookup at startup

Removed:
- Unused internals: `io.ensure_dir`, `core.client_kwargs` with its support for httpx versions older than the required 0.26, and the stray `targets.txt`

## 1.0.2
- Clarified the license as GNU GPL version 3 only (`GPL-3.0-only`) everywhere it is stated: SPDX headers, package metadata, README, manpage and Debian copyright. Earlier releases mixed the deprecated `GPL-3.0` identifier with an "or any later version" notice; the license text itself is unchanged

## 1.0.1
- Faster historical analysis and output on large runs, with unchanged TXT/JSONL output: multi-domain analyses that are both saved and displayed no longer build their expensive records twice, and completed domains are released before the next is built. In offline benchmarks at one million URLs, timeline analysis and two-domain summary and evidence-report runs took about half the time, and JSONL output about a third less
- Web UI: in the side-by-side layout the results pane and Stop button stay on screen after pressing Start, and the form and results scroll independently
- Web UI: infinite, NaN or overflowing numeric settings now fall back to their defaults

## 1.0.0
- Added JSONL-only `--report` evidence bundles with the versioned `wayparam-evidence-report/v1` schema, combining summary, endpoint history, parameter history, timeline, topology and co-occurrence from one Wayback metadata pass
- Added optional `--report-changes BASELINE COMPARISON` to include temporal change evidence in the same report bundle
- Exposed versioned evidence reports in the local web UI with forced JSONL output and optional period-change evidence

## 0.9.0
- Added `--topology` historical surface topology analysis, grouping archive evidence by host/path with observed schemes, normalized URL variants, parameter unions and deterministic parameter-set variants
- Added `--cooccurrence` to report unordered parameter pairs observed together, with normalized URL, route, capture and first/last-seen evidence
- Exposed surface topology and parameter co-occurrence in the local web UI using the shared historical-analysis core

## 0.8.0
- Added `--timeline` historical analysis with deterministic year/month buckets for accepted captures, observed/new normalized URLs, and observed/new parameter names
- Exposed temporal timeline analysis and year/month granularity in the local web UI
- Added `--changes BASELINE COMPARISON` to compare archived URL shapes and parameter names between two yearly or monthly periods, with added/removed/persisted classifications
- Exposed temporal period comparisons in the local web UI with shared validation and archive-only semantics

## 0.7.0
- Added opt-in multi-source provenance mode with `--provenance`, preserving one normalized JSONL record per archive source while keeping default global deduplication unchanged
- Added `--source-summary` for provider-neutral union, shared, all-source overlap and source-exclusive normalized URL counts; bounded summaries apply `--max-results` independently to each selected provider so later sources are not starved
- Exposed provenance and source-overlap summaries in the local web UI using the same validation and formatting semantics as the CLI

## 0.6.1
- Fixed Historical Intelligence aborting on malformed archived URLs such as invalid bracketed hosts; unusable captures are now skipped instead of failing the whole domain
- Fixed Common Crawl async-generator shutdown errors when a bounded run or consumer stops early by explicitly closing nested streams on Python 3.9+

## 0.6.0
- Added archive provider abstraction with Wayback remaining the default source
- Added Common Crawl CDXJ URL discovery via `--source commoncrawl`
- Added ordered multi-source collection with `--source wayback,commoncrawl` and cross-provider deduplication
- Added dynamic latest-crawl discovery from Common Crawl `collinfo.json` plus explicit/repeatable `--cc-index`
- Added Common Crawl-specific `--cc-page-size`, `--cc-rps` and `--cc-filter` options
- Common Crawl requests are serialized per run and use a descriptive User-Agent by default
- Added Common Crawl source controls to the optional local web UI
- Historical intelligence remains Wayback-only and now rejects ambiguous multi-archive analysis explicitly
- HTTP helpers can treat provider-specific empty statuses such as Common Crawl 404/no-capture as an empty result

## 0.5.0
- Added capture-level historical intelligence with `--history`, `--params` and `--summary`
- Historical modes request CDX timestamp/status/MIME metadata and disable `collapse=urlkey` so first/last seen and capture counts remain meaningful
- Added deterministic TXT/JSONL analysis output with mode-specific per-domain filenames
- Added the same historical views to the optional local web UI
- Added `--page-size` as the documented alias for `--limit`
- Reject invalid negative/zero CLI numeric settings before a run starts
- Unified domain/URL input normalization across `-d`, `-l` and the web UI
- Fixed IPv6 URL canonicalization and bracketed IPv6 handling in the local web UI
- Percent-encode filename-unsafe target characters so hosts with ports work on Windows
- Corrected the pagination warning to identify `auto` as the default mode
- Added Linux/Windows/macOS CI smoke tests on Python 3.13
- Updated checkout/setup-python workflows to their Node 24-based major versions
- CI now cancels stale runs when a newer commit supersedes the same branch
- Release builds now run `twine check` and smoke-test the built wheel before PyPI upload
- Expanded security reporting and contribution guidance

## 0.4.0
- Added an optional local web interface (`wayparam-gui`), shipped as a separate Debian package and as the `wayparam.gui` snap app
- Added `--version` to the CLI
- Refactored: `RunConfig` + `core.run()` decouple the engine from argparse, so any frontend can drive it
- Fixed thundering-herd retries: HTTP backoff now uses full jitter
- Fixed User-Agent rotating between pages of the same pagination sequence
- `--no-files requires --stdout` is now rejected by argparse, before stdin is consumed
- Errors now name the domain that failed
- Halved URL parsing per candidate (single `is_boring` call, single `urlsplit` inside it)
- Fixed `--ext-whitelist` being cancelled out by the default blacklist (`--ext-whitelist ".png"` used to keep nothing)
- Fixed truncated CDX responses (`httpx.RemoteProtocolError`) escaping the retry loop as a permanent failure
- Fixed `?id=1&id=2` normalizing to `?id=FUZZ&id=FUZZ`; identical parameter pairs now collapse
- The web UI now answers malformed requests instead of dropping the connection (non-object JSON body, non-numeric `rps`/`timeout`)
- An invalid `--exclude-path-regex`, an unreadable `-l` file and an empty domain list are now usage errors (exit 2) instead of tracebacks
- **Fixed silent data loss when a result spans several CDX pages.** The `resumeKey` walk drops one row at each page boundary while `collapse` is on (measured on the live API: 15 of 4684 URLs lost over 18 pages). wayparam now defaults to `--pagination auto`, which probes with a single request and switches to the lossless block API (`showNumPages`/`page`) only when the result really spans pages — the same query now returns all 4684. `--pagination resume` restores the old behaviour and warns; `--pagination blocks` forces the exact walk
- Added `--block-size` (CDX index blocks per request in block mode, default 100)
- Cut peak memory on large runs by 73% (measured: 71.1 MB -> 19.3 MB for 250 000 URLs from one 13 MB page). CDX block pages are now streamed line by line instead of buffered, so results also start appearing while a page is still downloading; and the per-domain dedup set keeps 16-byte fingerprints instead of whole URLs
- No longer waits out `Retry-After` on the final attempt, which was a delay before a certain failure
- Added `--max-results`: a global cap on emitted URLs, so a run can be bounded (`--limit` is only the CDX page size, now also spelled `--page-size`)
- Added a live progress line on stderr, drawn only when stderr is a terminal so pipelines stay clean
- A domain that fails partway through now keeps the stats it earned instead of discarding them; `--stats` marks it `(incomplete)`
- Per-domain output files are flushed while a run is in progress, so a kill no longer loses the buffered tail
- Fixed `RateLimiter` being unconstructible outside a running event loop on Python 3.9 (the lock is now created on first use)
- The web UI no longer prints a traceback when a browser disconnects mid-stream; a closed tab is routine traffic
- CI now runs the suite on Python 3.9-3.14, plus `ruff format --check`, `mypy` and a coverage floor

## 0.3.1
- Fixed BrokenPipeError traceback when the consumer closes the pipe (`--stdout | head`); exits 141 instead
- Added snap packaging (strict confinement)
- Added Debian packaging (PPA, standalone .deb, Debian/Kali)
- Added release workflow for PyPI, Snap Store and GitHub Releases

## 0.3.0
- Milestone

## 0.2.3
- Added httpx-level integration tests using MockTransport (no network)

## 0.2.2
- Fixed pyproject.toml table ordering (project.urls) for editable installs

## 0.2.1
- Added man page (man/wayparam.1)

## 0.2.0
- Added output formats (txt/jsonl) and safer diagnostics to stderr
- Added per-domain stats (optional)
- Improved HTTP error messages with status/no-status
- Added basic tests and CI config

## 0.1.0
- Initial release
