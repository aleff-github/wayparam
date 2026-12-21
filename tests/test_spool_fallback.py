"""Temporary storage is optional; final output failures must remain visible."""

from __future__ import annotations

import errno
from dataclasses import replace

import pytest

from wayparam import analysis
from wayparam.config import RunConfig
from wayparam.wayback import CaptureRecord


def fixture_run(tmp_path):
    domains = ["example.com", "example.org"]
    histories = {}
    for domain in domains:
        history = analysis.DomainHistory(domain)
        for i in range(3):
            url = f"https://{domain}/p{i}?a={i}&b=2"
            history.add(url, CaptureRecord(url, f"202{i}0101000000", "200", "text/html"))
        histories[domain] = history
    return analysis.HistoryRunResult(analyses=histories), RunConfig(
        domains=domains, outdir=tmp_path, out_format="jsonl"
    )


@pytest.mark.parametrize("mode", ["summary", "report"])
@pytest.mark.parametrize(
    "fault", ["create", "write", "flush", "seek", "read_first", "read_later", "close"]
)
def test_spool_failure_preserves_all_files_and_display(tmp_path, monkeypatch, mode, fault):
    result, cfg = fixture_run(tmp_path / "expected")
    expected = list(analysis.iter_analysis_output(result, cfg, mode))
    expected_files = {p.name: p.read_bytes() for p in cfg.outdir.iterdir()}
    cfg = replace(cfg, outdir=tmp_path / "actual")
    real_temp = analysis.TemporaryFile
    handles = []

    class FaultySpool:
        def __init__(self, **kwargs):
            self.file = real_temp(**kwargs)
            self.reads = 0
            handles.append(self.file)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.close()

        def write(self, text):
            if fault == "write":
                self.file.write(text[:8])
                raise OSError(errno.ENOSPC, "temporary device full")
            return self.file.write(text)

        def flush(self):
            if fault == "flush":
                raise OSError(errno.ENOSPC, "buffered temporary write failed")
            return self.file.flush()

        def seek(self, offset):
            self.flush()
            if fault == "seek":
                raise OSError(errno.EIO, "temporary seek failed")
            return self.file.seek(offset)

        def readline(self):
            self.reads += 1
            if (fault == "read_first" and self.reads == 1) or (
                fault == "read_later" and self.reads == max(2, len(expected) - 1)
            ):
                raise OSError(errno.EIO, "temporary read failed")
            return self.file.readline()

        def __iter__(self):
            return self

        def __next__(self):
            line = self.readline()
            if not line:
                raise StopIteration
            return line

        def close(self):
            self.file.close()
            if fault == "close":
                raise OSError(errno.EIO, "temporary close failed")

    def create(**kwargs):
        if fault == "create":
            raise PermissionError(errno.EACCES, "temporary directory unavailable")
        return FaultySpool(**kwargs)

    monkeypatch.setattr(analysis, "TemporaryFile", create)
    stream = analysis.iter_analysis_output(result, cfg, mode)
    first = next(stream)
    # Every final file must exist before even the first display record.
    assert {p.name: p.read_bytes() for p in cfg.outdir.iterdir()} == expected_files
    assert [first, *stream] == expected  # no lost or duplicate records after a read failure
    assert all(handle.closed for handle in handles)


def test_spool_does_not_swallow_consumer_oserror(tmp_path, monkeypatch):
    result, cfg = fixture_run(tmp_path)
    real_records = analysis.records_for
    calls = []

    def records(*args, **kwargs):
        calls.append(args[0].domain)
        return real_records(*args, **kwargs)

    monkeypatch.setattr(analysis, "records_for", records)
    stream = analysis.iter_analysis_output(result, cfg, "summary")
    next(stream)
    with pytest.raises(BrokenPipeError, match="consumer disconnected"):
        stream.throw(BrokenPipeError("consumer disconnected"))
    assert calls == cfg.domains


def test_failed_spool_releases_space_before_next_final_file(tmp_path, monkeypatch):
    result, cfg = fixture_run(tmp_path)
    real_temp = analysis.TemporaryFile
    real_write = analysis._write_analysis_batch
    handles = []
    written = []

    class FullSpool:
        def __init__(self, **kwargs):
            self.file = real_temp(**kwargs)
            handles.append(self.file)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.file.close()

        def write(self, text):
            self.file.write(text)
            raise OSError(errno.ENOSPC, "temporary file exhausted shared storage")

    def write_final(config, mode, domain, records):
        if written and not all(handle.closed for handle in handles):
            raise OSError(errno.ENOSPC, "failed temporary still occupies shared storage")
        real_write(config, mode, domain, records)
        written.append(domain)

    monkeypatch.setattr(analysis, "TemporaryFile", FullSpool)
    monkeypatch.setattr(analysis, "_write_analysis_batch", write_final)
    records = list(analysis.iter_analysis_output(result, cfg, "summary"))
    assert [record["domain"] for record in records] == cfg.domains
    assert written == cfg.domains  # final files are written once, before display
    assert all(handle.closed for handle in handles)
