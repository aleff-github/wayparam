# SPDX-License-Identifier: GPL-3.0-only

"""Orchestration: fetch, filter, normalize and emit URLs for a set of domains.

This module knows nothing about argparse, terminals or HTTP servers. Frontends
build a RunConfig, optionally pass a callback to observe records as they are
produced, and get a RunResult back.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from typing import TypeVar

import httpx

from .checkpoint import Checkpoint, Walk
from .config import RunConfig
from .filters import filter_and_canonicalize
from .http import refuse_foreign_request
from .output import ResultFile, UrlRecord, now_utc_iso, result_path, write_record
from .providers import UrlProvider, build_providers

log = logging.getLogger("wayparam")

_T = TypeVar("_T")

RecordCallback = Callable[[UrlRecord], None]

#: Called as (domain, fetched, kept) while a domain is still being processed.
ProgressCallback = Callable[[str, int, int], None]

# One CDX page is up to 50k rows, so progress has to come from inside a page.
_PROGRESS_EVERY = 1000
# A run can be killed at any point; an unflushed buffer would lose the tail.
_FLUSH_EVERY = 200


@dataclass(frozen=True)
class DomainStats:
    domain: str
    fetched: int
    kept: int
    #: False when the domain stopped before the CDX stream was exhausted --
    #: it failed, or the run hit its global --max-results budget.
    complete: bool = True


@dataclass
class RunResult:
    stats: list[DomainStats] = field(default_factory=list)
    errors: list[tuple[str, Exception]] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors


class Budget:
    """Global cap on emitted records, shared by every domain in a run.

    asyncio runs these coroutines on one thread, and there is no await between
    the check and the increment, so a plain counter is enough.
    """

    def __init__(self, limit: int):
        self.limit = max(0, limit)
        self.used = 0

    @property
    def exhausted(self) -> bool:
        return self.limit > 0 and self.used >= self.limit

    def take(self) -> bool:
        """Claim one slot. False means the run has produced all it was asked for."""
        if self.limit <= 0:
            return True
        if self.used >= self.limit:
            return False
        self.used += 1
        return True


def open_client(cfg: RunConfig) -> httpx.AsyncClient:
    """The HTTP client shared by every domain of one run."""
    return httpx.AsyncClient(
        proxy=cfg.http.proxy,
        limits=httpx.Limits(
            max_connections=max(10, cfg.concurrency * 4),
            max_keepalive_connections=max(10, cfg.concurrency * 2),
        ),
        follow_redirects=True,
        event_hooks={"request": [refuse_foreign_request]},
    )


async def for_each_domain(
    cfg: RunConfig, worker: Callable[[str], Awaitable[_T]]
) -> list[tuple[str, _T | Exception]]:
    """Run `worker` for every domain, at most cfg.concurrency at a time.

    One failing domain is returned as its exception and does not affect the
    others. BrokenPipeError is different: the consumer is gone, so whatever the
    remaining domains would still download, or truncate on disk, is wasted.
    They are cancelled before it propagates.
    """
    results: dict[int, tuple[str, _T | Exception]] = {}
    pending = iter(enumerate(cfg.domains))

    async def drain() -> None:
        # Shared by all of them: a list may hold far more domains than it is
        # reasonable to create tasks for up front.
        for index, domain in pending:
            try:
                results[index] = (domain, await worker(domain))
            except BrokenPipeError:
                raise
            except Exception as exc:  # noqa: BLE001 - reported per domain
                results[index] = (domain, exc)

    tasks = [
        asyncio.create_task(drain()) for _ in range(min(max(1, cfg.concurrency), len(cfg.domains)))
    ]
    try:
        await asyncio.gather(*tasks)
    except BaseException:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise
    return [results[index] for index in range(len(cfg.domains))]


def fingerprint(url: str) -> int:
    """A compact stand-in for a URL in the per-domain dedup set.

    That set holds one entry for every URL a domain emits and lives for the
    whole domain, so it is what bounds a large run. Measured over 300k typical
    URLs, keeping the strings costs ~148 bytes per entry against ~72 for a
    16-byte digest -- about 340 MB instead of 710 MB at five million URLs.

    128 bits rather than 64: a collision here would silently drop a URL, which
    is the one failure mode this tool must not have. At a hundred million URLs
    the birthday probability is around 1e-23, against 3e-4 for 64 bits.

    blake2b and not the built-in hash(): hash() is randomised per process, and
    a fingerprint that changes between runs is a trap for anyone who later
    wants to persist or compare these.
    """
    return int.from_bytes(hashlib.blake2b(url.encode("utf-8"), digest_size=16).digest(), "big")


class _Store:
    """Where the results of one domain are kept while they are collected."""

    def __init__(self, domain: str, cfg: RunConfig):
        path = result_path(cfg.outdir, domain, cfg.out_format)
        self._cfg = cfg
        self._domain = domain
        self._checkpoint = Checkpoint(path, domain, cfg)
        self._file = ResultFile(path, append=self._checkpoint.resumed)
        self._written = 0

    def earlier_records(self) -> Iterable[UrlRecord]:
        """What an interrupted run of the same search had already collected."""
        if not self._checkpoint.resumed:
            return ()
        log.warning("%s: continuing the search that was interrupted.", self._domain)
        return self._checkpoint.earlier_records(self._domain, self._cfg.out_format)

    def add(self, rec: UrlRecord) -> None:
        write_record(self._file.fh, rec, self._cfg.out_format)
        self._written += 1
        if self._written % _FLUSH_EVERY == 0:
            self._file.fh.flush()

    def finished(self, source: str) -> bool:
        return self._checkpoint.finished(source)

    def finish(self, source: str) -> None:
        self._checkpoint.finish(source)

    def walk(self, source: str) -> Walk:
        return self._checkpoint.walk(source, self._file.fh.flush)

    def close(self, *, success: bool) -> None:
        if success:
            self._file.commit()
            self._checkpoint.discard()
        elif self._file.abandon(keep_empty=self._checkpoint.started):
            self._checkpoint.save()
            log.warning(
                "%s: what was collected so far is in %s. Run the same search again to continue it.",
                self._domain,
                self._file.partial,
            )
        else:
            self._checkpoint.discard()


async def _process_domain(
    domain: str,
    cfg: RunConfig,
    *,
    client: httpx.AsyncClient,
    providers: list[UrlProvider],
    on_record: RecordCallback | None,
    on_progress: ProgressCallback | None,
    budget: Budget,
) -> tuple[DomainStats, list[Exception]]:
    """Process one domain, returning what it produced *and* what stopped it.

    A domain that dies halfway through pagination has still produced real
    output, so the failure is returned alongside the stats instead of
    destroying them.
    """
    fetched = 0
    kept = 0
    complete = True
    errors: list[Exception] = []
    seen: set[int | tuple[str, int]] = set()

    def is_new(url: str, source: str) -> bool:
        fp = fingerprint(url)
        key = (source, fp) if cfg.provenance else fp
        if key in seen:
            return False
        seen.add(key)
        return True

    store = _Store(domain, cfg) if cfg.write_files else None
    success = False
    try:
        for rec in store.earlier_records() if store else ():
            if is_new(rec.url, rec.source) and budget.take():
                kept += 1
                if on_record:
                    on_record(rec)

        for provider_index, provider in enumerate(providers):
            if budget.exhausted:
                complete = False
                break
            if store and store.finished(provider.name):
                continue

            walk = store.walk(provider.name) if store else None
            records = provider.iter_urls(domain, client=client, walk=walk)
            try:
                async for item in records:
                    fetched += 1
                    if on_progress and fetched % _PROGRESS_EVERY == 0:
                        on_progress(domain, fetched, kept)

                    # Filter before canonicalizing: most archived URLs are static
                    # assets, so the early exit is what keeps the common path cheap.
                    canon = filter_and_canonicalize(item.original, cfg.filters, cfg.normalize)
                    if canon is None or not is_new(canon, item.source):
                        continue

                    if not budget.take():
                        complete = False
                        break

                    kept += 1
                    rec = UrlRecord(
                        domain=domain,
                        url=canon,
                        source=item.source,
                        fetched_at=now_utc_iso(),
                    )
                    if store:
                        store.add(rec)
                    if on_record:
                        on_record(rec)
                else:
                    if store:
                        store.finish(provider.name)

            except BrokenPipeError:
                raise
            except Exception as exc:  # noqa: BLE001 - one source may fail while another works
                complete = False
                error = RuntimeError(f"{provider.name}: {exc}")
                error.__cause__ = exc  # keeps the reason available to explain()
                errors.append(error)
            finally:
                try:
                    await records.aclose()
                except Exception:  # noqa: BLE001 - never mask the original failure
                    log.debug("closing the %s iterator failed", provider.name, exc_info=True)

            if budget.exhausted and provider_index < len(providers) - 1:
                complete = False
                break
        success = not errors
    finally:
        if store:
            store.close(success=success)

    stats = DomainStats(domain=domain, fetched=fetched, kept=kept, complete=complete)
    return stats, errors


async def run(
    cfg: RunConfig,
    *,
    on_record: RecordCallback | None = None,
    on_progress: ProgressCallback | None = None,
) -> RunResult:
    """Process every domain in `cfg`, collecting stats and per-domain errors.

    A domain that fails still contributes the stats it managed to produce, so
    `RunResult.stats` and `RunResult.errors` can both mention the same domain.
    BrokenPipeError is never collected: a closed output is the consumer going
    away, which concerns the whole run rather than one domain.
    """
    if cfg.write_files:
        cfg.outdir.mkdir(parents=True, exist_ok=True)

    budget = Budget(cfg.max_results)
    providers = build_providers(cfg)

    async def worker(domain: str) -> tuple[DomainStats, list[Exception]]:
        if budget.exhausted:
            # The cap was reached while this domain waited its turn; there is
            # nothing to fetch it for.
            return DomainStats(domain=domain, fetched=0, kept=0, complete=False), []
        return await _process_domain(
            domain,
            cfg,
            client=client,
            providers=providers,
            on_record=on_record,
            on_progress=on_progress,
            budget=budget,
        )

    async with open_client(cfg) as client:
        results = await for_each_domain(cfg, worker)

    out = RunResult()
    for domain, r in results:
        if isinstance(r, Exception):
            # Nothing came back at all: no stats to report for this domain.
            out.errors.append((domain, r))
            continue
        stats, errors = r
        out.stats.append(stats)
        out.errors.extend((domain, error) for error in errors)
        log.info(
            "%s: fetched=%d kept=%d%s",
            stats.domain,
            stats.fetched,
            stats.kept,
            "" if stats.complete else " (incomplete)",
        )
    return out
