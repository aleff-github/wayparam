# SPDX-License-Identifier: GPL-3.0-only

from __future__ import annotations

import errno
import json
import os
import stat
import sys
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Literal, TextIO
from urllib.parse import quote

from .textsafe import escape_controls, escape_json_controls

OutputFormat = Literal["txt", "jsonl"]


@dataclass(frozen=True)
class UrlRecord:
    domain: str
    url: str
    source: str = "wayback"
    fetched_at: str | None = None


@lru_cache(maxsize=1)
def _utc_iso(second: int) -> str:
    return datetime.fromtimestamp(second, timezone.utc).isoformat(timespec="seconds")


def now_utc_iso() -> str:
    """UTC timestamp suitable for logs/JSONL (seconds precision)."""
    # Called once per record, while the answer changes once per second.
    return _utc_iso(int(time.time()))


def result_path(outdir: Path, domain: str, fmt: OutputFormat, *, mode: str | None = None) -> Path:
    """Keep filename escaping identical for all output modes.

    A target may include a port or a bracketed IPv6 literal. Characters such as
    ":" are legal in POSIX filenames but not on Windows, so only the unsafe
    parts are encoded and ordinary domains stay readable.
    """
    safe_domain = quote(domain, safe=".-_")
    suffix = f".{mode}" if mode is not None else ""
    return outdir / f"{safe_domain}{suffix}.{fmt}"


#: Added to the name of a result that is still being collected.
PARTIAL_SUFFIX = ".partial"


def _refuse_trap(info: os.stat_result, path: str | Path) -> None:
    if stat.S_ISLNK(info.st_mode):
        raise OSError(errno.ELOOP, "refusing to write through a symbolic link", str(path))
    if not stat.S_ISREG(info.st_mode):
        raise OSError(errno.EINVAL, "refusing to write to a special file", str(path))
    if info.st_nlink > 1:
        raise OSError(errno.EMLINK, "refusing to write to a hard-linked file", str(path))


def open_untrapped(path: str, flags: int) -> int:
    """Open a file in the output directory, but only if it is what it looks like.

    The output directory may be writable by others, and result names are
    predictable. A link planted there would redirect the write to any file this
    process may modify, so nothing is truncated before the opened file is known
    to be a regular one with no other name.
    """
    truncate = flags & os.O_TRUNC
    # O_NONBLOCK: a planted FIFO must fail instead of hanging the run.
    flags = flags & ~os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    if os.path.islink(path):  # a clear message, and platforms without O_NOFOLLOW
        _refuse_trap(os.lstat(path), path)
    fd = os.open(path, flags, 0o666)
    try:
        _refuse_trap(os.fstat(fd), path)
        if truncate:
            os.ftruncate(fd, 0)
    except BaseException:
        os.close(fd)
        raise
    return fd


def open_outfile(path: Path, *, append: bool = False) -> TextIO:
    path.parent.mkdir(parents=True, exist_ok=True)
    mode: Literal["a", "w"] = "a" if append else "w"
    return open(path, mode, encoding="utf-8", newline="\n", opener=open_untrapped)


class ResultFile:
    """A result that takes its final name only once it is complete.

    Until then it is written next to it, as NAME.partial. An archive that goes
    offline halfway through must not cost the user the results of a search that
    did work.
    """

    def __init__(self, path: Path, *, append: bool = False):
        self.path = path
        self.partial = path.with_name(path.name + PARTIAL_SUFFIX)
        self._mode: int | None = None
        try:
            earlier = os.lstat(path)
        except FileNotFoundError:
            pass
        else:
            # Found out now rather than after an hour of collecting.
            _refuse_trap(earlier, path)
            self._mode = stat.S_IMODE(earlier.st_mode)
        self.fh = open_outfile(self.partial, append=append)

    def commit(self) -> None:
        """Replace the earlier result, if any, in one step."""
        self.fh.close()
        if self._mode is not None:  # somebody may have made it private
            os.chmod(self.partial, self._mode)
        os.replace(self.partial, self.path)

    def abandon(self, *, keep_empty: bool = False) -> bool:
        """Leave the earlier result alone. True if the partial file was kept."""
        self.fh.close()
        if keep_empty or self.partial.stat().st_size > 0:
            return True
        self.partial.unlink()
        return False


def json_line(record: dict, *, compact: bool = False) -> str:
    """Serialize one JSONL record that is safe to print to a terminal."""
    separators = (",", ":") if compact else None
    return escape_json_controls(json.dumps(record, ensure_ascii=False, separators=separators))


def _record_line(rec: UrlRecord, fmt: OutputFormat) -> str:
    if fmt == "txt":
        return escape_controls(rec.url)
    if type(rec) is not UrlRecord:
        # Preserve the public writers' support for extended dataclass records.
        return json_line(asdict(rec))
    return json_line(
        {
            "domain": rec.domain,
            "url": rec.url,
            "source": rec.source,
            "fetched_at": rec.fetched_at,
        }
    )


def write_record(fh: TextIO, rec: UrlRecord, fmt: OutputFormat) -> None:
    fh.write(_record_line(rec, fmt) + "\n")


def print_record_stdout(rec: UrlRecord, fmt: OutputFormat) -> None:
    print(_record_line(rec, fmt), flush=True)


def print_hint_stderr(message: str) -> None:
    """Diagnostics that must not pollute stdout/pipes."""
    print(message, file=sys.stderr, flush=True)
