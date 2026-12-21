# PR #34 offline validation

This directory contains development-only scripts; it adds no runtime dependencies.

## Checks

Use an environment with the project's `.[dev]` dependencies. `checks.py` records every exit
code and full log without hiding later checks when an earlier command fails. Use separate
output directories for each branch and interpreter. Set `PYTHONPATH` to the checkout being
examined, rather than relying on an editable installation of a different branch.

```sh
python benchmarks/pr34/checks.py --repo /path/to/checkout --python /path/to/venv/bin/python --out /path/to/check-results
PYTHONPATH=/path/to/checkout/src python benchmarks/pr34/equivalence.py > snapshot.json
```

Compare snapshots as parsed JSON objects. The snapshot fixes acquisition time to
`2020-01-01T00:00:00+00:00` and normalizes only the randomly allocated output-directory path
in stderr. No URL, record, metadata field, count, event ordering, output filename, or
pagination query is removed. It exercises 2,016 normalization/filter option combinations,
102 CLI combinations and 34 GUI handler combinations; the GUI uses the real chunked event
writer with an in-memory socket sink, not a browser renderer (see *Browser GUI
check* below for that). All archive responses are
provided by `httpx.MockTransport`. The repository tests additionally exercise loopback HTTP,
errors, retries, bounded runs, provenance and source summaries.

## Benchmarks

Linux is required for `/proc/self/io` and `resource.ru_maxrss`. Use the same interpreter and
installed dependencies for every checkout. Run one controller at a time, with no concurrent
checks or other benchmark processes. Three fresh worker processes per case/size/checkout;
checkout order rotates across repetitions. No live archive service is contacted.

```sh
python benchmarks/pr34/benchmark.py \
  --repo main=/path/to/main \
  --repo original=/path/to/original-pr \
  --repo final=/path/to/corrected-pr \
  --sizes 1000,10000,100000,1000000 \
  --repeats 3 --out benchmark.jsonl
```

The controller appends results; use a new output file for an independent campaign.
Each fixture contains N distinct URLs across 128 routes, five years/twelve months, repeated
query keys, Unicode escapes and tracking keys. The parse case filters 20% static assets and
repeats some inputs. The normalization case retains values to preserve N unique endpoints.
Source summaries use two sources with deterministic overlap. The HTTP case simulates block
pages of 10,000 rows. `dual-*` cases split N endpoints across two domains and produce both
files and display output; `solo-*` uses one domain. Display is a buffered file, so these
measure computation and serialization, not terminal/browser drawing or per-line flush latency.

Fixture generation, imports, result hashing and output cleanup are outside wall/CPU timing.
`rss_kib` is the worker's lifetime high-water RSS measured immediately after the timed
operation: it includes the input fixture and aggregation setup, rather than claiming to be
incremental algorithm memory. Wall time uses `perf_counter`, CPU time uses `process_time`.
Throughput is input N / wall time (not emitted record count). SHA-256 covers generated
outputs; compare hashes by case and N before interpreting speed.

I/O records `/proc/self/io` deltas (`syscr/syscw`, `rchar/wchar`, physical `read_bytes` and
`write_bytes`, cancelled writes). Counters include the small constant overhead of reading the
counter file. No fsync or cache eviction is performed: zero physical reads can mean page
cache hits. `temp_bytes` is the logical peak size of the analysis spool (one at a time), not
all OS temporary files. `output_bytes` includes both the final files and simulated display.
The enclosing temporary directory is deleted after validation. These are synthetic,
cache-warm filesystem conditions, not predictions of remote-server or slow-disk performance.

Report medians plus min/max or IQR across all three samples; raw data retains every sample.
Short sub-millisecond cases and small percentage differences are noise-sensitive. The
separate exploratory spool probe used one domain for its `dual-*` names before the final
harness was expanded to two domains; it must not be pooled with the final campaign.

## Browser GUI check

`gui/` drives the real web UI in a headless Chromium-family browser through Playwright. It
is a development tool only: install `playwright` in a separate environment next to the
checkout (`pip install -e /path/to/checkout playwright`); it is not a project dependency.
Set `CHROME` to a local Chrome/Chromium executable, or run `playwright install chromium`.

`serve_offline.py RUN_DIR` starts the unmodified GUI server on 127.0.0.1 with a fresh random
token and its usual `Host` checks, and replaces only the archive transport with
`httpx.MockTransport`: no request can reach Wayback or Common Crawl. It writes the
authenticated URL to `RUN_DIR/url.txt` (mode 0600), the server log and every simulated
archive request. Synthetic targets: `example.com` and `example.org` (small distinct capture
sets), `slow.example.test` (block pages streamed over about 48 s, for Stop and tab-close
checks), `error.example.test` (connection failure) and `many.example.test` (500 URLs).

```sh
python benchmarks/pr34/gui/serve_offline.py /path/to/run &   # stop with SIGINT/SIGTERM
CHROME=/usr/bin/google-chrome python benchmarks/pr34/gui/gui_check.py /path/to/run
CHROME=/usr/bin/google-chrome python benchmarks/pr34/gui/layout_check.py /path/to/run final
```

`gui_check.py` fills the form and checks TXT/JSONL searches, history and evidence-report
analysis on two domains, displayed records against saved files, Download and Copy, loading,
completion and error states, Stop during a long search, closing the tab during a run (also
during a multi-domain report with files), a new search after each interruption, invalid and
out-of-range input with recovery, the token guard and the browser console. `layout_check.py`
measures, at four viewport sizes, whether the results pane and Stop are on screen after Start.
Both save screenshots and JSON observations under the run directory and exit non-zero on any
failed check. Inspect the screenshots as well: the DOM checks alone do not show layout.
