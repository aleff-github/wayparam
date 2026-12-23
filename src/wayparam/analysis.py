# SPDX-License-Identifier: GPL-3.0-only

"""Historical aggregation over Wayback CDX capture metadata."""

from __future__ import annotations

import json
import logging
import os
import sys
from collections import Counter
from collections.abc import Generator, Iterator
from contextlib import ExitStack, suppress
from dataclasses import dataclass, field, replace
from itertools import combinations, islice
from pathlib import Path
from tempfile import TemporaryFile
from urllib.parse import SplitResult, urlsplit

import httpx

from . import __version__
from .config import AnalysisMode, RunConfig, TimelineGranularity
from .core import Budget, DomainStats, ProgressCallback, for_each_domain, open_client
from .filters import filter_and_canonicalize
from .normalize import query_names
from .output import OutputFormat, ResultFile, json_line, result_path
from .ratelimit import RateLimiter
from .textsafe import escape_controls
from .wayback import CaptureRecord, iter_captures

log = logging.getLogger("wayparam")

_PROGRESS_EVERY = 1000
REPORT_SCHEMA = "wayparam-evidence-report/v1"
# n parameters make n*(n-1)/2 pairs. Real endpoints have a few dozen at most,
# but a single archived 15 KB URL can carry 2000, which is two million pairs
# and well over a gigabyte. Such an endpoint is left out of the pair analysis.
MAX_PAIR_PARAMETERS = 100
# A series of crafted URLs just below that limit adds up too. At ~850 bytes per
# pair this keeps the table around 400 MB.
MAX_PAIRS = 500_000


def _min_ts(current: str | None, candidate: str | None) -> str | None:
    if not candidate:
        return current
    if not current:
        return candidate
    return min(current, candidate)


def _max_ts(current: str | None, candidate: str | None) -> str | None:
    if not candidate:
        return current
    if not current:
        return candidate
    return max(current, candidate)


@dataclass
class EndpointHistory:
    url: str
    captures: int = 0
    first_seen: str | None = None
    last_seen: str | None = None
    status_codes: Counter[str] = field(default_factory=Counter)
    mime_types: Counter[str] = field(default_factory=Counter)
    capture_months: set[str] = field(default_factory=set)

    def add(self, capture: CaptureRecord) -> None:
        self.captures += 1
        self.first_seen = _min_ts(self.first_seen, capture.timestamp)
        self.last_seen = _max_ts(self.last_seen, capture.timestamp)
        if capture.status_code:
            self.status_codes[capture.status_code] += 1
        if capture.mime_type:
            self.mime_types[capture.mime_type] += 1
        if capture.timestamp and len(capture.timestamp) >= 6:
            # Interned: a few hundred distinct months, held by every endpoint.
            self.capture_months.add(sys.intern(capture.timestamp[:6]))


@dataclass
class ParameterHistory:
    parameter: str
    endpoints: int = 0
    captures: int = 0
    first_seen: str | None = None
    last_seen: str | None = None

    def add_endpoint(self, endpoint: EndpointHistory) -> None:
        self.endpoints += 1
        self.captures += endpoint.captures
        self.first_seen = _min_ts(self.first_seen, endpoint.first_seen)
        self.last_seen = _max_ts(self.last_seen, endpoint.last_seen)


@dataclass
class ParameterSetHistory:
    parameters: tuple[str, ...]
    urls: int = 0
    captures: int = 0
    first_seen: str | None = None
    last_seen: str | None = None

    def add_endpoint(self, endpoint: EndpointHistory) -> None:
        self.urls += 1
        self.captures += endpoint.captures
        self.first_seen = _min_ts(self.first_seen, endpoint.first_seen)
        self.last_seen = _max_ts(self.last_seen, endpoint.last_seen)


@dataclass
class PathTopology:
    host: str
    path: str
    schemes: set[str] = field(default_factory=set)
    urls: int = 0
    captures: int = 0
    first_seen: str | None = None
    last_seen: str | None = None
    parameters: set[str] = field(default_factory=set)
    parameter_sets: dict[tuple[str, ...], ParameterSetHistory] = field(default_factory=dict)

    def add_endpoint(self, endpoint: EndpointHistory, *, parts: SplitResult | None = None) -> None:
        if parts is None:
            parts = urlsplit(endpoint.url)
        if parts.scheme:
            self.schemes.add(parts.scheme)
        self.urls += 1
        self.captures += endpoint.captures
        self.first_seen = _min_ts(self.first_seen, endpoint.first_seen)
        self.last_seen = _max_ts(self.last_seen, endpoint.last_seen)

        names = tuple(sorted(query_names(parts.query)))
        self.parameters.update(names)
        variant = self.parameter_sets.get(names)
        if variant is None:
            variant = ParameterSetHistory(parameters=names)
            self.parameter_sets[names] = variant
        variant.add_endpoint(endpoint)


@dataclass
class ParameterPairHistory:
    left: str
    right: str
    urls: int = 0
    captures: int = 0
    routes: set[tuple[str, str]] = field(default_factory=set)
    first_seen: str | None = None
    last_seen: str | None = None

    def add_endpoint(
        self, endpoint: EndpointHistory, *, route: tuple[str, str] | None = None
    ) -> None:
        if route is None:
            parts = urlsplit(endpoint.url)
            route = (parts.netloc, parts.path or "/")
        self.urls += 1
        self.captures += endpoint.captures
        self.routes.add(route)
        self.first_seen = _min_ts(self.first_seen, endpoint.first_seen)
        self.last_seen = _max_ts(self.last_seen, endpoint.last_seen)


@dataclass
class DomainHistory:
    domain: str
    fetched: int = 0
    accepted: int = 0
    endpoints: dict[str, EndpointHistory] = field(default_factory=dict)
    accepted_captures_by_month: Counter[str] = field(default_factory=Counter)

    def add(self, canonical_url: str, capture: CaptureRecord) -> None:
        self.accepted += 1
        endpoint = self.endpoints.get(canonical_url)
        if endpoint is None:
            endpoint = EndpointHistory(url=canonical_url)
            self.endpoints[canonical_url] = endpoint
        endpoint.add(capture)
        if capture.timestamp and len(capture.timestamp) >= 6:
            self.accepted_captures_by_month[capture.timestamp[:6]] += 1

    def parameters(self) -> dict[str, ParameterHistory]:
        params: dict[str, ParameterHistory] = {}
        for endpoint in self.endpoints.values():
            for name in query_names(urlsplit(endpoint.url).query):
                item = params.get(name)
                if item is None:
                    item = ParameterHistory(parameter=name)
                    params[name] = item
                item.add_endpoint(endpoint)
        return params

    def cooccurrence(self) -> list[dict]:
        """Aggregate unordered parameter pairs observed on the same archived endpoint."""
        pairs: dict[tuple[str, str], ParameterPairHistory] = {}
        skipped = 0
        truncated = False

        for endpoint in self.endpoints.values():
            parts = urlsplit(endpoint.url)
            names = sorted(query_names(parts.query))
            if len(names) > MAX_PAIR_PARAMETERS:
                skipped += 1
                continue
            route = (parts.netloc, parts.path or "/")
            for left, right in combinations(names, 2):
                key = (left, right)
                item = pairs.get(key)
                if item is None:
                    if len(pairs) >= MAX_PAIRS:
                        truncated = True
                        continue
                    item = ParameterPairHistory(left=left, right=right)
                    pairs[key] = item
                item.add_endpoint(endpoint, route=route)

        if truncated:
            log.warning(
                "%s: more than %d distinct parameter pairs; the co-occurrence analysis "
                "covers the first ones only.",
                self.domain,
                MAX_PAIRS,
            )
        if skipped:
            log.warning(
                "%s: %d endpoint(s) with more than %d parameters left out of the "
                "co-occurrence analysis.",
                self.domain,
                skipped,
                MAX_PAIR_PARAMETERS,
            )
        return [
            {
                "type": "cooccurrence",
                "domain": self.domain,
                "parameters": [item.left, item.right],
                "unique_urls": item.urls,
                "routes": len(item.routes),
                "captures": item.captures,
                "first_seen": item.first_seen,
                "last_seen": item.last_seen,
            }
            for _, item in sorted(pairs.items())
        ]

    def topology(self) -> list[dict]:
        """Group archived endpoint variants by host/path structure."""
        groups: dict[tuple[str, str], PathTopology] = {}

        for endpoint in self.endpoints.values():
            parts = urlsplit(endpoint.url)
            host = parts.netloc
            path = parts.path or "/"
            key = (host, path)
            item = groups.get(key)
            if item is None:
                item = PathTopology(host=host, path=path)
                groups[key] = item
            item.add_endpoint(endpoint, parts=parts)

        records: list[dict] = []
        for key in sorted(groups):
            item = groups[key]
            variants = [
                {
                    "parameters": list(variant.parameters),
                    "unique_urls": variant.urls,
                    "captures": variant.captures,
                    "first_seen": variant.first_seen,
                    "last_seen": variant.last_seen,
                }
                for _, variant in sorted(item.parameter_sets.items())
            ]
            records.append(
                {
                    "type": "topology",
                    "domain": self.domain,
                    "host": item.host,
                    "path": item.path,
                    "schemes": sorted(item.schemes),
                    "captures": item.captures,
                    "unique_urls": item.urls,
                    "unique_parameters": len(item.parameters),
                    "parameters": sorted(item.parameters),
                    "parameter_sets": variants,
                    "first_seen": item.first_seen,
                    "last_seen": item.last_seen,
                }
            )
        return records

    def first_seen(self) -> str | None:
        value: str | None = None
        for endpoint in self.endpoints.values():
            value = _min_ts(value, endpoint.first_seen)
        return value

    def last_seen(self) -> str | None:
        value: str | None = None
        for endpoint in self.endpoints.values():
            value = _max_ts(value, endpoint.last_seen)
        return value

    def status_codes(self) -> Counter[str]:
        total: Counter[str] = Counter()
        for endpoint in self.endpoints.values():
            total.update(endpoint.status_codes)
        return total

    def mime_types(self) -> Counter[str]:
        total: Counter[str] = Counter()
        for endpoint in self.endpoints.values():
            total.update(endpoint.mime_types)
        return total

    def _entities_for_period(self, period: str) -> tuple[set[str], set[str]]:
        urls: set[str] = set()
        parameters: set[str] = set()
        for endpoint in self.endpoints.values():
            if not any(month.startswith(period) for month in endpoint.capture_months):
                continue
            urls.add(endpoint.url)
            parameters.update(query_names(urlsplit(endpoint.url).query))
        return urls, parameters

    def changes(self, baseline: str, comparison: str) -> list[dict]:
        """Compare normalized URL and parameter evidence between two periods."""
        baseline_urls, baseline_parameters = self._entities_for_period(baseline)
        comparison_urls, comparison_parameters = self._entities_for_period(comparison)

        url_added = comparison_urls - baseline_urls
        url_removed = baseline_urls - comparison_urls
        url_persisted = baseline_urls & comparison_urls
        parameter_added = comparison_parameters - baseline_parameters
        parameter_removed = baseline_parameters - comparison_parameters
        parameter_persisted = baseline_parameters & comparison_parameters

        summary = {
            "type": "change_summary",
            "domain": self.domain,
            "baseline": baseline,
            "comparison": comparison,
            "granularity": "year" if len(baseline) == 4 else "month",
            "urls": {
                "baseline": len(baseline_urls),
                "comparison": len(comparison_urls),
                "added": len(url_added),
                "removed": len(url_removed),
                "persisted": len(url_persisted),
            },
            "parameters": {
                "baseline": len(baseline_parameters),
                "comparison": len(comparison_parameters),
                "added": len(parameter_added),
                "removed": len(parameter_removed),
                "persisted": len(parameter_persisted),
            },
        }

        records = [summary]
        groups = (
            ("url", "added", url_added),
            ("url", "removed", url_removed),
            ("url", "persisted", url_persisted),
            ("parameter", "added", parameter_added),
            ("parameter", "removed", parameter_removed),
            ("parameter", "persisted", parameter_persisted),
        )
        for entity, status, values in groups:
            records.extend(
                {
                    "type": "change",
                    "domain": self.domain,
                    "baseline": baseline,
                    "comparison": comparison,
                    "entity": entity,
                    "status": status,
                    "value": value,
                }
                for value in sorted(values)
            )
        return records

    def timeline(self, granularity: TimelineGranularity = "year") -> list[dict]:
        """Aggregate accepted archive evidence into deterministic time buckets."""

        def period(month: str) -> str:
            return month[:4] if granularity == "year" else month

        captures: Counter[str] = Counter()
        for month, count in self.accepted_captures_by_month.items():
            captures[period(month)] += count

        urls: Counter[str] = Counter()
        new_urls: Counter[str] = Counter()
        params_by_period: dict[str, set[str]] = {}
        params_first_seen: dict[str, str | None] = {}

        for endpoint in self.endpoints.values():
            endpoint_periods = {period(month) for month in endpoint.capture_months}
            names = query_names(urlsplit(endpoint.url).query)
            for bucket in endpoint_periods:
                urls[bucket] += 1
                params_by_period.setdefault(bucket, set()).update(names)
            for name in names:
                params_first_seen[name] = _min_ts(params_first_seen.get(name), endpoint.first_seen)

            if endpoint.first_seen and len(endpoint.first_seen) >= 6:
                new_urls[period(endpoint.first_seen[:6])] += 1

        new_params: Counter[str] = Counter()
        for first_seen in params_first_seen.values():
            if first_seen and len(first_seen) >= 6:
                new_params[period(first_seen[:6])] += 1

        periods = sorted(
            set(captures) | set(urls) | set(new_urls) | set(params_by_period) | set(new_params)
        )
        return [
            {
                "type": "timeline",
                "domain": self.domain,
                "period": bucket,
                "captures": captures[bucket],
                "unique_urls": urls[bucket],
                "new_urls": new_urls[bucket],
                "unique_parameters": len(params_by_period.get(bucket, set())),
                "new_parameters": new_params[bucket],
            }
            for bucket in periods
        ]


@dataclass
class HistoryRunResult:
    stats: list[DomainStats] = field(default_factory=list)
    analyses: dict[str, DomainHistory] = field(default_factory=dict)
    errors: list[tuple[str, Exception]] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors


async def _process_domain(
    domain: str,
    cfg: RunConfig,
    *,
    client: httpx.AsyncClient,
    rate_limiter: RateLimiter | None,
    on_progress: ProgressCallback | None,
    budget: Budget,
) -> tuple[DomainStats, DomainHistory, Exception | None]:
    history = DomainHistory(domain=domain)
    complete = True
    error: Exception | None = None

    # Historical statistics require every capture. collapse=urlkey would keep
    # only one row per URL and make first/last seen and capture counts wrong.
    cdx = replace(cfg.cdx, collapse=None, metadata=True)
    captures = iter_captures(
        domain,
        client=client,
        http_config=cfg.http,
        rate_limiter=rate_limiter,
        opt=cdx,
    )

    try:
        async for capture in captures:
            history.fetched += 1
            if on_progress and history.fetched % _PROGRESS_EVERY == 0:
                on_progress(domain, history.fetched, history.accepted)

            canonical = filter_and_canonicalize(capture.original, cfg.filters, cfg.normalize)
            if canonical is None:
                continue

            if not budget.take():
                complete = False
                break

            history.add(canonical, capture)
    except BrokenPipeError:
        raise
    except Exception as exc:  # noqa: BLE001
        complete = False
        error = exc
    finally:
        try:
            await captures.aclose()
        except Exception:  # noqa: BLE001
            log.debug("closing the historical CDX iterator failed", exc_info=True)

    stats = DomainStats(
        domain=domain,
        fetched=history.fetched,
        kept=history.accepted,
        complete=complete,
    )
    return stats, history, error


async def run_history(
    cfg: RunConfig,
    *,
    on_progress: ProgressCallback | None = None,
) -> HistoryRunResult:
    """Collect capture-level metadata and aggregate it per normalized endpoint."""
    rate_limiter = RateLimiter(cfg.rps, service="wayback")
    budget = Budget(cfg.max_results)

    async def worker(domain: str) -> tuple[DomainStats, DomainHistory, Exception | None]:
        if budget.exhausted:
            empty = DomainHistory(domain=domain)
            return DomainStats(domain, 0, 0, complete=False), empty, None
        return await _process_domain(
            domain,
            cfg,
            client=client,
            rate_limiter=rate_limiter,
            on_progress=on_progress,
            budget=budget,
        )

    async with open_client(cfg) as client:
        results = await for_each_domain(cfg, worker)

    out = HistoryRunResult()
    for domain, result in results:
        if isinstance(result, Exception):
            out.errors.append((domain, result))
            continue

        stats, history, error = result
        out.stats.append(stats)
        out.analyses[domain] = history
        if error is not None:
            out.errors.append((domain, error))

    return out


def _counter_dict(counter: Counter[str]) -> dict[str, int]:
    return {key: counter[key] for key in sorted(counter)}


def records_for(
    history: DomainHistory,
    mode: AnalysisMode,
    *,
    timeline_granularity: TimelineGranularity = "year",
    compare_periods: tuple[str, str] | None = None,
    report_complete: bool | None = None,
    report_bounded: bool = False,
) -> list[dict]:
    """Return deterministic serializable records for one analysis view."""
    if mode == "report":
        return report_records(
            history,
            timeline_granularity=timeline_granularity,
            compare_periods=compare_periods,
            complete=report_complete,
            bounded=report_bounded,
        )

    if mode == "history":
        return [
            {
                "type": "history",
                "domain": history.domain,
                "url": endpoint.url,
                "first_seen": endpoint.first_seen,
                "last_seen": endpoint.last_seen,
                "captures": endpoint.captures,
                "status_codes": _counter_dict(endpoint.status_codes),
                "mime_types": _counter_dict(endpoint.mime_types),
            }
            for endpoint in sorted(history.endpoints.values(), key=lambda item: item.url)
        ]

    if mode == "params":
        return [
            {
                "type": "param",
                "domain": history.domain,
                "parameter": item.parameter,
                "endpoints": item.endpoints,
                "captures": item.captures,
                "first_seen": item.first_seen,
                "last_seen": item.last_seen,
            }
            for item in sorted(history.parameters().values(), key=lambda item: item.parameter)
        ]

    if mode == "timeline":
        return history.timeline(timeline_granularity)

    if mode == "topology":
        return history.topology()

    if mode == "cooccurrence":
        return history.cooccurrence()

    if mode == "changes":
        if compare_periods is None:
            raise ValueError("changes analysis requires two comparison periods")
        return history.changes(*compare_periods)

    params = history.parameters()
    return [
        {
            "type": "summary",
            "domain": history.domain,
            "captures": history.fetched,
            "accepted_captures": history.accepted,
            "unique_urls": len(history.endpoints),
            "unique_parameters": len(params),
            "first_seen": history.first_seen(),
            "last_seen": history.last_seen(),
            "status_codes": _counter_dict(history.status_codes()),
            "mime_types": _counter_dict(history.mime_types()),
        }
    ]


def report_records(
    history: DomainHistory,
    *,
    timeline_granularity: TimelineGranularity = "year",
    compare_periods: tuple[str, str] | None = None,
    complete: bool | None = None,
    bounded: bool = False,
) -> list[dict]:
    """Build a versioned JSONL evidence bundle from one historical aggregation."""
    sections: list[AnalysisMode] = [
        "summary",
        "history",
        "params",
        "timeline",
        "topology",
        "cooccurrence",
    ]
    if compare_periods is not None:
        sections.append("changes")

    manifest = {
        "type": "report_manifest",
        "schema": REPORT_SCHEMA,
        "generator": {"name": "wayparam", "version": __version__},
        "domain": history.domain,
        "source": "wayback",
        "evidence_scope": "archive-index",
        "sections": list(sections),
        "timeline_granularity": timeline_granularity,
        "compare_periods": list(compare_periods) if compare_periods else None,
        "complete": complete,
        "bounded_capture_budget": bounded,
        "limitations": [
            "Archive-index evidence only; no live-target state is inferred.",
            "Bounded or incomplete runs may omit archived evidence.",
        ],
    }

    out = [manifest]
    for section in sections:
        out.extend(
            {"type": "report_record", "section": section, "record": record}
            for record in records_for(
                history,
                section,
                timeline_granularity=timeline_granularity,
                compare_periods=compare_periods,
            )
        )
    return out


def _compact_counter(value: dict[str, int]) -> str:
    return ",".join(f"{key}:{count}" for key, count in value.items()) or "-"


def format_record(record: dict, fmt: OutputFormat) -> str:
    if fmt == "jsonl":
        return json_line(record, compact=True)
    # Fields are escaped one by one, so that a TAB or newline decoded from an
    # archived parameter name cannot pass for a separator.
    return "\t".join(map(escape_controls, _txt_fields(record)))


def _txt_fields(record: dict) -> list[str]:
    kind = record["type"]
    if kind in {"report_manifest", "report_record"}:
        raise ValueError("evidence reports require jsonl output")
    if kind == "history":
        return [
            record["url"],
            record["first_seen"] or "-",
            record["last_seen"] or "-",
            str(record["captures"]),
            _compact_counter(record["status_codes"]),
            _compact_counter(record["mime_types"]),
        ]
    if kind == "param":
        return [
            record["parameter"],
            str(record["endpoints"]),
            str(record["captures"]),
            record["first_seen"] or "-",
            record["last_seen"] or "-",
        ]
    if kind == "timeline":
        return [
            record["period"],
            str(record["captures"]),
            str(record["unique_urls"]),
            str(record["new_urls"]),
            str(record["unique_parameters"]),
            str(record["new_parameters"]),
        ]
    if kind == "topology":
        parameter_sets = (
            ";".join(
                f"{','.join(item['parameters']) or '-'}:{item['unique_urls']}:{item['captures']}"
                for item in record["parameter_sets"]
            )
            or "-"
        )
        return [
            record["host"],
            record["path"],
            ",".join(record["schemes"]) or "-",
            str(record["captures"]),
            str(record["unique_urls"]),
            str(record["unique_parameters"]),
            ",".join(record["parameters"]) or "-",
            str(len(record["parameter_sets"])),
            parameter_sets,
            record["first_seen"] or "-",
            record["last_seen"] or "-",
        ]
    if kind == "cooccurrence":
        return [
            record["parameters"][0],
            record["parameters"][1],
            str(record["unique_urls"]),
            str(record["routes"]),
            str(record["captures"]),
            record["first_seen"] or "-",
            record["last_seen"] or "-",
        ]
    if kind == "change_summary":
        urls = record["urls"]
        params = record["parameters"]
        return [
            "summary",
            record["baseline"],
            record["comparison"],
            f"urls={urls['baseline']}->{urls['comparison']}",
            f"url_added={urls['added']}",
            f"url_removed={urls['removed']}",
            f"url_persisted={urls['persisted']}",
            f"parameters={params['baseline']}->{params['comparison']}",
            f"parameter_added={params['added']}",
            f"parameter_removed={params['removed']}",
            f"parameter_persisted={params['persisted']}",
        ]
    if kind == "change":
        return [
            record["baseline"],
            record["comparison"],
            record["entity"],
            record["status"],
            record["value"],
        ]
    return [
        record["domain"],
        f"captures={record['captures']}",
        f"accepted={record['accepted_captures']}",
        f"unique_urls={record['unique_urls']}",
        f"unique_parameters={record['unique_parameters']}",
        f"first_seen={record['first_seen'] or '-'}",
        f"last_seen={record['last_seen'] or '-'}",
        f"status_codes={_compact_counter(record['status_codes'])}",
        f"mime_types={_compact_counter(record['mime_types'])}",
    ]


def analysis_path(outdir: Path, domain: str, mode: AnalysisMode, fmt: OutputFormat) -> Path:
    return result_path(outdir, domain, "jsonl" if fmt == "jsonl" else "txt", mode=mode)


def _analysis_batches(
    result: HistoryRunResult, cfg: RunConfig, mode: AnalysisMode
) -> Iterator[tuple[str, list[dict]]]:
    stats_by_domain = {item.domain: item for item in result.stats}
    for domain in cfg.domains:
        history = result.analyses.get(domain)
        if history is None:
            continue
        stats = stats_by_domain.get(domain)
        yield (
            domain,
            records_for(
                history,
                mode,
                timeline_granularity=cfg.timeline_granularity,
                compare_periods=cfg.compare_periods,
                report_complete=stats.complete if stats else None,
                report_bounded=cfg.max_results > 0,
            ),
        )


def _write_analysis_batch(
    cfg: RunConfig, mode: AnalysisMode, domain: str, records: list[dict]
) -> None:
    out = ResultFile(analysis_path(cfg.outdir, domain, mode, cfg.out_format))
    try:
        for record in records:
            out.fh.write(format_record(record, cfg.out_format) + "\n")
    except BaseException:
        out.abandon()
        raise
    out.commit()


def _save(
    result: HistoryRunResult, cfg: RunConfig, mode: AnalysisMode, domain: str, records: list[dict]
) -> None:
    """Write one domain's file, unless that would replace a good one with less."""
    failed = any(domain == name for name, _ in result.errors)
    path = analysis_path(cfg.outdir, domain, mode, cfg.out_format)
    if failed and os.path.lexists(path):
        log.warning("%s: the search failed, so %s was left as it was.", domain, path)
        return
    _write_analysis_batch(cfg, mode, domain, records)


def write_analysis_files(result: HistoryRunResult, cfg: RunConfig, mode: AnalysisMode) -> None:
    if not cfg.write_files:
        return
    cfg.outdir.mkdir(parents=True, exist_ok=True)
    for domain, records in _analysis_batches(result, cfg, mode):
        _save(result, cfg, mode, domain, records)
        # Release this domain before records_for allocates the next batch.
        del records


def iter_analysis_output(
    result: HistoryRunResult, cfg: RunConfig, mode: AnalysisMode, *, display: bool = True
) -> Generator[dict, None, None]:
    """Write all files before display, reusing expensive aggregations.

    A single domain needs no temporary storage. For multiple domains, spool
    expensive analyses to bound memory; rebuild the cheap history projection.
    A closed stdout/browser must not prevent later files from being written.
    Unavailable temporary storage falls back to regeneration.
    """
    if not display:
        write_analysis_files(result, cfg, mode)
        return
    if not cfg.write_files:
        for _, records in _analysis_batches(result, cfg, mode):
            yield from records
            del records
        return

    # One domain already fits in the records_for list: no spool or second pass.
    if len(cfg.domains) == 1:
        cfg.outdir.mkdir(parents=True, exist_ok=True)
        for domain, records in _analysis_batches(result, cfg, mode):
            _save(result, cfg, mode, domain, records)
            yield from records
        return

    # History only sorts/projects endpoints. JSON encoding + decoding a spool
    # costs more than rebuilding those records, especially with TXT output.
    if mode == "history":
        write_analysis_files(result, cfg, mode)
        for _, records in _analysis_batches(result, cfg, mode):
            yield from records
            del records
        return

    cfg.outdir.mkdir(parents=True, exist_ok=True)
    storage = ExitStack()
    try:
        spool = storage.enter_context(TemporaryFile(mode="w+t", encoding="utf-8", newline="\n"))
    except OSError:
        spool = None
    failed = False
    displayed = 0
    try:
        for domain, records in _analysis_batches(result, cfg, mode):
            # Final-file failures must propagate; only temporary I/O is optional.
            _save(result, cfg, mode, domain, records)
            if spool is not None and not failed:
                for record in records:
                    line = json.dumps(record, ensure_ascii=False) + "\n"
                    try:
                        spool.write(line)
                    except OSError:
                        failed = True
                        # Reclaim shared disk space before writing later files.
                        with suppress(OSError):
                            storage.close()
                        break
            del records
        if spool is not None and not failed:
            try:
                spool.seek(0)  # Also flushes buffered writes before replay.
            except OSError:
                failed = True
            while not failed:
                try:
                    line = spool.readline()
                except OSError:
                    break
                if not line:
                    return
                # Keep the yield outside the I/O handler: consumer errors are not
                # storage failures and must never trigger replay.
                yield json.loads(line)
                displayed += 1
    finally:
        # A failed buffered write may fail again on close. Final files are already
        # authoritative; ExitStack still attempts to release the temporary handle.
        with suppress(OSError):
            storage.close()

    # No temporary storage, or a failed replay: regenerate only display records.
    # Skip any prefix already delivered so a late read failure cannot duplicate it.
    for _, records in _analysis_batches(result, cfg, mode):
        skip = min(displayed, len(records))
        displayed -= skip
        yield from islice(records, skip, None)
        del records
