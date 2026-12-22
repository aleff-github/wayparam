# SPDX-License-Identifier: GPL-3.0-only

"""Behaviour towards an archive that is busy, offline or asks to slow down.

`Archive` enforces the documented policy of the Wayback CDX API on a simulated
clock: about 30 requests per minute, 429 beyond that, and an hour behind the
firewall for clients that ignore 429s for more than a minute.
"""

from __future__ import annotations

import asyncio
import heapq
import itertools
import re
import socket
import ssl
from typing import get_args

import httpx
import pytest

from wayparam import analysis, cli, core, diagnostics, ratelimit
from wayparam.config import RunConfig
from wayparam.diagnostics import HttpRequestError, explain, explanations
from wayparam.http import HttpConfig, get_text
from wayparam.ratelimit import RateLimiter
from wayparam.wayback import CdxOptions

CDX = "https://web.archive.org/cdx/search/cdx"
_real_client = httpx.AsyncClient


class Clock:
    """Advances only when every task is asleep, to the earliest wake-up."""

    def __init__(self):
        self.now = 1000.0
        self._sleepers = []
        self._order = itertools.count()
        self._real_sleep = asyncio.sleep

    async def sleep(self, seconds):
        if seconds <= 0:
            await self._real_sleep(0)
            return
        # The counter keeps simultaneous wake-ups in order and never compares equal.
        entry = (self.now + seconds, next(self._order))
        heapq.heappush(self._sleepers, entry)
        try:
            while True:
                for _ in range(50):  # let everybody else run first
                    await self._real_sleep(0)
                if self._sleepers[0] == entry:
                    self.now = max(self.now, entry[0])
                    return
        finally:  # also when cancelled: a forgotten entry would stop the clock
            self._sleepers.remove(entry)
            heapq.heapify(self._sleepers)


@pytest.fixture
def clock(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(ratelimit.time, "monotonic", lambda: clock.now)
    monkeypatch.setattr(ratelimit.asyncio, "sleep", clock.sleep)
    return clock


class Archive:
    def __init__(self, clock, monkeypatch, *, per_minute=30):
        self.clock, self.per_minute = clock, per_minute
        self.times, self.statuses = [], []
        self.first_ignored = None
        self.blocked = False
        monkeypatch.setattr(
            httpx,
            "AsyncClient",
            lambda **kw: _real_client(transport=httpx.MockTransport(self.answer), **kw),
        )

    def answer(self, request):
        now = self.clock.now
        if self.blocked:
            raise httpx.ConnectTimeout("cut", request=request)
        self.times.append(now)
        recent = [t for t in self.times if t > now - 60]
        if len(recent) <= self.per_minute:
            self.first_ignored = None
            response = self.content(request)
        else:
            self.first_ignored = self.first_ignored or now
            self.blocked = now - self.first_ignored > 60
            response = httpx.Response(429)
        self.statuses.append(response.status_code)
        return response

    def content(self, request):
        host = request.url.params["url"]
        meta = "20200101000000 200 text/html " if "timestamp" in request.url.params["fl"] else ""
        return httpx.Response(200, text=f"{meta}https://{host}/?a=1\n")


def _cfg(n, **kw):
    return RunConfig(domains=[f"h{i}.example" for i in range(n)], write_files=False, **kw)


@pytest.mark.parametrize("engine", [core.run, analysis.run_history])
def test_the_defaults_respect_the_wayback_limit(clock, monkeypatch, engine):
    archive = Archive(clock, monkeypatch)
    result = asyncio.run(engine(_cfg(80)))
    assert result.ok
    assert set(archive.statuses) == {200}
    busiest = max(sum(t <= u < t + 60 for u in archive.times) for t in archive.times)
    assert busiest <= 25  # 80% of the limit, as the Archive asks


def test_simultaneous_runs_share_the_limit(clock, monkeypatch):
    """The Archive counts per address, and the web UI may run several at once."""
    archive = Archive(clock, monkeypatch)

    async def both():
        return await asyncio.gather(core.run(_cfg(40)), core.run(_cfg(40)))

    assert all(r.ok for r in asyncio.run(both()))
    assert set(archive.statuses) == {200}


def test_the_simulated_archive_does_punish_a_client_without_limits(clock, monkeypatch):
    """Positive control: without it, the tests above could not fail."""
    archive = Archive(clock, monkeypatch)
    asyncio.run(core.run(_cfg(80, rps=0)))
    assert 429 in archive.statuses


def test_insisting_after_a_429_stops_before_the_firewall_block(clock, monkeypatch, caplog):
    """Somebody else on the same address uses up the allowance."""
    archive = Archive(clock, monkeypatch, per_minute=0)
    result = asyncio.run(core.run(_cfg(50)))
    assert not archive.blocked
    assert len(archive.times) <= 12  # not 50 domains times 5 attempts
    # Every request already under way when the first 429 came had to wait.
    assert not [t for t in archive.times if 1015 < t < 1060]
    assert len(result.errors) == 50
    assert len(explanations(result.errors)) == 1
    assert "too many requests" in explanations(result.errors)[0]


def test_an_offline_archive_is_not_asked_for_every_domain(clock, monkeypatch):
    archive = Archive(clock, monkeypatch)
    monkeypatch.setattr(archive, "content", lambda _r: httpx.Response(503))
    result = asyncio.run(core.run(_cfg(200)))
    assert len(result.errors) == 200
    assert len(archive.times) < 50
    assert "You are not blocked" in explanations(result.errors)[0]


def test_one_success_clears_the_suspicion_of_an_outage(clock, monkeypatch):
    archive = Archive(clock, monkeypatch)
    good = archive.content

    def flaky(request):
        n = int(request.url.params["url"][1:].partition(".")[0])
        return good(request) if n % 3 == 0 else httpx.Response(503)

    monkeypatch.setattr(archive, "content", flaky)
    cfg = _cfg(12, concurrency=1, http=HttpConfig(retries=0))
    result = asyncio.run(core.run(cfg))
    assert len(result.errors) == 8
    assert not any("not attempted" in str(e) for _, e in result.errors)


@pytest.mark.parametrize(
    ("header", "waits", "ok"), [("7", 7, True), ("120", 120, True), ("3600", 0, False)]
)
def test_retry_after_is_honoured_or_reported_but_never_shortened(clock, header, waits, ok):
    replies = [
        httpx.Response(429, headers={"Retry-After": header}),
        httpx.Response(200, text="fine"),
    ]

    async def go():
        transport = httpx.MockTransport(lambda _r: replies.pop(0))
        async with _real_client(transport=transport) as client:
            return await get_text(client, CDX, config=HttpConfig(), rate_limiter=RateLimiter(0.4))

    started = clock.now
    if ok:
        assert asyncio.run(go()) == "fine"
    else:
        with pytest.raises(HttpRequestError) as exc:
            asyncio.run(go())
        assert exc.value.reason == "rate_limited"
    assert clock.now - started == pytest.approx(waits, abs=0.01)


def test_a_429_after_another_error_still_gets_its_pause(clock):
    replies = [httpx.Response(503), httpx.Response(429), httpx.Response(200, text="fine")]

    async def go():
        transport = httpx.MockTransport(lambda _r: replies.pop(0))
        async with _real_client(transport=transport) as client:
            return await get_text(client, CDX, config=HttpConfig())

    started = clock.now
    assert asyncio.run(go()) == "fine"
    assert clock.now - started >= 60


@pytest.mark.parametrize("failure", [504, httpx.ReadTimeout("slow")])
def test_a_query_too_slow_for_one_page_is_read_in_blocks(clock, monkeypatch, failure):
    archive = Archive(clock, monkeypatch)
    asked = []

    def content(request):
        q = request.url.params
        asked.append("count" if "showNumPages" in q else "page" if "page" in q else "probe")
        if asked[-1] == "count":
            return httpx.Response(200, text="2")
        if asked[-1] == "page":
            return httpx.Response(200, text=f"https://e.example/?p{q['page']}=1\n")
        if isinstance(failure, int):
            return httpx.Response(failure)
        raise failure

    monkeypatch.setattr(archive, "content", content)
    urls = []
    result = asyncio.run(core.run(_cfg(1), on_record=lambda r: urls.append(r.url)))
    assert result.ok
    assert asked == ["probe", "count", "page", "page"]  # the slow query is not repeated
    assert urls == ["https://e.example/?p0=FUZZ", "https://e.example/?p1=FUZZ"]


def test_a_silent_service_is_not_waited_for_five_times(clock, monkeypatch, caplog):
    """Every timeout costs a minute, and the user is watching."""
    archive = Archive(clock, monkeypatch)
    monkeypatch.setattr(archive, "content", lambda _r: httpx.Response(504))
    result = asyncio.run(core.run(_cfg(1)))
    assert not result.ok
    assert len(archive.times) == 3  # the probe, then the page count twice
    assert "smaller pieces" in caplog.text and "Trying again" in caplog.text

    result = asyncio.run(core.run(_cfg(100)))
    assert len(archive.times) < 40


def test_a_timeout_during_a_walk_gets_every_retry(clock, monkeypatch):
    archive = Archive(clock, monkeypatch)
    pages = [504, 504, 504, 504, 200]

    def content(request):
        if "showNumPages" in request.url.params:
            return httpx.Response(200, text="1")
        return httpx.Response(pages.pop(0), text="https://e.example/?a=1\n")

    monkeypatch.setattr(archive, "content", content)
    result = asyncio.run(core.run(_cfg(1, cdx=CdxOptions(pagination="blocks"))))
    assert result.ok and result.stats[0].kept == 1


def test_retries_are_spread_over_more_than_one_moment_of_overload():
    from wayparam.http import _backoff

    config = HttpConfig()
    least = [min(_backoff(config, attempt) for _ in range(200)) for attempt in range(4)]
    assert least[0] >= 2 and sum(least) >= 30
    assert _backoff(config, 50) <= config.max_backoff_s


def test_block_size_stays_within_what_the_archive_recommends():
    assert CdxOptions().block_size <= 9


def test_giving_up_waits_for_the_gateway_to_answer_first():
    assert HttpConfig().timeout_s > 60


# ---- explanations ---------------------------------------------------------


def _chained(outer, inner):
    outer.__cause__ = inner
    return outer


@pytest.mark.parametrize(
    ("failure", "reason", "expected"),
    [
        (429, "rate_limited", "30 index requests"),
        (503, "overloaded", "You are not blocked"),
        (504, "too_slow", "--from and --to"),
        (httpx.ReadTimeout("x"), "too_slow", "--from and --to"),
        (httpx.ConnectTimeout("x"), "unreachable", "blocked at its firewall"),
        (httpx.ConnectError("refused"), "unreachable", "blocked at its firewall"),
        (_chained(httpx.ConnectError("x"), socket.gaierror(-2, "x")), "dns", "DNS"),
        (_chained(httpx.ConnectError("x"), ssl.SSLError("x")), "tls", "certificate"),
        (httpx.ProxyError("407"), "proxy", "--proxy or HTTPS_PROXY"),
        (httpx.RemoteProtocolError("cut"), "interrupted", "cut"),
        (403, "refused", "info@archive.org"),
        ((403, "org.x.AdministrativeAccessControlException: Blocked"), "excluded", "excluded"),
        (400, "rejected", "--filter"),
    ],
)
def test_every_failure_gets_its_own_explanation(clock, failure, reason, expected):
    def answer(_request):
        if isinstance(failure, Exception):
            raise failure
        status, body = failure if isinstance(failure, tuple) else (failure, "")
        return httpx.Response(status, text=body)

    async def go():
        async with _real_client(transport=httpx.MockTransport(answer)) as client:
            await get_text(client, CDX, config=HttpConfig(retries=1))

    with pytest.raises(HttpRequestError) as exc:
        asyncio.run(go())
    assert exc.value.reason == reason
    assert expected in (explain(exc.value) or "")


def test_common_crawl_has_its_own_advice():
    url = "https://index.commoncrawl.org/x"
    error = HttpRequestError("x", url=url, status=403, reason="refused")
    assert "24 hours" in (explain(error) or "")
    assert "Wayback" not in (explain(error) or "")


def test_an_unrelated_error_is_not_explained():
    assert explain(ValueError("Malformed row")) is None
    assert explanations([("a", ValueError("x"))]) == []


def test_the_cli_prints_each_explanation_once(clock, monkeypatch, capsys, tmp_path):
    archive = Archive(clock, monkeypatch)
    monkeypatch.setattr(archive, "content", lambda _r: httpx.Response(503))
    listing = tmp_path / "domains"
    listing.write_text("a.example\nb.example\nc.example\n")
    assert cli.main(["-l", str(listing), "--stdout", "--no-files", "--retries", "0"]) == 2
    assert capsys.readouterr().err.count("What you can do") == 1


@pytest.mark.parametrize(("rps", "warned"), [("0.4", 0), ("0.5", 0), ("2", 1), ("0", 1)])
def test_an_unsafe_rate_is_pointed_out(clock, monkeypatch, caplog, rps, warned):
    Archive(clock, monkeypatch)
    with caplog.at_level("WARNING", logger="wayparam"):
        assert cli.main(["-d", "a.example", "--stdout", "--no-files", "--rps", rps]) == 0
    assert caplog.text.count("30 requests per minute") == warned


def test_the_documented_rate_is_the_default():
    assert RunConfig(domains=[]).rps == diagnostics.WAYBACK_DEFAULT_RPS
    assert cli.build_arg_parser().parse_args(["-d", "x"]).rps == diagnostics.WAYBACK_DEFAULT_RPS


def test_the_wait_the_archive_asked_for_is_reported(clock):
    async def go():
        answer = httpx.MockTransport(
            lambda _r: httpx.Response(429, headers={"Retry-After": "3600"})
        )
        async with _real_client(transport=answer) as client:
            await get_text(client, CDX, config=HttpConfig())

    with pytest.raises(HttpRequestError) as exc:
        asyncio.run(go())
    text = explain(exc.value) or ""
    assert "Wait 60 minutes" in text
    assert "a few minutes" not in text


def test_every_reason_has_advice_that_fits_a_terminal():
    for reason in get_args(diagnostics.Reason):
        for url in (CDX, "https://index.commoncrawl.org/x"):
            text = explain(HttpRequestError("x", url=url, status=503, reason=reason)) or ""
            assert "What you can do:\n  - " in text
            assert max(map(len, text.splitlines())) <= 80


def test_advice_only_names_options_that_exist():
    known = cli.build_arg_parser()._option_string_actions
    for table in (diagnostics._WAYBACK, diagnostics._COMMON_CRAWL, diagnostics._ANY):
        for advice in table.values():
            for option in re.findall(r"--[a-z-]+", " ".join((advice.why, *advice.steps))):
                assert option in known


def test_the_cli_names_the_domains_to_run_again(clock, monkeypatch, capsys, tmp_path):
    archive = Archive(clock, monkeypatch)
    monkeypatch.setattr(archive, "content", lambda _r: httpx.Response(503))
    listing = tmp_path / "domains"
    listing.write_text("\n".join(f"h{i}.example" for i in range(12)))
    cli.main(["-l", str(listing), "--stdout", "--no-files", "--retries", "0"])
    assert "incomplete for: h0.example, " in (err := capsys.readouterr().err)
    assert "and 2 more" in err
