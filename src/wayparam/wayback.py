# SPDX-License-Identifier: GPL-3.0-only

"""Talking to the Wayback CDX API, including the two ways it paginates.

The endpoint offers two pagination mechanisms, and they are not equivalent:

* ``showResumeKey`` walks the filtered result with an opaque cursor. It costs
  one request per ``limit`` rows, but -- measured against the live API -- the
  server drops exactly one row at each page boundary while ``collapse`` is on.
* ``showNumPages``/``page`` walks the *index* in fixed blocks. It is lossless
  with ``collapse``, but the number of requests follows the size of the
  domain's index rather than the size of the filtered result.

The default (``auto``) sends one resumeKey request: a result that fits in a
single response has no boundary, so nothing can be lost and the block API would
only cost extra requests. Only a genuinely multi-page result is worth paying
for the block walk.

Block pages are streamed line by line, because their size is bounded by the
domain's index rather than by ``--limit``; the resumeKey walk buffers, because
finding the cursor means looking at the last line and its pages are capped at
``--limit`` rows anyway.
"""

from __future__ import annotations

import logging
import re
import sys
from collections.abc import AsyncGenerator
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

import httpx

from .diagnostics import HttpRequestError
from .http import HttpConfig, get_text, iter_lines
from .ratelimit import RateLimiter
from .textsafe import escape_controls

if TYPE_CHECKING:
    from .checkpoint import Walk

log = logging.getLogger("wayparam")

CDX_ENDPOINT = "https://web.archive.org/cdx/search/cdx"

PAGINATION_MODES = ("auto", "blocks", "resume")

# Asking for the row format turns showNumPages into a bare "-", so the page
# count has to be requested without it.
_URL_FIELDS = "original"
_METADATA_FIELDS = "timestamp,statuscode,mimetype,original"


@dataclass(frozen=True)
class CdxOptions:
    include_subdomains: bool = False
    collapse: str | None = "urlkey"
    from_ts: str | None = None
    to_ts: str | None = None
    limit: int = 50000
    filters: list[str] | None = None
    match_type: str | None = None
    #: One of PAGINATION_MODES.
    pagination: str = "auto"
    #: Index blocks (about 6000 rows each) per request in block mode. Bigger
    #: means fewer, slower, heavier responses. 9 is the most that Internet
    #: Archive recommends; it gives no guarantees from 10 on.
    block_size: int = 9
    #: Ask CDX for capture metadata in addition to the original URL.
    metadata: bool = False


@dataclass(frozen=True)
class CaptureRecord:
    original: str
    timestamp: str | None = None
    status_code: str | None = None
    mime_type: str | None = None


def _output_params(opt: CdxOptions) -> list[tuple[str, str]]:
    fields = _METADATA_FIELDS if opt.metadata else _URL_FIELDS
    return [("output", "txt"), ("fl", fields)]


_url_row_re = re.compile(r"[a-z][a-z0-9+.-]*:|.*://", re.IGNORECASE)
_resume_key_re = re.compile(r"^resumeKey:?\s*(.+)$", re.IGNORECASE)


def _filter_params(domain: str, opt: CdxOptions) -> list[tuple[str, str]]:
    """The parameters that select rows, shared by every request shape."""
    match_type = opt.match_type or ("domain" if opt.include_subdomains else "host")

    params: list[tuple[str, str]] = [("url", domain), ("matchType", match_type)]
    if opt.collapse:
        params.append(("collapse", opt.collapse))
    if opt.from_ts:
        params.append(("from", opt.from_ts))
    if opt.to_ts:
        params.append(("to", opt.to_ts))
    for f in opt.filters or []:
        params.append(("filter", f))
    return params


def _build_params(domain: str, opt: CdxOptions, resume_key: str | None) -> list[tuple[str, str]]:
    """One page of the resumeKey walk."""
    params = _filter_params(domain, opt) + _output_params(opt)
    params += [("showResumeKey", "true"), ("limit", str(opt.limit))]
    if resume_key:
        params.append(("resumeKey", resume_key))
    return params


def _build_block_params(domain: str, opt: CdxOptions, page: int) -> list[tuple[str, str]]:
    """One block of the page/pageSize walk."""
    params = _filter_params(domain, opt) + _output_params(opt)
    params += [("pageSize", str(opt.block_size)), ("page", str(page))]
    return params


def _build_num_pages_params(domain: str, opt: CdxOptions) -> list[tuple[str, str]]:
    """How many blocks the query spans.

    Deliberately without _OUTPUT_PARAMS: asking for output=txt&fl=original here
    makes the endpoint answer "-" no matter what, which reads as "pagination
    unavailable" and silently sends every run down the lossy path.
    """
    params = _filter_params(domain, opt)
    params += [("showNumPages", "true"), ("pageSize", str(opt.block_size))]
    return params


def parse_num_pages(text: str) -> int | None:
    """The page count, or None when the API says pagination is unavailable."""
    stripped = text.strip()
    try:
        pages = int(stripped)
    except ValueError:
        return None
    return max(0, pages)


def _split_rows(text: str, *, metadata: bool = False) -> tuple[list[str], str | None]:
    """Separate the rows of one buffered page from its trailing resumeKey."""
    # LF only: see http._LineSplitter for why splitlines() is not safe here.
    rows = [row for row in map(str.strip, text.split("\n")) if row]
    if not rows:
        return [], None

    last = rows[-1]
    explicit = _resume_key_re.match(last)
    if explicit:
        return rows[:-1], (explicit.group(1).strip() or None)

    if metadata:
        is_row = parse_capture_line(last) is not None
    else:
        # Not only http: the index also holds rows such as "dns:example.com".
        # A cursor is percent-encoded and never contains a colon.
        is_row = _url_row_re.match(last) is not None
    return (rows, None) if is_row else (rows[:-1], last)


def parse_capture_line(line: str) -> CaptureRecord | None:
    """Parse one metadata row requested as timestamp,statuscode,mimetype,original."""
    parts = line.strip().split(maxsplit=3)
    if len(parts) != 4:
        return None
    timestamp, status_code, mime_type, original = parts
    if not timestamp.isdigit() or not original:
        return None
    return CaptureRecord(
        original=original,
        timestamp=timestamp,
        # A handful of values repeated on every row, and kept as dict keys.
        status_code=None if status_code == "-" else sys.intern(status_code),
        mime_type=None if mime_type == "-" else sys.intern(mime_type),
    )


async def _get(
    url_params: list[tuple[str, str]],
    *,
    client: httpx.AsyncClient,
    http_config: HttpConfig,
    rate_limiter: RateLimiter | None,
    retry_slow: bool = True,
) -> str:
    return await get_text(
        client,
        CDX_ENDPOINT,
        params=url_params,
        config=http_config,
        rate_limiter=rate_limiter,
        retry_slow=retry_slow,
    )


def _warn_resume_collapse(domain: str, opt: CdxOptions) -> None:
    # Collapse drops one row per resumeKey boundary; block pagination avoids it.
    log.warning(
        "%s: resumeKey paging with collapse=%s drops one URL per page boundary. "
        "Use --pagination blocks, leave --pagination auto (the default), "
        "or use --no-collapse for a complete result set.",
        domain,
        opt.collapse,
    )


async def _iter_rows(
    domain: str,
    *,
    client: httpx.AsyncClient,
    http_config: HttpConfig,
    rate_limiter: RateLimiter | None,
    opt: CdxOptions,
    walk: Walk | None = None,
) -> AsyncGenerator[str, None]:
    """Walk every page of a query in the configured mode, yielding raw rows.

    Only the block walk can be continued by `walk`: its pages have fixed places.
    """
    mode = opt.pagination if opt.pagination in PAGINATION_MODES else "auto"
    start_block = walk.start_block() if walk else 0
    if mode == "auto" and start_block:
        mode = "blocks"  # the probe already found more than one page

    if mode == "auto":
        try:
            text = await _get(
                _build_params(domain, opt, None),
                client=client,
                http_config=http_config,
                rate_limiter=rate_limiter,
                retry_slow=False,
            )
        except HttpRequestError as exc:
            if exc.reason != "too_slow":
                raise
            # The server scans until it has `limit` matching rows, which may
            # take it past its own time limit. A block page scans a fixed
            # amount, so ask that way instead of repeating a doomed query.
            log.warning(
                "%s: the archive did not answer in time. Asking for smaller pieces instead.", domain
            )
            mode = "blocks"

    if mode == "auto":
        rows, resume_key = _split_rows(text, metadata=opt.metadata)
        del text
        if not resume_key:
            # Single response, so there is no page boundary to lose anything
            # at. This is the cheap and exact path for most queries.
            for row in rows:
                yield row
            return
        # More than one page: the resumeKey walk would start losing rows here.
        # Discard the probe and take the block walk instead, so everything
        # yielded (and counted) comes from one consistent pass.
        del rows
        mode = "blocks"

    if mode == "blocks":
        pages = parse_num_pages(
            await _get(
                _build_num_pages_params(domain, opt),
                client=client,
                http_config=http_config,
                rate_limiter=rate_limiter,
            )
        )
        if pages is not None:
            first = start_block // opt.block_size
            if first > pages:  # not the index that the position refers to
                first = 0
            if first:
                log.warning("%s: continuing at page %d of %d.", domain, first + 1, pages)
            for page in range(first, pages):
                # Streamed, not buffered: a block page is the one response that
                # can run to tens of megabytes, and the whole point of asking
                # for many blocks at once is to make it big.
                lines = iter_lines(
                    client,
                    CDX_ENDPOINT,
                    params=_build_block_params(domain, opt, page),
                    config=http_config,
                    rate_limiter=rate_limiter,
                )
                try:
                    async for line in lines:
                        yield line
                finally:
                    await lines.aclose()
                if walk:
                    walk.reached({"block": (page + 1) * opt.block_size})
            return
        log.warning(
            "%s: the CDX block pagination API is unavailable for this query; "
            "falling back to resumeKey paging.",
            domain,
        )

    resume_key = None
    seen_resume_keys: set[str] = set()
    while True:
        text = await _get(
            _build_params(domain, opt, resume_key),
            client=client,
            http_config=http_config,
            rate_limiter=rate_limiter,
        )
        rows, resume_key = _split_rows(text, metadata=opt.metadata)
        for row in rows:
            yield row

        if not resume_key:
            return
        if opt.collapse and not seen_resume_keys:
            # Measured against the live API: once a request resumes from a
            # resumeKey, collapsing drops exactly one row at each page
            # boundary. --pagination blocks does not have this problem.
            _warn_resume_collapse(domain, opt)
        if resume_key in seen_resume_keys:
            return
        seen_resume_keys.add(resume_key)


def iter_original_urls(
    domain: str,
    *,
    client: httpx.AsyncClient,
    http_config: HttpConfig,
    rate_limiter: RateLimiter | None,
    opt: CdxOptions,
    walk: Walk | None = None,
    # AsyncGenerator, not AsyncIterator: callers close this explicitly when they
    # stop early, and only a generator offers aclose().
) -> AsyncGenerator[str, None]:
    """Yield the archived URLs of a domain, one per CDX row."""
    # This public iterator has always yielded URL-only rows. Keep that contract
    # even if a caller reuses CdxOptions from a metadata-oriented workflow.
    if opt.metadata:
        opt = replace(opt, metadata=False)
    return _iter_rows(
        domain,
        client=client,
        http_config=http_config,
        rate_limiter=rate_limiter,
        opt=opt,
        walk=walk,
    )


async def iter_captures(
    domain: str,
    *,
    client: httpx.AsyncClient,
    http_config: HttpConfig,
    rate_limiter: RateLimiter | None,
    opt: CdxOptions,
) -> AsyncGenerator[CaptureRecord, None]:
    """Yield CDX capture rows, optionally including timestamp/status/MIME metadata."""
    rows = _iter_rows(
        domain, client=client, http_config=http_config, rate_limiter=rate_limiter, opt=opt
    )
    try:
        async for row in rows:
            record = parse_capture_line(row) if opt.metadata else CaptureRecord(original=row)
            if record is None:
                raise ValueError(f"Malformed CDX metadata row: {escape_controls(row[:160])}")
            yield record
    finally:
        await rows.aclose()
