# SPDX-License-Identifier: GPL-3.0-only

from __future__ import annotations

import json
import sys
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal, TextIO
from urllib.parse import quote

OutputFormat = Literal["txt", "jsonl"]


@dataclass(frozen=True)
class UrlRecord:
    domain: str
    url: str
    source: str = "wayback"
    fetched_at: str | None = None


def now_utc_iso() -> str:
    """UTC timestamp suitable for logs/JSONL (seconds precision)."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def result_path(outdir: Path, domain: str, fmt: OutputFormat, *, mode: str | None = None) -> Path:
    """Keep filename escaping identical for all output modes."""
    safe_domain = quote(domain, safe=".-_")
    suffix = f".{mode}" if mode is not None else ""
    return outdir / f"{safe_domain}{suffix}.{fmt}"


def open_outfile(path: Path) -> TextIO:
    path.parent.mkdir(parents=True, exist_ok=True)
    return path.open("w", encoding="utf-8", newline="\n")


def _record_line(rec: UrlRecord, fmt: OutputFormat) -> str:
    if fmt == "txt":
        return rec.url
    if type(rec) is not UrlRecord:
        # Preserve the public writers' support for extended dataclass records.
        return json.dumps(asdict(rec), ensure_ascii=False)
    return json.dumps(
        {
            "domain": rec.domain,
            "url": rec.url,
            "source": rec.source,
            "fetched_at": rec.fetched_at,
        },
        ensure_ascii=False,
    )


def write_record(fh: TextIO, rec: UrlRecord, fmt: OutputFormat) -> None:
    fh.write(_record_line(rec, fmt) + "\n")


def print_record_stdout(rec: UrlRecord, fmt: OutputFormat) -> None:
    print(_record_line(rec, fmt), flush=True)


def print_hint_stderr(message: str) -> None:
    """Diagnostics that must not pollute stdout/pipes."""
    print(message, file=sys.stderr, flush=True)
