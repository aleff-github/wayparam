# SPDX-License-Identifier: GPL-3.0

from __future__ import annotations

import io
import json
from dataclasses import asdict

import pytest

from wayparam import analysis
from wayparam.config import RunConfig
from wayparam.core import DomainStats
from wayparam.filters import filter_and_canonicalize, is_boring
from wayparam.gui.server import config_from_request
from wayparam.normalize import NormalizeOptions, canonicalize_url
from wayparam.output import UrlRecord, print_record_stdout, write_record
from wayparam.wayback import CaptureRecord


@pytest.mark.parametrize(
    "url",
    [
        "https://EXAMPLE.com:443/a?id=1&id=2&utm_source=x",
        "https://example.com/a.png?id=1",
        "https://example.com/a.png ?id=1",
        " https://example.com/a?id=1 ",
        "https://[2001:db8::1]:8443/a?x=1",
        "https://[invalid]/a?x=1",
        "https://example.com:bad/a?x=1",
        "https://example.com/?=x&a=&a=x&b=2",
        "https://example.com/path#fragment",
    ],
)
@pytest.mark.parametrize("keep_values", [False, True])
@pytest.mark.parametrize("sort_params", [False, True])
def test_shared_parser_matches_public_functions(url, keep_values, sort_params):
    filters = RunConfig(domains=[]).filters
    opt = NormalizeOptions(keep_values=keep_values, sort_params=sort_params)
    expected = None if is_boring(url, filters) else canonicalize_url(url, opt)
    assert filter_and_canonicalize(url, filters, opt) == expected


def test_cooccurrence_splits_each_endpoint_once(monkeypatch):
    history = analysis.DomainHistory(domain="example.com")
    url = "https://example.com/?a=1&b=2&c=3&d=4"
    history.add(url, CaptureRecord(original=url))
    original = analysis.urlsplit
    calls = []

    def tracked(value):
        calls.append(value)
        return original(value)

    monkeypatch.setattr(analysis, "urlsplit", tracked)
    records = history.cooccurrence()
    assert len(records) == 6
    assert calls == [url]
    assert all(record["routes"] == 1 for record in records)


@pytest.mark.parametrize("mode", ["summary", "report", "topology", "cooccurrence"])
@pytest.mark.parametrize("fmt", ["txt", "jsonl"])
def test_analysis_file_and_display_generated_once(tmp_path, monkeypatch, mode, fmt):
    if mode == "report" and fmt == "txt":
        pytest.skip("Reports are JSONL only")
    domains = ["example.com", "example.org"]
    result = analysis.HistoryRunResult()
    for domain in domains:
        history = analysis.DomainHistory(domain=domain)
        url = f"https://{domain}/?a=1&b=2"
        history.add(url, CaptureRecord(original=url, timestamp="20200101000000"))
        result.analyses[domain] = history
        result.stats.append(DomainStats(domain, 1, 1))
    cfg = RunConfig(domains=domains, outdir=tmp_path, out_format=fmt)
    original = analysis.records_for
    expected = {
        domain: original(result.analyses[domain], mode, report_complete=True)
        for domain in domains
    }
    calls = []

    def tracked(history, requested_mode, **kwargs):
        if requested_mode == mode:
            calls.append(history.domain)
        return original(history, requested_mode, **kwargs)

    monkeypatch.setattr(analysis, "records_for", tracked)
    stream = analysis.iter_analysis_output(result, cfg, mode)
    first = next(stream)
    assert all(analysis.analysis_path(tmp_path, d, mode, fmt).is_file() for d in domains)
    assert [first, *stream] == [record for domain in domains for record in expected[domain]]
    assert calls == domains
    for domain in domains:
        path = analysis.analysis_path(tmp_path, domain, mode, fmt)
        assert path.read_text(encoding="utf-8") == "".join(
            analysis.format_record(record, fmt) + "\n" for record in expected[domain]
        )


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf"), "nan", "inf"])
def test_gui_nonfinite_values_use_defaults(value):
    cfg = config_from_request({"domains": "example.com", "rps": value, "timeout": value})
    assert cfg.rps == 0.0
    assert cfg.http.timeout_s == 30.0


@pytest.mark.parametrize("fmt", ["txt", "jsonl"])
def test_record_serialization_matches_file_and_stdout(capsys, fmt):
    record = UrlRecord(domain="example.com", url="https://example.com/?q=café")
    fh = io.StringIO()
    write_record(fh, record, fmt)
    print_record_stdout(record, fmt)
    expected = record.url if fmt == "txt" else json.dumps(asdict(record), ensure_ascii=False)
    assert fh.getvalue() == capsys.readouterr().out == expected + "\n"
