# SPDX-License-Identifier: GPL-3.0-only

"""Continue a search that was interrupted.

An archive walk is a long series of pages, and Wayback allows 24 of them per
minute. When one fails for good, or the user presses Ctrl+C, what was collected
stays in `NAME.partial` and `NAME.resume` remembers how far each source got.
Running the same search again picks up from there.

Pages are remembered as index blocks, which do not depend on how many of them
are requested at a time: lowering --block-size after a timeout keeps the
progress. The page that failed is read again from its start, and rows already in
the partial file are recognized as duplicates.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import time
from collections.abc import Callable, Iterator
from contextlib import suppress
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from .output import PARTIAL_SUFFIX, UrlRecord, open_outfile, open_untrapped

if TYPE_CHECKING:
    from .config import RunConfig

log = logging.getLogger("wayparam")

RESUME_SUFFIX = ".resume"
# The index keeps changing. After this long, starting over is more honest.
MAX_AGE_S = 7 * 24 * 3600
_VERSION = 1
_MAX_STATE_BYTES = 8 * 1024

Position = dict[str, "int | str"]


@dataclass
class Walk:
    """One source's walk over its pages: where to start, whom to tell."""

    start: Position = field(default_factory=dict)
    #: Called after every page, once all its rows have been consumed.
    reached: Callable[[Position], None] = lambda _position: None

    def start_block(self) -> int:
        block = self.start.get("block")
        return block if isinstance(block, int) and block > 0 else 0


def _signature(domain: str, cfg: RunConfig) -> str:
    """Identify everything that decides which rows a search produces."""
    cdx = asdict(cfg.cdx)
    for irrelevant in ("block_size", "limit", "pagination", "metadata"):
        del cdx[irrelevant]
    parts = [
        domain,
        cfg.sources,
        cfg.out_format,
        cfg.provenance,
        cfg.max_results,
        cdx,
        cfg.commoncrawl.indexes,
        cfg.commoncrawl.filters,
        asdict(cfg.normalize),
        sorted(cfg.filters.ext_blacklist),
        sorted(cfg.filters.ext_whitelist) if cfg.filters.ext_whitelist is not None else None,
        [(rx.pattern, rx.flags) for rx in cfg.filters.path_exclude_regex or []],
    ]
    return hashlib.sha256(json.dumps(parts, sort_keys=True).encode("utf-8")).hexdigest()


class Checkpoint:
    """How far an interrupted search got, stored next to its partial results."""

    def __init__(self, result: Path, domain: str, cfg: RunConfig):
        self.path = result.with_name(result.name + RESUME_SUFFIX)
        self._partial = result.with_name(result.name + PARTIAL_SUFFIX)
        self._signature = _signature(domain, cfg)
        self._sources: dict[str, Position] = {}
        #: True when there is an earlier run to continue. It may not have found
        #: any row yet: pages full of images take just as long to read.
        self.resumed = False
        if not cfg.restart and self._load():
            self.resumed = self._drop_torn_line() and self._readable(domain, cfg.out_format)
        if not self.resumed:
            self._sources = {}

    def _load(self) -> bool:
        try:
            with open(self.path, "rb", opener=open_untrapped) as fh:
                state = json.loads(fh.read(_MAX_STATE_BYTES))
            if state["version"] != _VERSION or state["signature"] != self._signature:
                return False
            if not 0 <= time.time() - state["updated"] <= MAX_AGE_S:
                return False
            if os.lstat(self._partial).st_size < state["size"]:
                # Rows were lost after the position was saved, for instance in
                # a power failure. Keep the others, but trust no position.
                return True
            for source, position in state["sources"].items():
                self._sources[str(source)] = {
                    str(key): value
                    for key, value in position.items()
                    if isinstance(value, (int, str))
                }
        except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
            return False
        return True

    def _drop_torn_line(self) -> bool:
        """A killed process may have left half a row at the end."""
        try:
            with open(self._partial, "r+b", opener=open_untrapped) as fh:
                end = fh.seek(0, os.SEEK_END)
                while end > 0:
                    start = max(0, end - 65536)
                    fh.seek(start)
                    newline = fh.read(end - start).rfind(b"\n")
                    if newline >= 0:
                        end = start + newline + 1
                        break
                    end = start
                fh.truncate(end)
        except OSError:
            return False
        return True

    def _readable(self, domain: str, out_format: str) -> bool:
        """Check every row first: half of a replay could not be taken back."""
        try:
            return all("://" in rec.url for rec in self.earlier_records(domain, out_format))
        except (OSError, ValueError, RecursionError):
            return False

    def earlier_records(self, domain: str, out_format: str) -> Iterator[UrlRecord]:
        """The rows already collected. ValueError when the file is not ours."""
        with open(self._partial, encoding="utf-8", newline="\n", opener=open_untrapped) as fh:
            for line in fh:
                line = line.rstrip("\n")
                if out_format == "txt":
                    yield UrlRecord(domain=domain, url=line)
                    continue
                row = json.loads(line)
                try:
                    yield UrlRecord(
                        domain=domain,
                        url=str(row["url"]),
                        source=str(row["source"]),
                        fetched_at=row["fetched_at"],
                    )
                except (KeyError, TypeError):
                    raise ValueError("not a wayparam record") from None

    @property
    def started(self) -> bool:
        """Has any page been completed?"""
        return bool(self._sources)

    def finished(self, source: str) -> bool:
        return self._sources.get(source, {}).get("done") == 1

    def walk(self, source: str, flush: Callable[[], None]) -> Walk:
        def reached(position: Position) -> None:
            flush()  # the rows must be on disk before the position that skips them
            self._sources[source] = position
            self.save()

        return Walk(start=dict(self._sources.get(source, {})), reached=reached)

    def finish(self, source: str) -> None:
        self._sources[source] = {"done": 1}

    def save(self) -> None:
        state = {
            "version": _VERSION,
            "signature": self._signature,
            "updated": int(time.time()),
            "size": self._partial.stat().st_size,
            "sources": self._sources,
        }
        temporary = self.path.with_name(self.path.name + ".new")
        with open_outfile(temporary) as fh:
            json.dump(state, fh)
        os.replace(temporary, self.path)

    def discard(self) -> None:
        with suppress(OSError):
            self.path.unlink()
