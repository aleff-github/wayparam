# SPDX-License-Identifier: GPL-3.0-only

from __future__ import annotations

import argparse
import asyncio
import io
import logging
import math
import os
import re
import sys
from contextlib import closing
from pathlib import Path

from . import __version__
from .analysis import (
    HistoryRunResult,
    format_record,
    iter_analysis_output,
    run_history,
)
from .config import AnalysisMode, RunConfig, build_filter_options, validate_compare_periods
from .core import RunResult, run
from .diagnostics import WAYBACK_DEFAULT_RPS, WAYBACK_MAX_RPS, explanations
from .http import HttpConfig, validate_proxy, validate_user_agent
from .io import normalize_domain, read_domains
from .normalize import NormalizeOptions
from .output import UrlRecord, print_hint_stderr, print_record_stdout
from .privileges import PrivilegeError, drop_privileges
from .providers import CommonCrawlOptions, SourceName, parse_source_names
from .source_analysis import (
    SourceSummaryRunResult,
    format_source_summary,
    run_source_summary,
    write_source_summary_files,
)
from .wayback import PAGINATION_MODES, CdxOptions

log = logging.getLogger("wayparam")


def _source_list(value: str) -> tuple[SourceName, ...]:
    try:
        return parse_source_names(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from None


def _cc_indexes(values: list[str] | None) -> tuple[str, ...]:
    if not values:
        return ("latest",)
    out: list[str] = []
    for value in values:
        for raw in value.split(","):
            index = raw.strip()
            if index and index not in out:
                out.append(index)
    return tuple(out or ["latest"])


def _positive_int(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("must be an integer") from None
    if parsed <= 0:
        raise argparse.ArgumentTypeError("must be greater than 0")
    return parsed


def _nonnegative_int(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("must be an integer") from None
    if parsed < 0:
        raise argparse.ArgumentTypeError("must be 0 or greater")
    return parsed


def _positive_float(value: str) -> float:
    try:
        parsed = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError("must be a number") from None
    if not math.isfinite(parsed) or parsed <= 0:
        raise argparse.ArgumentTypeError("must be a finite number greater than 0")
    return parsed


def _nonnegative_float(value: str) -> float:
    try:
        parsed = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError("must be a number") from None
    if not math.isfinite(parsed) or parsed < 0:
        raise argparse.ArgumentTypeError("must be a finite number 0 or greater")
    return parsed


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="wayparam",
        description="Fetch and normalize parameterized URLs from web archive indexes.",
    )

    src = p.add_mutually_exclusive_group(required=True)
    src.add_argument("-d", "--domain", help="Single domain/host (e.g. example.com)")
    src.add_argument("-l", "--list", help="File with domains (one per line). Use '-' for stdin.")

    p.add_argument("-o", "--outdir", default="results", help="Output directory (default: results)")
    p.add_argument(
        "--stdout",
        action="store_true",
        help="Stream results to stdout (machine-readable). Diagnostics stay on stderr.",
    )
    p.add_argument(
        "--format",
        choices=["txt", "jsonl"],
        default="txt",
        help="Output format: txt or jsonl (default: txt)",
    )
    p.add_argument(
        "--no-files", action="store_true", help="Do not write per-domain files (use with --stdout)."
    )
    p.add_argument(
        "--restart",
        action="store_true",
        help="Start over instead of continuing an interrupted search.",
    )
    p.add_argument(
        "--stats", action="store_true", help="Print per-domain stats to stderr at the end."
    )
    p.add_argument("--quiet", action="store_true", help="Only show errors (stderr).")

    p.add_argument(
        "--source",
        type=_source_list,
        default=("wayback",),
        metavar="NAME[,NAME...]",
        help="Archive source(s) in priority order: wayback, commoncrawl "
        "(default: wayback). Combined sources are deduplicated.",
    )
    p.add_argument(
        "--provenance",
        action="store_true",
        help="Preserve one normalized JSONL record per archive source instead of "
        "deduplicating the same endpoint across sources.",
    )

    analysis = p.add_mutually_exclusive_group()
    analysis.add_argument(
        "--history",
        dest="analysis",
        action="store_const",
        const="history",
        help="Aggregate capture history per normalized URL (first/last seen, counts, status/MIME).",
    )
    analysis.add_argument(
        "--params",
        dest="analysis",
        action="store_const",
        const="params",
        help="Aggregate historical prevalence per query-parameter name.",
    )
    analysis.add_argument(
        "--summary",
        dest="analysis",
        action="store_const",
        const="summary",
        help="Emit one historical summary record per domain.",
    )
    analysis.add_argument(
        "--timeline",
        dest="analysis",
        action="store_const",
        const="timeline",
        help="Aggregate accepted historical evidence into year/month time buckets.",
    )
    analysis.add_argument(
        "--topology",
        dest="analysis",
        action="store_const",
        const="topology",
        help="Group archived endpoint variants by host/path and parameter-set structure.",
    )
    analysis.add_argument(
        "--cooccurrence",
        dest="analysis",
        action="store_const",
        const="cooccurrence",
        help="Aggregate parameter pairs observed together on archived endpoint variants.",
    )
    analysis.add_argument(
        "--report",
        dest="analysis",
        action="store_const",
        const="report",
        help="Emit a versioned JSONL evidence bundle from one historical archive pass.",
    )
    analysis.add_argument(
        "--changes",
        nargs=2,
        metavar=("BASELINE", "COMPARISON"),
        help="Compare archive evidence between two YYYY or YYYYMM periods.",
    )
    analysis.add_argument(
        "--source-summary",
        action="store_true",
        help="Summarize union, overlap and source-exclusive normalized URLs across archives.",
    )

    p.add_argument(
        "--timeline-granularity",
        choices=["year", "month"],
        default="year",
        help="Time bucket for --timeline/--report: year or month (default: year).",
    )
    p.add_argument(
        "--report-changes",
        nargs=2,
        metavar=("BASELINE", "COMPARISON"),
        help="Include YYYY or YYYYMM period-change evidence inside --report.",
    )

    # Shared archive query options
    p.add_argument(
        "--include-subdomains", action="store_true", help="Include subdomains (matchType=domain)."
    )
    p.add_argument(
        "--from", dest="from_ts", default=None, help="Filter captures from timestamp/year."
    )
    p.add_argument("--to", dest="to_ts", default=None, help="Filter captures to timestamp/year.")
    p.add_argument(
        "--no-collapse", action="store_true", help="Disable collapse=urlkey (more duplicates)."
    )
    p.add_argument(
        "--filter",
        action="append",
        default=None,
        help="Wayback CDX filter string (repeatable). Example: statuscode:200",
    )
    p.add_argument(
        "--limit",
        "--page-size",
        dest="limit",
        type=_positive_int,
        default=50000,
        help="CDX rows per request in resumeKey mode -- not a cap on results "
        "(default: 50000). Use --max-results to bound a run.",
    )
    p.add_argument(
        "--pagination",
        choices=list(PAGINATION_MODES),
        default="auto",
        help="How to walk multi-page results: 'auto' probes with one request and "
        "switches to the block API only when the result spans pages; 'blocks' always "
        "uses it; 'resume' uses resumeKey paging, which drops one URL per page "
        "boundary while collapse is on (default: auto).",
    )
    p.add_argument(
        "--block-size",
        type=_positive_int,
        default=CdxOptions.block_size,
        help="CDX index blocks per request in block mode (default: 9, the most that Internet "
        "Archive recommends). Larger means fewer but slower and heavier responses.",
    )
    p.add_argument(
        "--max-results",
        type=_nonnegative_int,
        default=0,
        help="Stop after this many emitted URLs; in historical modes, accepted captures. "
        "With --source-summary the same cap is applied independently to each selected "
        "source (0 = no cap).",
    )

    # Common Crawl options
    p.add_argument(
        "--cc-index",
        action="append",
        default=None,
        metavar="ID",
        help="Common Crawl index ID (repeatable or comma-separated). "
        "Use 'latest' for the newest crawl (default: latest).",
    )
    p.add_argument(
        "--cc-page-size",
        type=_positive_int,
        default=5,
        help="Common Crawl compressed index blocks per page (default: 5).",
    )
    p.add_argument(
        "--cc-rps",
        type=_nonnegative_float,
        default=1.0,
        help="Common Crawl index requests per second (default: 1).",
    )
    p.add_argument(
        "--cc-filter",
        action="append",
        default=None,
        help="Common Crawl CDXJ filter string (repeatable). Example: status:200",
    )

    # Normalization/filtering options
    p.add_argument(
        "--placeholder", default="FUZZ", help="Placeholder for parameter values (default: FUZZ)."
    )
    p.add_argument("--keep-values", action="store_true", help="Keep original parameter values.")
    p.add_argument(
        "--all-urls", action="store_true", help="Keep URLs even without query parameters."
    )
    p.add_argument(
        "--drop-tracking",
        action="store_true",
        default=True,
        help="Drop common tracking params (default: on).",
    )
    p.add_argument(
        "--no-drop-tracking",
        action="store_false",
        dest="drop_tracking",
        help="Do not drop tracking params.",
    )

    p.add_argument(
        "--ext-blacklist",
        default=None,
        help="Comma-separated extensions to exclude (overrides defaults).",
    )
    p.add_argument(
        "--ext-whitelist",
        default=None,
        help="Comma-separated extensions to allow; anything else is excluded.",
    )
    p.add_argument(
        "--exclude-path-regex",
        action="append",
        default=None,
        help="Regex to exclude by PATH (repeatable).",
    )

    # Performance/network
    p.add_argument(
        "--concurrency",
        type=_positive_int,
        default=6,
        help="Concurrent domains (default: 6).",
    )
    p.add_argument(
        "--rps",
        type=_nonnegative_float,
        default=WAYBACK_DEFAULT_RPS,
        help="Requests per second to Wayback, for the whole run (default: 0.4, that is 24 per "
        "minute). Wayback blocks addresses that exceed about 30 per minute. 0 = no limit.",
    )
    p.add_argument(
        "--timeout",
        type=_positive_float,
        default=HttpConfig.timeout_s,
        help="HTTP timeout seconds (default: 65, as the archive itself gives up after 60).",
    )
    p.add_argument("--retries", type=_nonnegative_int, default=4, help="HTTP retries (default: 4).")
    p.add_argument("--proxy", default=None, help="HTTP proxy URL (e.g. http://127.0.0.1:8080).")
    p.add_argument("--user-agent", default=None, help="Override User-Agent.")
    p.add_argument(
        "-v", "--verbose", action="count", default=0, help="Increase log verbosity (-v or -vv)."
    )
    p.add_argument("--version", action="version", version=f"wayparam {__version__}")
    return p


def _setup_logging(verbosity: int, quiet: bool) -> None:
    if quiet:
        level = logging.ERROR
    else:
        level = logging.WARNING
        if verbosity == 1:
            level = logging.INFO
        elif verbosity >= 2:
            level = logging.DEBUG
    logging.basicConfig(level=level, format="%(levelname)s %(message)s")


class _ProgressLine:
    """A single self-overwriting status line on stderr.

    Only used on a terminal: in a pipeline the carriage returns would be
    noise, and stderr is where a `2>` redirect collects real diagnostics.
    """

    def __init__(self) -> None:
        self._per_domain: dict[str, tuple[int, int]] = {}
        self._drawn = False

    def __call__(self, domain: str, fetched: int, kept: int) -> None:
        self._per_domain[domain] = (fetched, kept)
        total_fetched = sum(f for f, _ in self._per_domain.values())
        total_kept = sum(k for _, k in self._per_domain.values())
        label = domain if len(self._per_domain) == 1 else f"{len(self._per_domain)} domains"
        print(
            f"\r{label}: fetched={total_fetched} kept={total_kept}\x1b[K",
            end="",
            file=sys.stderr,
            flush=True,
        )
        self._drawn = True

    def clear(self) -> None:
        if self._drawn:
            print("\r\x1b[K", end="", file=sys.stderr, flush=True)
            self._drawn = False


def _make_progress(quiet: bool) -> _ProgressLine | None:
    if quiet or not sys.stderr.isatty():
        return None
    return _ProgressLine()


def build_config(args: argparse.Namespace) -> RunConfig:
    """Translate parsed CLI arguments into a frontend-independent RunConfig."""
    if args.domain:
        domain = normalize_domain(args.domain)
        domains = [domain] if domain else []
    else:
        domains = read_domains(args.list)

    raw_compare_periods = args.changes or args.report_changes
    compare_periods = (
        validate_compare_periods((raw_compare_periods[0], raw_compare_periods[1]))
        if raw_compare_periods
        else None
    )
    analysis_mode: AnalysisMode | None = "changes" if args.changes else args.analysis

    return RunConfig(
        domains=domains,
        sources=args.source,
        outdir=Path(args.outdir),
        write_files=not args.no_files,
        restart=args.restart,
        out_format=args.format,
        analysis=analysis_mode,
        timeline_granularity=args.timeline_granularity,
        compare_periods=compare_periods,
        provenance=args.provenance,
        source_summary=args.source_summary,
        max_results=args.max_results,
        concurrency=args.concurrency,
        rps=args.rps,
        http=HttpConfig(
            timeout_s=args.timeout,
            retries=args.retries,
            user_agent=validate_user_agent(args.user_agent),
            proxy=validate_proxy(args.proxy),
        ),
        cdx=CdxOptions(
            include_subdomains=args.include_subdomains,
            collapse=None if args.no_collapse else "urlkey",
            from_ts=args.from_ts,
            to_ts=args.to_ts,
            limit=args.limit,
            filters=args.filter,
            pagination=args.pagination,
            block_size=args.block_size,
        ),
        commoncrawl=CommonCrawlOptions(
            indexes=_cc_indexes(args.cc_index),
            page_size=args.cc_page_size,
            rps=args.cc_rps,
            filters=tuple(args.cc_filter or ()),
        ),
        normalize=NormalizeOptions(
            placeholder=args.placeholder,
            keep_values=args.keep_values,
            only_params=(not args.all_urls),
            drop_tracking=args.drop_tracking,
        ),
        filters=build_filter_options(
            ext_blacklist=args.ext_blacklist,
            ext_whitelist=args.ext_whitelist,
            exclude_path_regex=args.exclude_path_regex,
        ),
    )


def _report(result: RunResult | HistoryRunResult | SourceSummaryRunResult, show_stats: bool) -> int:
    for domain, exc in result.errors:
        log.error("%s: %s", domain, exc)
    for text in explanations(result.errors):
        print_hint_stderr(f"\n{text}")
    if result.errors:
        failed = list(dict.fromkeys(domain for domain, _ in result.errors))
        names = ", ".join(failed[:10]) + (f" and {len(failed) - 10} more" if failed[10:] else "")
        print_hint_stderr(f"\nResults are missing or incomplete for: {names}")

    if show_stats:
        for st in result.stats:
            suffix = "" if st.complete else " (incomplete)"
            print_hint_stderr(f"Stats: {st.domain}: fetched={st.fetched} kept={st.kept}{suffix}")

    # A failing domain now still reports the stats it produced, so the exit
    # code has to come from the errors rather than from a count of stats.
    return 0 if result.ok else 2


def _make_stdout_unicode_safe() -> None:
    """Archived URLs may hold any character; the locale must not stop a run.

    Redirected output is UTF-8 like the result files, where Windows would pick
    a legacy code page. A terminal keeps its encoding and gets escapes instead.
    """
    if isinstance(sys.stdout, io.TextIOWrapper):
        if sys.stdout.isatty():
            sys.stdout.reconfigure(errors="backslashreplace")
        else:
            sys.stdout.reconfigure(encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    if argv is None:
        # Started as a command, as opposed to called from someone's process.
        try:
            drop_privileges()
        except PrivilegeError as exc:
            parser.error(str(exc))
        _make_stdout_unicode_safe()
    args = parser.parse_args(argv)

    if args.no_files and not args.stdout:
        parser.error("--no-files requires --stdout")
    if args.provenance and args.format != "jsonl":
        parser.error("--provenance requires --format jsonl")
    if args.analysis == "report" and args.format != "jsonl":
        parser.error("--report requires --format jsonl")
    if args.report_changes and args.analysis != "report":
        parser.error("--report-changes requires --report")
    if args.report_changes and args.changes:
        parser.error("--report-changes cannot be combined with --changes")
    if args.provenance and (args.analysis or args.changes):
        parser.error("--provenance cannot be combined with historical analysis modes")
    if args.provenance and args.source_summary:
        parser.error("--provenance cannot be combined with --source-summary")

    _setup_logging(args.verbose, args.quiet)

    # Bad input is a usage error, not a crash: argparse exits 2 with a one-line
    # message instead of unwinding a traceback at the user.
    try:
        cfg = build_config(args)
    except re.error as exc:
        parser.error(f"invalid --exclude-path-regex: {exc}")
    except OSError as exc:
        parser.error(f"cannot read the domain list: {exc}")
    except ValueError as exc:
        parser.error(str(exc))

    if not cfg.domains:
        parser.error("no domains to process")

    if cfg.analysis and cfg.sources != ("wayback",):
        parser.error(
            "--history/--params/--summary/--timeline/--changes/--topology/--cooccurrence/--report currently require --source wayback"
        )
    if cfg.source_summary and len(cfg.sources) < 2:
        parser.error("--source-summary requires at least two archive sources")

    if "wayback" in cfg.sources and not 0 < cfg.rps <= WAYBACK_MAX_RPS:
        log.warning(
            "Wayback allows about 30 requests per minute (--rps 0.5) for each IP address. "
            "Exceeding that can get yours blocked for an hour or more."
        )
    if "commoncrawl" in cfg.sources and cfg.http.proxy:
        log.warning(
            "Common Crawl advises against proxy networks for its public index API; "
            "the configured proxy will still be used."
        )
    if "commoncrawl" in cfg.sources and cfg.commoncrawl.rps <= 0:
        log.warning(
            "Common Crawl recommends sleeping between index API calls; "
            "--cc-rps 0 disables that protection."
        )

    progress = _make_progress(args.quiet)
    try:
        on_record = None
        if args.stdout:

            def on_record(rec: UrlRecord) -> None:
                print_record_stdout(rec, cfg.out_format)

        if cfg.source_summary:
            source_result = asyncio.run(run_source_summary(cfg, on_progress=progress))
            if progress:
                progress.clear()
            write_source_summary_files(source_result, cfg)
            if args.stdout:
                for domain in cfg.domains:
                    summary = source_result.summaries.get(domain)
                    if summary is not None:
                        print(format_source_summary(summary, cfg.out_format), flush=True)
            return _report(source_result, args.stats)

        if cfg.analysis:
            history_result = asyncio.run(run_history(cfg, on_progress=progress))
            if progress:
                progress.clear()

            with closing(
                iter_analysis_output(history_result, cfg, cfg.analysis, display=args.stdout)
            ) as records:
                # Everything is computed by now, so there is nothing to stream:
                # let stdout buffer instead of issuing one write per record.
                for record in records:
                    print(format_record(record, cfg.out_format))
            if args.stdout:
                sys.stdout.flush()
            return _report(history_result, args.stats)

        url_result = asyncio.run(run(cfg, on_record=on_record, on_progress=progress))
        # Erase the status line before anything else writes to stderr, or the
        # report lands on the same line as the last progress update.
        if progress:
            progress.clear()
        return _report(url_result, args.stats)
    except KeyboardInterrupt:
        return 130
    except BrokenPipeError:
        # Downstream closed the pipe (e.g. `wayparam -d x --stdout | head`).
        # Redirect stdout to devnull so the interpreter's flush-on-exit does
        # not raise a second BrokenPipeError, then exit like a Unix filter
        # killed by SIGPIPE (128 + 13). See the note on SIGPIPE in the
        # Python docs for the signal module.
        try:
            devnull = os.open(os.devnull, os.O_WRONLY)
            os.dup2(devnull, sys.stdout.fileno())
        except (OSError, ValueError):
            # stdout has no real file descriptor (captured/embedded): nothing
            # to silence, and nothing to fail over.
            pass
        return 141
    except OSError as exc:
        # An unwritable --outdir or a full disk. Archive failures never get
        # here: they are collected per domain.
        if progress:
            progress.clear()
        log.error("cannot write the results: %s", exc)
        return 2
    finally:
        # However main() leaves, the terminal must not keep a half-drawn line.
        if progress:
            progress.clear()
