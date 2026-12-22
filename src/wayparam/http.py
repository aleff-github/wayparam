# SPDX-License-Identifier: GPL-3.0-only

from __future__ import annotations

import asyncio
import importlib.util
import logging
import random
from collections.abc import AsyncGenerator
from dataclasses import dataclass

import httpx

from . import __version__
from .diagnostics import (
    HttpRequestError,
    Reason,
    advice_for,
    reason_for_exception,
    reason_for_status,
)
from .ratelimit import RateLimiter

log = logging.getLogger("wayparam")

# Says who is asking. Both archives deal with abusive bots, and a program posing
# as a browser is harder to tell from one -- or to write to when it misbehaves.
DEFAULT_USER_AGENT = f"wayparam/{__version__} (+https://github.com/aleff-github/wayparam)"


@dataclass(frozen=True)
class HttpConfig:
    #: Just above the 60 seconds after which the archive's gateway answers 504:
    #: giving up earlier leaves the server working on an abandoned query.
    timeout_s: float = 65.0
    retries: int = 4
    backoff_base_s: float = 4.0
    max_backoff_s: float = 60.0
    user_agent: str | None = None
    proxy: str | None = None


def _backoff(config: HttpConfig, attempt: int) -> float:
    """Exponential backoff, half fixed and half random.

    Without the random half, concurrent domains that all hit a 503 retry in
    lockstep. Without the fixed one, a retry may follow at once and spend the
    attempts on the same moment of overload, which tends to last a while.
    """
    # The exponent is bounded only to stay within float range on huge --retries.
    ceiling = min(config.backoff_base_s * 2.0 ** min(attempt, 64), config.max_backoff_s)
    return random.uniform(ceiling / 2, ceiling)


# Statuses that a later identical request may well not get. Anything else in the
# 4xx range is an answer, and asking again only adds load and delay.
_TRANSIENT_4XX = frozenset({408, 425, 429})

# After a 429 without Retry-After. Internet Archive blocks addresses that keep
# going for more than a minute.
RATE_LIMIT_PAUSE_S = 60.0
# Asked to wait longer than this, it is better to tell the user.
MAX_RATE_LIMIT_PAUSE_S = 300.0
# So many requests given up on in a row mean the service is down, not the query.
_OUTAGE_AFTER = 3
_SERVICE_WIDE: frozenset[Reason] = frozenset({"overloaded", "unreachable", "dns", "tls", "proxy"})

# Only these services are ever queried. A redirect is followed inside them and
# nowhere else, so an index response cannot point wayparam at another machine.
_ARCHIVE_DOMAINS = ("archive.org", "commoncrawl.org")

# No index row comes anywhere near this; a body without newlines must not be
# accumulated in memory without limit.
MAX_LINE_CHARS = 1 << 20


def is_archive_url(url: str | httpx.URL) -> bool:
    parsed = httpx.URL(url)
    return parsed.scheme == "https" and any(
        parsed.host == domain or parsed.host.endswith("." + domain) for domain in _ARCHIVE_DOMAINS
    )


async def refuse_foreign_request(request: httpx.Request) -> None:
    """httpx request hook: it also runs for every redirect hop."""
    if not is_archive_url(request.url):
        raise HttpRequestError(
            f"refusing to contact {request.url.scheme}://{request.url.host}: "
            "not an HTTPS archive endpoint",
            url=str(request.url),
            reason="redirected",
        )


def validate_proxy(proxy: str | None) -> str | None:
    """Reject an unusable proxy URL up front.

    The message never repeats the value, which may contain credentials.
    """
    if not proxy:
        return None
    try:
        parsed = httpx.Proxy(proxy).url
    except (ValueError, httpx.InvalidURL):
        raise ValueError("invalid proxy URL; expected something like http://host:8080") from None
    if not parsed.host:
        raise ValueError("invalid proxy URL: it has no host")
    if parsed.scheme.startswith("socks") and importlib.util.find_spec("socksio") is None:
        raise ValueError("SOCKS proxies need the 'socksio' package (pip install 'httpx[socks]')")
    return proxy


def validate_user_agent(user_agent: str | None) -> str | None:
    """Reject what cannot be sent as a header, before any request is made."""
    if user_agent and not (user_agent.isascii() and user_agent.isprintable()):
        raise ValueError("the User-Agent may contain printable ASCII characters only")
    return user_agent


class _Attempts:
    """Retry policy for one logical request, shared by both fetch styles."""

    def __init__(
        self,
        url: str,
        config: HttpConfig,
        limiter: RateLimiter | None,
        *,
        retry_slow: bool = True,
    ):
        self._url = url
        self._config = config
        self._limiter = limiter or RateLimiter(0)
        self._retry_slow = retry_slow
        self._attempt = 0
        self._pauses = 0
        self._status: int | None = None
        self._reason: Reason = "interrupted"

    async def start(self) -> None:
        """Claim a rate-limiter slot: a retry is a request like any other."""
        self._refuse_during_outage()
        await self._limiter.wait()
        self._refuse_during_outage()  # another domain may have found out meanwhile

    def _refuse_during_outage(self) -> None:
        outage = self._limiter.outage
        if isinstance(outage, HttpRequestError):
            raise HttpRequestError(
                f"not attempted, the service already failed: {outage}",
                url=self._url,
                status=outage.status,
                reason=outage.reason,
                retry_after=outage.retry_after,
            )

    def accept(self, resp: httpx.Response, body: str = "") -> bool:
        """True when the body is usable, False to retry; raise when neither."""
        self._status = resp.status_code
        if resp.is_success:
            self._limiter.failures = 0
            self._limiter.answered = True
            return True
        self._reason = reason_for_status(resp.status_code, body)
        if resp.status_code >= 500 or resp.status_code in _TRANSIENT_4XX:
            return False
        raise self._error("failed")

    def _error(self, what: str, cause: Exception | None = None) -> HttpRequestError:
        detail = f"status={self._status}" if self._status else "no-status"
        if cause is not None:
            detail += f", {type(cause).__name__}"
        return HttpRequestError(
            f"HTTP request {what} ({detail}): {self._url}",
            url=self._url,
            status=self._status,
            reason=self._reason,
        )

    async def wait_or_raise(self, retry_after: str | None, cause: Exception | None) -> None:
        if cause is not None:
            self._status = None
            self._reason = reason_for_exception(cause)
        limited = self._reason == "rate_limited"
        delay = _retry_delay(retry_after, self._config, self._attempt, limited=limited)

        # Checked before sleeping: waiting for a certain failure buys nothing.
        exhausted = self._attempt >= self._config.retries
        # Each timeout takes a minute. That is worth sitting through in the middle
        # of a long walk, but not for a service that has yet to answer at all.
        silent = self._reason == "too_slow" and not self._limiter.answered
        hopeless = (
            self._reason == "tls"
            or (self._reason == "too_slow" and not self._retry_slow)
            or (silent and self._attempt > 0)
            or (limited and (self._pauses > 0 or delay > MAX_RATE_LIMIT_PAUSE_S))
        )
        if exhausted or hopeless:
            error = self._error("failed after retries" if exhausted else "failed", cause)
            if limited and delay > MAX_RATE_LIMIT_PAUSE_S:
                error.retry_after = delay
            self._note_failure(error)
            raise error from cause

        host = httpx.URL(self._url).host
        log.log(
            logging.WARNING if self._attempt == 0 or self._reason == "too_slow" else logging.INFO,
            "%s: %s%s. Trying again in %.0f s; press Ctrl+C to stop.",
            host,
            advice_for(self._reason, self._url).summary,
            f" (status {self._status})" if self._status else "",
            delay,
        )
        self._attempt += 1
        if limited:
            # The limit is per address: every other domain has to wait as well.
            self._pauses += 1
            self._limiter.pause(delay)
        else:
            await asyncio.sleep(delay)

    def _note_failure(self, error: HttpRequestError) -> None:
        """Spare the service, and the user, the same failure for every domain."""
        self._limiter.failures += 1
        service_wide = self._reason in _SERVICE_WIDE or not self._limiter.answered
        if self._reason == "rate_limited" or (
            service_wide and self._limiter.failures >= _OUTAGE_AFTER
        ):
            self._limiter.outage = error


def _retry_delay(
    retry_after: str | None, config: HttpConfig, attempt: int, *, limited: bool
) -> float:
    # isdecimal alone accepts non-ASCII digits, and an absurdly long number is
    # refused by int() on current Python versions.
    if retry_after and retry_after.isascii() and retry_after.isdecimal() and len(retry_after) < 10:
        asked = float(retry_after)
        return asked if limited else min(asked, config.max_backoff_s)
    return RATE_LIMIT_PAUSE_S if limited else _backoff(config, attempt)


def _timeout(config: HttpConfig) -> httpx.Timeout:
    # Opening a connection is quick or not going to happen; only the answer to
    # an expensive query deserves patience.
    return httpx.Timeout(config.timeout_s, connect=min(config.timeout_s, 15.0))


def _query(params: list[tuple[str, str]] | None) -> httpx.QueryParams | None:
    # httpx accepts a list of pairs, but `list` is invariant, so a
    # list[tuple[str, str]] does not type-check against it. A tuple is
    # covariant and does. QueryParams keeps repeated keys (`filter=` is sent
    # more than once), which a dict would silently collapse.
    return httpx.QueryParams(tuple(params)) if params is not None else None


class _LineSplitter:
    """Cut decoded chunks into lines, splitting on LF only.

    str.splitlines(), and httpx's aiter_lines() with it, also breaks on U+0085,
    U+2028 and others. Those can occur inside an archived URL, where they would
    cut one row in two and let the second half pose as a row of its own.
    """

    def __init__(self) -> None:
        self._tail = ""

    def feed(self, chunk: str) -> list[str]:
        lines = (self._tail + chunk).split("\n")
        self._tail = lines.pop()
        if len(self._tail) > MAX_LINE_CHARS:
            raise HttpRequestError(f"index row longer than {MAX_LINE_CHARS} characters")
        return lines

    def flush(self) -> str:
        """The last line, empty when the body ended with a newline."""
        return self._tail


async def iter_lines(
    client: httpx.AsyncClient,
    url: str,
    *,
    params: list[tuple[str, str]] | None = None,
    config: HttpConfig,
    empty_statuses: set[int] | None = None,
    rate_limiter: RateLimiter | None = None,
) -> AsyncGenerator[str, None]:
    """Yield the response's non-empty lines as they arrive.

    A single CDX block page runs to tens of megabytes, and buffering one costs
    twice its size -- the raw bytes and the decoded text -- before a single URL
    reaches the caller. Streaming keeps that flat and lets results appear while
    the page is still downloading.

    A retry restarts the request from the beginning, since there is no way to
    resume a body mid-flight. Lines already delivered are counted and skipped
    on the way back, so the caller never sees one twice.
    """
    headers = {"User-Agent": config.user_agent or DEFAULT_USER_AGENT}
    query = _query(params)
    delivered = 0
    attempts = _Attempts(url, config, rate_limiter)

    while True:
        await attempts.start()
        retry_after: str | None = None
        cause: Exception | None = None
        try:
            async with client.stream(
                "GET", url, params=query, headers=headers, timeout=_timeout(config)
            ) as resp:
                if empty_statuses and resp.status_code in empty_statuses:
                    return
                if attempts.accept(resp):
                    # Everything up to `delivered` went out before the retry.
                    skip = delivered
                    splitter = _LineSplitter()
                    async for chunk in resp.aiter_text():
                        for raw in splitter.feed(chunk):
                            line = raw.strip()
                            if not line:
                                continue
                            if skip:
                                skip -= 1
                                continue
                            delivered += 1
                            yield line
                    line = splitter.flush().strip()
                    if line and not skip:
                        delivered += 1
                        yield line
                    return
                retry_after = resp.headers.get("Retry-After")
        except (httpx.TransportError, httpx.DecodingError) as exc:
            cause = exc
        # Outside the response context: waiting must not hold a connection.
        await attempts.wait_or_raise(retry_after, cause)


async def get_text(
    client: httpx.AsyncClient,
    url: str,
    *,
    params: list[tuple[str, str]] | None = None,
    config: HttpConfig,
    empty_statuses: set[int] | None = None,
    rate_limiter: RateLimiter | None = None,
    retry_slow: bool = True,
) -> str:
    """Return the whole body. With retry_slow=False a timeout is final at once,
    for callers that know a cheaper way to ask."""
    headers = {"User-Agent": config.user_agent or DEFAULT_USER_AGENT}
    query = _query(params)
    attempts = _Attempts(url, config, rate_limiter, retry_slow=retry_slow)

    while True:
        await attempts.start()
        retry_after: str | None = None
        cause: Exception | None = None
        # TransportError rather than the narrower NetworkError: the CDX API
        # does truncate large chunked responses, and httpx reports that as
        # RemoteProtocolError -- a transient failure worth retrying that is not
        # a NetworkError.
        try:
            resp = await client.get(url, params=query, headers=headers, timeout=_timeout(config))
        except (httpx.TransportError, httpx.DecodingError) as exc:
            cause = exc
        else:
            if empty_statuses and resp.status_code in empty_statuses:
                return ""
            if attempts.accept(resp, resp.text):
                return resp.text
            retry_after = resp.headers.get("Retry-After")
        await attempts.wait_or_raise(retry_after, cause)
