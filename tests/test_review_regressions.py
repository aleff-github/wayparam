"""Independent contracts and resource ownership regressions found during PR34 review."""

from __future__ import annotations

import asyncio
import io
import json
from dataclasses import dataclass

import httpx
import pytest

from wayparam import wayback
from wayparam.http import HttpConfig
from wayparam.output import UrlRecord, print_record_stdout, write_record


@dataclass(frozen=True)
class ExtendedRecord(UrlRecord):
    evidence: str = "archive"


def test_public_record_writers_preserve_dataclass_subclass_fields(capsys):
    record = ExtendedRecord("example.com", "https://example.com/?q=café")
    expected = {
        "domain": "example.com",
        "url": "https://example.com/?q=café",
        "source": "wayback",
        "fetched_at": None,
        "evidence": "archive",
    }
    file = io.StringIO()
    write_record(file, record, "jsonl")
    print_record_stdout(record, "jsonl")
    assert json.loads(file.getvalue()) == expected
    assert capsys.readouterr().out == file.getvalue()


@pytest.mark.parametrize("metadata", [False, True])
@pytest.mark.parametrize("stop", ["close", "cancel", "malformed"])
def test_public_block_iterator_closes_http_response_before_client(metadata, stop):
    if stop == "malformed" and not metadata:
        pytest.skip("URL-only rows have no metadata parser")

    async def run():
        closed = []
        waiting = asyncio.Event()

        class Body(httpx.AsyncByteStream):
            async def __aiter__(self):
                if stop == "malformed":
                    yield b"invalid metadata\n"
                else:
                    prefix = b"20200101000000 200 text/html " if metadata else b""
                    yield prefix + b"https://example.com/?a=1\n"
                    waiting.set()
                    await asyncio.Event().wait()

            async def aclose(self):
                closed.append(True)

        def handler(request):
            if "showNumPages" in request.url.params:
                return httpx.Response(200, text="1")
            return httpx.Response(200, stream=Body())

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            factory = wayback.iter_captures if metadata else wayback.iter_original_urls
            stream = factory(
                "example.com",
                client=client,
                http_config=HttpConfig(retries=0),
                rate_limiter=None,
                opt=wayback.CdxOptions(pagination="blocks", metadata=metadata),
            )
            if stop == "malformed":
                with pytest.raises(ValueError, match="Malformed"):
                    await stream.__anext__()
            else:
                await stream.__anext__()
                if stop == "cancel":
                    task = asyncio.create_task(stream.__anext__())
                    await waiting.wait()
                    task.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await task
                await stream.aclose()
            assert closed == [True]
            assert not client.is_closed

    asyncio.run(run())


@pytest.mark.parametrize("mode", ["history", "summary"])
@pytest.mark.parametrize("domain_count", [1, 2])
@pytest.mark.parametrize("fmt", ["txt", "jsonl"])
def test_analysis_outputs_match_independent_history_contract(
    tmp_path, monkeypatch, mode, domain_count, fmt
):
    from wayparam import analysis
    from wayparam.config import RunConfig
    from wayparam.core import DomainStats

    domains = ["example.com", "example.org"][:domain_count]
    result = analysis.HistoryRunResult()
    for domain in domains:
        history = analysis.DomainHistory(domain)
        for timestamp in ["20240101000000", "20200101000000"]:
            history.add(
                f"https://{domain}/?a=FUZZ",
                wayback.CaptureRecord(f"https://{domain}/?a=1", timestamp, "200", "text/html"),
            )
        history.fetched = 2
        result.analyses[domain] = history
        result.stats.append(DomainStats(domain, 2, 1))
    cfg = RunConfig(domains=domains, outdir=tmp_path, out_format=fmt)
    if domain_count == 1 or mode == "history":

        def forbidden_spool(**kwargs):
            raise AssertionError("cheap projection/single domain must not need temporary storage")

        monkeypatch.setattr(analysis, "TemporaryFile", forbidden_spool)
    stream = analysis.iter_analysis_output(result, cfg, mode)
    first = next(stream)
    assert all(analysis.analysis_path(tmp_path, d, mode, fmt).is_file() for d in domains)
    stream.close()  # downstream disconnect must leave every requested file complete
    assert first["first_seen"] == "20200101000000"
    assert first["last_seen"] == "20240101000000"
    assert first["captures"] == 2
    for domain in domains:
        text = analysis.analysis_path(tmp_path, domain, mode, fmt).read_text()
        if fmt == "jsonl":
            record = json.loads(text)
            assert record["captures"] == 2
            assert record["status_codes"] == {"200": 2}
            assert record["mime_types"] == {"text/html": 2}
        elif mode == "history":
            assert (
                text
                == f"https://{domain}/?a=FUZZ\t20200101000000\t20240101000000\t2\t200:2\ttext/html:2\n"
            )


@pytest.mark.parametrize("stop", ["close", "write_error"])
def test_multi_domain_spool_is_closed_on_early_exit(tmp_path, monkeypatch, stop):
    from wayparam import analysis
    from wayparam.config import RunConfig

    domains = ["example.com", "example.org"]
    result = analysis.HistoryRunResult(analyses={d: analysis.DomainHistory(d) for d in domains})
    cfg = RunConfig(domains=domains, outdir=tmp_path)
    files = []
    real_temp = analysis.TemporaryFile

    def tracked(**kwargs):
        file = real_temp(**kwargs)
        files.append(file)
        return file

    monkeypatch.setattr(analysis, "TemporaryFile", tracked)
    if stop == "write_error":

        def fail(*args):
            raise OSError("disk full")

        monkeypatch.setattr(analysis, "_write_analysis_batch", fail)
    stream = analysis.iter_analysis_output(result, cfg, "summary")
    if stop == "write_error":
        with pytest.raises(OSError, match="disk full"):
            next(stream)
    else:
        next(stream)
        stream.close()
    assert len(files) == 1
    assert files[0].closed


@pytest.mark.parametrize("frontend", ["cli", "gui"])
def test_frontend_closes_retained_analysis_iterator_on_broken_pipe(monkeypatch, frontend):
    from wayparam import analysis, cli
    from wayparam.config import RunConfig
    from wayparam.gui import server

    module = cli if frontend == "cli" else server
    cfg = RunConfig(domains=["example.com"], analysis="summary", write_files=False)
    closed = []
    retained = []

    async def fake_run(*args, **kwargs):
        return analysis.HistoryRunResult()

    def records(*args, **kwargs):
        def generate():
            try:
                yield analysis.records_for(analysis.DomainHistory("example.com"), "summary")[0]
            finally:
                closed.append(True)

        stream = generate()
        retained.append(stream)  # prevent refcount cleanup from hiding an ownership bug
        return stream

    monkeypatch.setattr(module, "run_history", fake_run)
    monkeypatch.setattr(module, "iter_analysis_output", records)
    if frontend == "cli":

        class ClosedStdout(io.StringIO):
            def write(self, text):
                raise BrokenPipeError("downstream closed")

        monkeypatch.setattr(cli, "build_config", lambda args: cfg)
        monkeypatch.setattr(cli.sys, "stdout", ClosedStdout())
        assert cli.main(["-d", "example.com", "--summary", "--stdout", "--quiet"]) == 141
    else:

        class ClosedSocket(io.BytesIO):
            calls = 0

            def write(self, data):
                self.calls += 1
                if self.calls > 1:
                    raise BrokenPipeError("browser closed")
                return super().write(data)

        handler = object.__new__(server.Handler)
        handler.wfile = ClosedSocket()
        handler.send_response = lambda *a: None
        handler.send_header = lambda *a: None
        handler.end_headers = lambda: None
        handler._stream_run(cfg)
        assert handler.close_connection
    assert closed == [True]
    assert len(retained) == 1


@pytest.mark.parametrize("value", [float("inf"), float("-inf"), float("nan"), "inf"])
def test_gui_nonfinite_integer_fields_use_defaults(value):
    from wayparam.gui.server import config_from_request

    cfg = config_from_request(
        {
            "domains": "example.com",
            "concurrency": value,
            "retries": value,
            "limit": value,
            "cc_page_size": value,
        }
    )
    assert (cfg.concurrency, cfg.http.retries, cfg.cdx.limit, cfg.commoncrawl.page_size) == (
        6,
        4,
        50000,
        5,
    )


@pytest.mark.parametrize("mode", ["history", "summary"])
def test_analysis_releases_each_domain_batch_before_building_the_next(tmp_path, monkeypatch, mode):
    import weakref

    from wayparam import analysis
    from wayparam.config import RunConfig

    class Batch(list):
        pass

    refs = []
    original = analysis.records_for

    def tracked(history, requested, **kwargs):
        assert not refs or refs[-1]() is None, "previous domain batch is still retained"
        batch = Batch(original(history, requested, **kwargs))
        refs.append(weakref.ref(batch))
        return batch

    monkeypatch.setattr(analysis, "records_for", tracked)
    domains = ["example.com", "example.org"]
    result = analysis.HistoryRunResult(analyses={d: analysis.DomainHistory(d) for d in domains})
    cfg = RunConfig(domains=domains, outdir=tmp_path)
    stream = analysis.iter_analysis_output(result, cfg, mode)
    list(stream)
    assert all(ref() is None for ref in refs)


def test_cli_keyboard_interrupt_closes_analysis_iterator(monkeypatch):
    from wayparam import analysis, cli
    from wayparam.config import RunConfig

    retained, closed = [], []

    async def fake_run(*args, **kwargs):
        return analysis.HistoryRunResult()

    def records(*args, **kwargs):
        def generate():
            try:
                yield analysis.records_for(analysis.DomainHistory("example.com"), "summary")[0]
            finally:
                closed.append(True)

        stream = generate()
        retained.append(stream)
        return stream

    class InterruptedStdout(io.StringIO):
        def write(self, text):
            raise KeyboardInterrupt

    monkeypatch.setattr(cli, "run_history", fake_run)
    monkeypatch.setattr(cli, "iter_analysis_output", records)
    monkeypatch.setattr(
        cli,
        "build_config",
        lambda args: RunConfig(domains=["example.com"], analysis="summary", write_files=False),
    )
    monkeypatch.setattr(cli.sys, "stdout", InterruptedStdout())
    assert cli.main(["-d", "example.com", "--summary", "--stdout", "--quiet"]) == 130
    assert closed == [True]
    assert len(retained) == 1
