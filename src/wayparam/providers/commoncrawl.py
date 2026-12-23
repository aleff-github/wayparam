# SPDX-License-Identifier: GPL-3.0-only

"""Common Crawl CDXJ index provider.

The public index API is intentionally used as a lookup service, not as a bulk
export mechanism. Requests are serialized and rate-limited per run so multiple
wayparam domains do not hammer index.commoncrawl.org concurrently.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import AsyncGenerator
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

import httpx

from ..http import HttpConfig, get_text, is_archive_url, iter_lines
from ..ratelimit import RateLimiter
from ..textsafe import escape_controls
from ..wayback import CdxOptions
from .base import SourceName, SourceRecord

if TYPE_CHECKING:
    from ..checkpoint import Position, Walk

COLLINFO_ENDPOINT = "https://index.commoncrawl.org/collinfo.json"
INDEX_ROOT = "https://index.commoncrawl.org"
_INDEX_RE = re.compile(r"CC-MAIN-[0-9]{4}-[0-9]{2}")


@dataclass(frozen=True)
class CommonCrawlOptions:
    indexes: tuple[str, ...] = ("latest",)
    page_size: int = 5
    rps: float = 1.0
    filters: tuple[str, ...] = ()


def parse_page_count(text: str) -> int | None:
    """Parse the Common Crawl showNumPages JSON response."""
    stripped = text.strip()
    if not stripped:
        return 0
    try:
        payload = json.loads(stripped)
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict):
        return None
    pages = payload.get("pages")
    if isinstance(pages, bool) or not isinstance(pages, (int, str)):
        return None
    try:
        parsed = int(pages)
    except (TypeError, ValueError):
        return None
    return max(0, parsed)


def parse_index_record(line: str) -> SourceRecord | None:
    """Turn one newline-delimited Common Crawl JSON object into a record."""
    try:
        payload = json.loads(line)
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict):
        return None

    url = payload.get("url")
    if not isinstance(url, str) or not url:
        return None

    def optional_text(key: str) -> str | None:
        value = payload.get(key)
        if value is None:
            return None
        return str(value)

    return SourceRecord(
        original=url,
        source="commoncrawl",
        timestamp=optional_text("timestamp"),
        status_code=optional_text("status"),
        mime_type=optional_text("mime"),
    )


def _part_of(walk: Walk, index_id: str) -> Walk:
    """The share of a walk that concerns one crawl."""

    def reached(position: Position) -> None:
        walk.reached({**position, "index": index_id})

    here = walk.start.get("index") == index_id
    return replace(walk, start=walk.start if here else {}, reached=reached)


class CommonCrawlProvider:
    name: SourceName = "commoncrawl"

    def __init__(
        self,
        *,
        options: CommonCrawlOptions,
        query: CdxOptions,
        http: HttpConfig,
    ):
        self._options = options
        self._query = query
        self._http = http
        self._rate_limiter = RateLimiter(options.rps, service="commoncrawl")
        self._request_lock: asyncio.Lock | None = None
        self._resolve_lock: asyncio.Lock | None = None
        self._resolved: list[tuple[str, str]] | None = None

    def _request_guard(self) -> asyncio.Lock:
        if self._request_lock is None:
            self._request_lock = asyncio.Lock()
        return self._request_lock

    def _resolve_guard(self) -> asyncio.Lock:
        if self._resolve_lock is None:
            self._resolve_lock = asyncio.Lock()
        return self._resolve_lock

    async def _get(
        self,
        client: httpx.AsyncClient,
        url: str,
        *,
        params: list[tuple[str, str]] | None = None,
    ) -> str:
        async with self._request_guard():
            return await get_text(
                client,
                url,
                params=params,
                config=self._http,
                empty_statuses={404},
                rate_limiter=self._rate_limiter,
            )

    async def _stream(
        self,
        client: httpx.AsyncClient,
        url: str,
        *,
        params: list[tuple[str, str]],
    ) -> AsyncGenerator[str, None]:
        async with self._request_guard():
            lines = iter_lines(
                client,
                url,
                params=params,
                config=self._http,
                empty_statuses={404},
                rate_limiter=self._rate_limiter,
            )
            try:
                async for line in lines:
                    yield line
            finally:
                await lines.aclose()

    async def _resolve_indexes(self, client: httpx.AsyncClient) -> list[tuple[str, str]]:
        if self._resolved is not None:
            return self._resolved

        async with self._resolve_guard():
            if self._resolved is not None:
                return self._resolved

            requested = self._options.indexes or ("latest",)
            latest: tuple[str, str] | None = None
            if any(value.lower() == "latest" for value in requested):
                raw = await self._get(client, COLLINFO_ENDPOINT)
                try:
                    info = json.loads(raw)
                except json.JSONDecodeError as exc:
                    raise RuntimeError("Common Crawl returned invalid collection metadata") from exc
                if not isinstance(info, list) or not info:
                    raise RuntimeError("Common Crawl collection metadata is empty")
                first = info[0]
                if not isinstance(first, dict):
                    raise RuntimeError("Common Crawl collection metadata is malformed")
                index_id = first.get("id")
                endpoint = first.get("cdx-api")
                if not isinstance(index_id, str) or not isinstance(endpoint, str):
                    raise RuntimeError("Common Crawl latest collection has no usable CDX endpoint")
                if not is_archive_url(endpoint):
                    raise RuntimeError("Common Crawl advertised an endpoint outside its own domain")
                latest = (index_id, endpoint)

            resolved: list[tuple[str, str]] = []
            seen: set[str] = set()
            for requested_id in requested:
                if requested_id.lower() == "latest":
                    assert latest is not None
                    index_id, endpoint = latest
                else:
                    index_id = requested_id.upper()
                    if not _INDEX_RE.fullmatch(index_id):
                        raise ValueError(
                            f"invalid Common Crawl index {requested_id!r}; "
                            "expected CC-MAIN-YYYY-NN or latest"
                        )
                    endpoint = f"{INDEX_ROOT}/{index_id}-index"

                if index_id in seen:
                    continue
                seen.add(index_id)
                resolved.append((index_id, endpoint))

            self._resolved = resolved
            return resolved

    def _base_params(self, domain: str) -> list[tuple[str, str]]:
        match_type = "domain" if self._query.include_subdomains else "host"
        params: list[tuple[str, str]] = [("url", domain), ("matchType", match_type)]
        if self._query.collapse:
            params.append(("collapse", self._query.collapse))
        if self._query.from_ts:
            params.append(("from", self._query.from_ts))
        if self._query.to_ts:
            params.append(("to", self._query.to_ts))
        for value in self._options.filters:
            params.append(("filter", value))
        return params

    async def _page_count(
        self, client: httpx.AsyncClient, endpoint: str, domain: str
    ) -> int | None:
        params = self._base_params(domain)
        params += [
            ("showNumPages", "true"),
            ("pageSize", str(self._options.page_size)),
        ]
        return parse_page_count(await self._get(client, endpoint, params=params))

    async def _iter_index(
        self,
        client: httpx.AsyncClient,
        endpoint: str,
        domain: str,
        walk: Walk | None = None,
    ) -> AsyncGenerator[SourceRecord, None]:
        pages = await self._page_count(client, endpoint, domain)
        if pages is None:
            # The API normally returns {"pages", "pageSize", "blocks"}. A
            # defensive single page is preferable to silently dropping a
            # source if that metadata endpoint changes temporarily.
            pages = 1

        size = self._options.page_size
        first = walk.start_block() // size if walk else 0
        # An index that shrank is not the one the position refers to.
        for page in range(first if first <= pages else 0, pages):
            params = self._base_params(domain)
            params += [
                ("output", "json"),
                ("pageSize", str(self._options.page_size)),
                ("page", str(page)),
            ]
            lines = self._stream(client, endpoint, params=params)
            try:
                async for line in lines:
                    record = parse_index_record(line)
                    if record is None:
                        raise ValueError(
                            f"Malformed Common Crawl index row: {escape_controls(line[:160])}"
                        )
                    yield record
            finally:
                await lines.aclose()
            if walk:
                walk.reached({"block": (page + 1) * size})

    async def iter_urls(
        self, domain: str, *, client: httpx.AsyncClient, walk: Walk | None = None
    ) -> AsyncGenerator[SourceRecord, None]:
        indexes = await self._resolve_indexes(client)
        ids = [index_id for index_id, _ in indexes]
        start = walk.start.get("index") if walk else None
        # "latest" may have moved on since: then there is nothing to skip.
        first = ids.index(start) if isinstance(start, str) and start in ids else 0
        for index_id, endpoint in indexes[first:]:
            part = _part_of(walk, index_id) if walk else None
            records = self._iter_index(client, endpoint, domain, part)
            try:
                async for record in records:
                    yield record
            finally:
                await records.aclose()
