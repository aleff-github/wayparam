# SPDX-License-Identifier: GPL-3.0-only

"""Archive data is untrusted: anyone can get a URL of their choosing archived."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import threading
import time

import httpx
import pytest

from wayparam import analysis, cli, core
from wayparam.config import RunConfig
from wayparam.filters import FilterOptions, filter_and_canonicalize
from wayparam.http import (
    MAX_LINE_CHARS,
    HttpConfig,
    HttpRequestError,
    get_text,
    is_archive_url,
    iter_lines,
    validate_proxy,
)
from wayparam.io import normalize_domain
from wayparam.normalize import NormalizeOptions, canonicalize_url, query_names
from wayparam.providers.base import SourceRecord
from wayparam.providers.commoncrawl import CommonCrawlOptions, CommonCrawlProvider
from wayparam.ratelimit import RateLimiter
from wayparam.textsafe import escape_controls, escape_json_controls
from wayparam.wayback import CaptureRecord, CdxOptions, iter_captures, iter_original_urls

CDX = "https://web.archive.org/cdx/search/cdx"
FAST = HttpConfig(retries=2, backoff_base_s=0.0, max_backoff_s=0.0)


def _with_client(handler, use, **kwargs):
    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler), **kwargs) as client:
            return await use(client)

    return asyncio.run(go())


async def _collect(rows):
    return [row async for row in rows]


# ---- control characters ---------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "escaped"),
    [
        ("\x1b[2J", "%1B[2J"),
        ("\x9b2J", "%C2%9B2J"),
        ("a\tb\nc", "a%09b%0Ac"),
        ("a\u2028b", "a%E2%80%A8b"),
        ("\u202egpj.exe", "%E2%80%AEgpj.exe"),
        ("\ud800", "%ED%A0%80"),
        ("caffè/日本 ok", "caffè/日本 ok"),
    ],
)
def test_control_characters_are_percent_encoded(raw, escaped):
    assert escape_controls(raw) == escaped


def test_json_controls_are_escaped_losslessly():
    record = {"p": "\x1b\x9b\u2028\u202e日本"}
    line = escape_json_controls(json.dumps(record, ensure_ascii=False))
    assert line.isprintable()
    assert "日本" in line
    assert json.loads(line) == record


@pytest.mark.parametrize("char", ["\x1b", "\x07", "\x7f", "\x9b", "\x85", "\u2028", "\ud800"])
def test_a_canonical_url_never_contains_control_characters(char):
    raw = f"https://example.com/a{char}b?x{char}=1"
    out = filter_and_canonicalize(raw, FilterOptions(set()), NormalizeOptions())
    assert out is not None and out.isprintable()
    assert out == canonicalize_url(raw, NormalizeOptions())
    core.fingerprint(out)  # a lone surrogate used to abort the whole domain here


def test_a_parameter_name_cannot_forge_fields_or_rows():
    url = "https://example.com/?%1b]0;pwn%07=1&x%0aFAKE%0999=2"
    history = analysis.DomainHistory("example.com")
    history.add(url, CaptureRecord(url, "20200101000000"))
    records = analysis.records_for(history, "params")
    assert {r["parameter"] for r in records} == {"\x1b]0;pwn\x07", "x\nFAKE\t99"}
    for record in records:
        line = analysis.format_record(record, "txt")
        assert line.count("\t") == 4
        assert line.replace("\t", "").isprintable()
        assert json.loads(analysis.format_record(record, "jsonl")) == record


def test_a_unicode_line_separator_does_not_split_an_archived_row():
    row = "https://example.com/a\u2028https://forged.example/?x=1"

    def handler(request):
        return httpx.Response(200, content=(row + "\r\n").encode())

    assert _with_client(handler, lambda c: _collect(iter_lines(c, CDX, config=FAST))) == [row]
    for pagination in ("auto", "blocks", "resume"):
        opt = CdxOptions(pagination=pagination)

        def paged(request):
            if "showNumPages" in request.url.params:
                return httpx.Response(200, text="1")
            return handler(request)

        rows = _with_client(
            paged,
            lambda c, opt=opt: _collect(
                iter_original_urls(
                    "example.com", client=c, http_config=FAST, rate_limiter=None, opt=opt
                )
            ),
        )
        assert rows == [row]


def test_diagnostics_do_not_repeat_raw_escapes():
    def handler(request):
        return httpx.Response(200, text="bad\x1b[31mrow\n20200101000000 200 a/b https://e.com/\n")

    with pytest.raises(ValueError, match="Malformed") as exc:
        _with_client(
            handler,
            lambda c: _collect(
                iter_captures(
                    "e.com",
                    client=c,
                    http_config=FAST,
                    rate_limiter=None,
                    opt=CdxOptions(metadata=True),
                )
            ),
        )
    assert str(exc.value).isprintable()


@pytest.mark.parametrize("value", ["foo bar", "ex\x1bample.com", "a\u2028b.com"])
def test_hosts_with_blanks_or_controls_are_rejected(value):
    assert normalize_domain(value) is None


def test_an_inline_comment_after_a_host_is_ignored():
    assert normalize_domain("example.com  # staging") == "example.com"


# ---- resource limits ------------------------------------------------------


def test_cooccurrence_skips_endpoints_with_absurdly_many_parameters(caplog):
    def url(n):
        return "https://example.com/?" + "&".join(f"p{i}=1" for i in range(n))

    history = analysis.DomainHistory("example.com")
    history.add(url(3), CaptureRecord(url(3), "20200101000000"))
    history.add(url(5000), CaptureRecord(url(5000), "20200101000000"))
    with caplog.at_level("WARNING", logger="wayparam"):
        assert len(history.cooccurrence()) == 3
    assert "left out of the co-occurrence analysis" in caplog.text


def test_cooccurrence_bounds_the_total_number_of_pairs(monkeypatch, caplog):
    """Many crafted URLs, each within the per-URL limit, must not add up."""
    monkeypatch.setattr(analysis, "MAX_PAIRS", 10)
    history = analysis.DomainHistory("example.com")
    for u in range(20):
        url = "https://example.com/?" + "&".join(f"p{u}_{i}=1" for i in range(3))
        history.add(url, CaptureRecord(url, "20200101000000"))
    first = "https://example.com/other?p0_0=1&p0_1=1"
    history.add(first, CaptureRecord(first, "20200101000000"))
    with caplog.at_level("WARNING", logger="wayparam"):
        records = history.cooccurrence()
    assert len(records) == 10
    assert records[0]["unique_urls"] == 2  # known pairs keep counting
    assert "covers the first ones only" in caplog.text


def test_domains_are_pulled_by_a_bounded_number_of_tasks():
    seen = []

    async def worker(domain):
        seen.append(len(asyncio.all_tasks()))
        await asyncio.sleep(0)
        if domain == "3":
            raise ValueError("boom")
        return domain * 2

    domains = [str(i) for i in range(50)]
    out = asyncio.run(core.for_each_domain(RunConfig(domains=domains, concurrency=4), worker))
    assert [d for d, _ in out] == domains
    assert isinstance(out[3][1], ValueError) and out[4][1] == "44"
    assert max(seen) <= 5


def test_a_huge_retry_count_does_not_overflow_the_backoff():
    from wayparam.http import _backoff

    assert 0 <= _backoff(HttpConfig(), 5000) <= HttpConfig().max_backoff_s


def test_an_endless_line_is_refused():
    calls = []

    async def body():
        for _ in range(100):
            yield b"a" * (MAX_LINE_CHARS // 8)

    def handler(request):
        calls.append(1)
        return httpx.Response(200, content=body())

    with pytest.raises(HttpRequestError, match="longer than"):
        _with_client(handler, lambda c: _collect(iter_lines(c, CDX, config=FAST)))
    assert len(calls) == 1


# ---- outbound requests ----------------------------------------------------


@pytest.mark.parametrize(
    ("url", "ok"),
    [
        (CDX, True),
        ("https://index.commoncrawl.org/x", True),
        ("https://archive.org/", True),
        ("http://web.archive.org/", False),
        ("https://evilarchive.org/", False),
        ("https://archive.org.evil.example/", False),
        ("https://archive.org@evil.example/", False),
        ("http://169.254.169.254/latest/", False),
    ],
)
def test_only_https_archive_hosts_are_trusted(url, ok):
    assert is_archive_url(url) is ok


@pytest.mark.parametrize("fetch", ["text", "lines"])
def test_a_redirect_out_of_the_archive_is_not_followed(monkeypatch, fetch):
    hosts = []

    def handler(request):
        hosts.append(request.url.host)
        if request.url.path == "/moved":
            return httpx.Response(200, text="ok")
        target = request.url.params["to"]
        return httpx.Response(302, headers={"Location": target})

    async def use(client, target):
        params = [("to", target)]
        if fetch == "text":
            return await get_text(client, CDX, params=params, config=FAST)
        return "".join(await _collect(iter_lines(client, CDX, params=params, config=FAST)))

    real = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw)
    )

    async def through_a_run(target):
        async with core.open_client(RunConfig(domains=[])) as client:
            return await use(client, target)

    assert asyncio.run(through_a_run("https://archive.org/moved")) == "ok"
    hosts.clear()
    with pytest.raises(HttpRequestError, match="refusing to contact"):
        asyncio.run(through_a_run("http://169.254.169.254/moved"))
    assert hosts == ["web.archive.org"]


def test_a_user_agent_that_cannot_be_a_header_is_a_usage_error(capsys):
    for bad in ("caffè/1.0", "a\nX-Evil: 1"):
        with pytest.raises(SystemExit):
            cli.main(["-d", "example.com", "--user-agent", bad])
        assert "User-Agent" in capsys.readouterr().err


def test_common_crawl_cannot_advertise_a_foreign_endpoint():
    def handler(request):
        assert request.url.host == "index.commoncrawl.org"
        return httpx.Response(200, json=[{"id": "X", "cdx-api": "http://10.0.0.1/x"}])

    provider = CommonCrawlProvider(
        options=CommonCrawlOptions(rps=0), query=CdxOptions(), http=HttpConfig()
    )
    with pytest.raises(RuntimeError, match="outside its own domain"):
        _with_client(handler, lambda c: _collect(provider.iter_urls("example.com", client=c)))


@pytest.mark.parametrize("fetch", ["text", "lines"])
@pytest.mark.parametrize(("status", "requests"), [(400, 1), (403, 1), (404, 1), (408, 2), (500, 3)])
def test_only_transient_statuses_are_retried(fetch, status, requests):
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(status)

    async def use(client):
        if fetch == "text":
            return await get_text(client, CDX, config=FAST)
        return await _collect(iter_lines(client, CDX, config=FAST))

    with pytest.raises(HttpRequestError, match=f"status={status}"):
        _with_client(handler, use)
    assert len(calls) == requests


@pytest.mark.parametrize("fetch", ["text", "lines"])
def test_retries_go_through_the_rate_limiter(fetch):
    class Counting(RateLimiter):
        slots = 0

        async def wait(self):
            self.slots += 1

    limiter = Counting(1)

    async def use(client):
        if fetch == "text":
            return await get_text(client, CDX, config=FAST, rate_limiter=limiter)
        return await _collect(iter_lines(client, CDX, config=FAST, rate_limiter=limiter))

    with pytest.raises(HttpRequestError):
        _with_client(lambda r: httpx.Response(503), use)
    assert limiter.slots == 3


@pytest.mark.parametrize("header", ["²", "9" * 5000, "Wed, 21 Oct 2015 07:28:00 GMT", "-1"])
def test_an_unusable_retry_after_falls_back_to_the_backoff(header):
    replies = [
        httpx.Response(503, headers=[(b"Retry-After", header.encode("latin-1"))]),
        httpx.Response(200, text="ok"),
    ]
    text = _with_client(lambda r: replies.pop(0), lambda c: get_text(c, CDX, config=FAST))
    assert text == "ok"


@pytest.mark.parametrize("mode", [[], ["--history"]])
def test_redirected_output_is_utf8_whatever_the_locale(mode):
    code = (
        "import httpx, sys\n"
        "real = httpx.AsyncClient\n"
        "def answer(r):\n"
        "    meta = '20200101000000 200 a/b ' if 'timestamp' in r.url.params['fl'] else ''\n"
        "    return httpx.Response(200, text=meta + 'https://e.com/日本?a=1\\n')\n"
        "httpx.AsyncClient = lambda **k: real(transport=httpx.MockTransport(answer), **k)\n"
        "from wayparam.cli import main\n"
        "sys.exit(main())\n"
    )
    argv = [sys.executable, "-c", code, "-d", "e.com", "--stdout", "--no-files", *mode]
    env = {**os.environ, "PYTHONIOENCODING": "cp1252", "PYTHONUTF8": "0"}
    done = subprocess.run(argv, env=env, capture_output=True, timeout=60)
    assert done.returncode == 0, done.stderr
    assert "https://e.com/日本?a=FUZZ".encode() in done.stdout


# ---- CLI errors -----------------------------------------------------------


@pytest.mark.parametrize("proxy", ["user:s3cret@host:1", "foo://user:s3cret@host:1", "http://"])
def test_a_bad_proxy_is_a_usage_error_that_hides_credentials(proxy, capsys):
    with pytest.raises(ValueError, match="invalid proxy URL"):
        validate_proxy(proxy)
    with pytest.raises(SystemExit) as exc:
        cli.main(["-d", "example.com", "--proxy", proxy])
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert "invalid proxy URL" in err
    assert "s3cret" not in err


def test_an_unwritable_outdir_is_reported_without_a_traceback(tmp_path, caplog):
    blocker = tmp_path / "file"
    blocker.write_text("")
    assert cli.main(["-d", "example.com", "-o", str(blocker)]) == 2
    assert "cannot write the results" in caplog.text


# ---- cancellation ---------------------------------------------------------


@pytest.mark.parametrize("kind", ["urls", "history"])
def test_a_closed_consumer_cancels_the_other_domains(kind, monkeypatch):
    """One closed pipe ends the run now, not once every domain has finished."""
    cancelled = []

    async def rows(domain):
        if domain == "slow.example":
            try:
                await asyncio.sleep(60)
            finally:
                cancelled.append(domain)
        yield "https://a.example/?x=1"

    class Provider:
        name = "wayback"

        async def iter_urls(self, domain, *, client, walk=None):
            async for url in rows(domain):
                yield SourceRecord(original=url, source="wayback")

    async def captures(domain, **_kw):
        async for url in rows(domain):
            yield CaptureRecord(url, "20200101000000")

    def gone(*_args):
        raise BrokenPipeError

    cfg = RunConfig(domains=["slow.example", "fast.example"], write_files=False)
    if kind == "urls":
        monkeypatch.setattr(core, "build_providers", lambda _cfg: [Provider()])
        work = core.run(cfg, on_record=gone)
    else:
        monkeypatch.setattr(analysis, "iter_captures", captures)
        monkeypatch.setattr(analysis, "_PROGRESS_EVERY", 1)
        work = analysis.run_history(cfg, on_progress=gone)

    started = time.monotonic()
    with pytest.raises(BrokenPipeError):
        asyncio.run(work)
    assert time.monotonic() - started < 10
    assert cancelled == ["slow.example"]


# ---- web UI ---------------------------------------------------------------


@pytest.fixture
def gui():
    from wayparam.gui.server import serve

    httpd, token = serve("127.0.0.1", 0)
    yield httpd, httpd.server_address[1], token
    httpd.shutdown()
    httpd.server_close()


def _raw_get(port, target):
    import socket

    with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
        head = f"GET {target} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\n\r\n"
        sock.sendall(head.encode())
        data = b""
        while chunk := sock.recv(65536):
            data += chunk
    return data.decode()


@pytest.mark.parametrize(
    ("target", "status"),
    [("/?t=%C3%A9", 403), ("http://[/?t=x", 400), ("/launch?c=%C3%A9", 403), ("/launch", 403)],
)
def test_malformed_requests_are_answered(gui, target, status):
    _, port, _ = gui
    assert _raw_get(port, target).startswith(f"HTTP/1.1 {status} ")


def test_the_launch_link_works_once_and_does_not_contain_the_token(gui, monkeypatch):
    from wayparam.gui import server

    monkeypatch.setattr(server, "peer_is_trusted", lambda *_: True)
    httpd, port, token = gui
    path = httpd.new_launch_path()
    assert token not in path
    first = _raw_get(port, path)
    assert first.startswith("HTTP/1.1 303 ")
    assert f"Location: /?t={token}\r\n" in first
    second = _raw_get(port, path)
    assert second.startswith("HTTP/1.1 403 ")
    assert token not in second


def test_the_launch_link_expires(gui, monkeypatch):
    from wayparam.gui import server

    httpd, port, _ = gui
    monkeypatch.setattr(server, "peer_is_trusted", lambda *_: True)
    monkeypatch.setattr(server, "_LAUNCH_TTL_S", -1.0)
    assert _raw_get(port, httpd.new_launch_path()).startswith("HTTP/1.1 403 ")


def test_the_page_allows_only_its_own_script(gui):
    import base64
    import hashlib

    _, port, token = gui
    head, _, body = _raw_get(port, f"/?t={token}").partition("\r\n\r\n")
    script = body.split("<script>")[1].split("</script>")[0]
    digest = base64.b64encode(hashlib.sha256(script.encode()).digest()).decode()
    assert f"script-src 'sha256-{digest}';" in head
    assert "Referrer-Policy: no-referrer" in head
    # An inline handler would be silently blocked by that policy.
    assert body.count("<script") == 1


@pytest.mark.parametrize("target", ["run", "run_history", "run_source_summary"])
def test_closing_the_page_cancels_a_run_that_is_not_writing(gui, monkeypatch, target):
    import http.client

    from wayparam.gui import server

    _, port, token = gui
    started, cancelled = threading.Event(), threading.Event()

    async def silent(_cfg, **_kw):
        started.set()
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    monkeypatch.setattr(server, target, silent)
    monkeypatch.setattr(server, "_DISCONNECT_POLL_S", 0.05)
    body = {"domains": "example.com"}
    if target == "run_history":
        body["analysis"] = "summary"
    elif target == "run_source_summary":
        body.update(source="wayback,commoncrawl", source_summary=True)
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    conn.request("POST", "/api/run", json.dumps(body), {"X-Wayparam-Token": token})
    response = conn.getresponse()
    assert started.wait(5)
    assert not cancelled.wait(0.3)  # an open connection must not be cancelled
    response.close()
    conn.close()
    assert cancelled.wait(5)


def test_a_bad_proxy_is_refused_by_the_web_ui():
    from wayparam.gui.server import Rejected, config_from_request

    with pytest.raises(Rejected, match="invalid proxy URL") as exc:
        config_from_request({"domains": "example.com", "proxy": "user:s3cret@h:1"})
    assert "s3cret" not in exc.value.message


# ---- equivalence with urllib ----------------------------------------------


@pytest.mark.parametrize(
    "query",
    [
        "",
        "a",
        "a=",
        "=b",
        "a=1&a=2&&b",
        "a+b=1&c%20d=2",
        "%zz=1&%E0%A4=2",
        "é=1&%C3%A9=2",
        "a=b=c;d=e",
    ],
)
def test_query_names_matches_parse_qsl(query):
    from urllib.parse import parse_qsl

    assert query_names(query) == {k for k, _ in parse_qsl(query, keep_blank_values=True)}


def test_closing_the_page_does_not_lose_the_report_files(gui, monkeypatch, tmp_path):
    import http.client

    from wayparam.core import DomainStats
    from wayparam.gui import server

    _, port, token = gui
    started, release = threading.Event(), threading.Event()

    async def slow_history(cfg, **_kw):
        started.set()
        while not release.is_set():
            await asyncio.sleep(0.01)
        result = analysis.HistoryRunResult()
        for domain in cfg.domains:
            result.analyses[domain] = analysis.DomainHistory(domain)
            result.stats.append(DomainStats(domain, 0, 0))
        return result

    monkeypatch.setattr(server, "run_history", slow_history)
    monkeypatch.setattr(server, "_DISCONNECT_POLL_S", 0.01)
    body = {"domains": "a.example,b.example", "analysis": "summary", "outdir": str(tmp_path)}
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    conn.request("POST", "/api/run", json.dumps(body), {"X-Wayparam-Token": token})
    response = conn.getresponse()
    assert started.wait(5)
    response.close()
    conn.close()
    time.sleep(0.2)
    release.set()
    expected = ["a.example.summary.txt", "b.example.summary.txt"]
    deadline = time.monotonic() + 5
    while sorted(p.name for p in tmp_path.iterdir()) != expected:
        assert time.monotonic() < deadline
        time.sleep(0.02)
