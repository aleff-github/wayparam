# Internals (deep dive)

This page explains how each module works and how they interact.

---

## `wayparam.cli`

Responsibilities:
- define the public CLI contract (argparse)
- validate CLI option interactions and numeric bounds
- normalize CLI inputs and build a frontend-independent `RunConfig`

The optional web UI builds the same `RunConfig`; neither frontend owns the
engine.

---

## `wayparam.core`

`core.run()` owns concurrency and per-domain orchestration. For each raw URL
returned by CDX it:
1) filters boring URLs (`filters.is_boring`)
2) canonicalizes (`normalize.canonicalize_url`)
3) deduplicates the normalized result
4) emits output and progress callbacks

---

## `wayparam.analysis`

Historical modes use a separate runner so the normal URL pipeline keeps its streaming and low-memory behavior unchanged.

The analysis runner requests capture metadata and forces `collapse=None`. Each accepted capture is filtered and normalized with the same code as a normal run, then grouped by the normalized URL. From that aggregate wayparam derives:

- endpoint history: first/last seen, capture count, status/MIME distributions
- parameter history: number of normalized endpoints, represented captures, first/last seen
- domain summary: fetched/accepted captures, unique URLs/parameters and aggregate distributions

`--max-results` is still a global budget, but in analysis mode it counts accepted capture rows before aggregation.

---

## `wayparam.wayback`

### Endpoint
The CDX endpoint used is:

- `https://web.archive.org/cdx/search/cdx`

### Paging / resumeKey
CDX may return a resume key at the end of the response. wayparam:
- reads the last line
- detects `resumeKey:` forms and heuristic forms
- parses capture rows requested as `timestamp,statuscode,mimetype,original` when metadata mode is enabled
- loops until no resumeKey (or repeat key safety break)

The resumeKey walk itself is faithful, but the server-side `collapse` is not:
while collapsing, the API drops one row at every page boundary. Measured on the
live API, paging one query 18 ways lost 15 of 4684 URLs.

### Block paging (used by `auto` for multi-page results)
`showNumPages` + `page`/`pageSize` walks the *index* in fixed blocks instead,
and is lossless with `collapse`. Three things about it are easy to get wrong:

- a page is a number of index blocks (about 6000 captures each), not of results;
  Internet Archive recommends at most 9 per request
- the page count must be requested **without** `output`/`fl`; with them the
  endpoint answers `-`, which reads as "pagination unavailable" and silently
  sends the run down the lossy path
- the block count follows the size of the domain's index, not the size of the
  filtered result, so a narrow `--from`/`--to` window does not make it cheaper

The last point is why the default is `auto` rather than `blocks`: one
resumeKey-shaped probe settles whether the result even spans pages. If it does
not — the common case — there is no boundary, nothing can be lost, and the run
is done in a single request.

### Continuing an interrupted walk
Providers receive a `Walk`: where to start, and a callback for every completed
page. `core` flushes the partial file before the position is saved, so a position
never skips rows that did not reach the disk. The failed page is read again in
full and rows already collected are dropped by the usual deduplication, which is
also what makes a changed index harmless.

Positions are index blocks rather than page numbers, because the advice for slow
queries is to lower `--block-size`.

### Memory on a large run
Two things bound a long run, and they were measured rather than guessed
(250 000 unique URLs from one 13 MB block page):

| | peak |
|---|---|
| buffered page + URL strings in the dedup set | 71.1 MB |
| streamed page + URL strings | 30.1 MB |
| streamed page + 16-byte fingerprints | **19.3 MB** |

- **The response body.** Buffering a page costs twice its size — the raw bytes
  and the decoded text — before a single URL reaches the caller. Block pages
  are streamed line by line (`http.iter_lines`), which also means results
  appear while the page is still downloading. The resumeKey walk still buffers:
  finding the cursor means looking at the *last* line, and its pages are capped
  at `--limit` rows anyway.
- **The dedup set.** It holds one entry per emitted URL for the whole domain.
  `core.fingerprint` stores a 16-byte blake2b digest instead of the URL, which
  measured at ~72 bytes per entry against ~148 for the string.

Note the set holds *kept* URLs, not *fetched* rows, and canonicalization
collapses hard — masking values turns thousands of `?id=…` variants into one
entry. Reaching a million entries takes an enormous domain, or `--all-urls`.

---

## `wayparam.http`

### Resilience
`get_text()` performs:
- retries on transport errors, 408, 425, 429 and 5xx; other statuses fail at once
- exponential backoff, half of it random, or the server's `Retry-After` up to a cap
- a rate-limiter slot for every attempt, not only the first
- after a 429, a pause for *every* request to that service, and one more attempt
- once a service has clearly failed, no attempts for the remaining domains
- the final status, or the kind of connection failure, in the raised error

`wayparam.diagnostics` classifies each failure and holds both the explanations
shown to users and the sources for the limits they mention.

---

## `wayparam.normalize`

Canonicalization steps:
- require absolute URLs with scheme + netloc
- drop fragments
- normalize host casing and default ports
- parse query string, optionally drop tracking params
- optionally replace values with placeholder
- sort params for stable output
- optionally drop URLs with no query params (default behavior)

---

## `wayparam.filters`

Filtering is based primarily on path extension (e.g., `.png`, `.css`, `.js`) and optional regex rules.

Modes:
- blacklist only (default)
- whitelist mode (if `--ext-whitelist` is set) — the whitelist replaces the
  blacklist instead of being narrowed by it, so a whitelisted extension is kept
  even when it appears on the default blacklist

Path regex exclusions apply in both modes. A path with no extension is never
judged by extension.

---

## `wayparam.output`

Key rule:
- keep stdout strictly machine-readable
- send diagnostics to stderr

Formats:
- `txt`: URL per line
- `jsonl`: JSON object per line (record)

---

## `wayparam.ratelimit`

A small async rate limiter. Archives count requests per IP address, so limiters
for the same service share one schedule within the process, across concurrent
domains and across simultaneous runs of the web UI.
