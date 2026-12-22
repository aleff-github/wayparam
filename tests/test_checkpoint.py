# SPDX-License-Identifier: GPL-3.0-only

"""A failed search must not cost earlier results, nor its own progress."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from dataclasses import replace

import httpx
import pytest

from wayparam import cli, core
from wayparam.config import RunConfig, build_filter_options
from wayparam.http import HttpConfig
from wayparam.providers import CommonCrawlOptions
from wayparam.wayback import CdxOptions

_real_client = httpx.AsyncClient
PAGES = 6


class Archive:
    """PAGES blocks of two rows each; `down` lists the blocks that fail."""

    def __init__(self, monkeypatch):
        self.down: set[int] = set()
        self.asked: list = []
        self.pages = PAGES
        monkeypatch.setattr(
            httpx,
            "AsyncClient",
            lambda **kw: _real_client(transport=httpx.MockTransport(self.answer), **kw),
        )

    def answer(self, request):
        q = request.url.params
        crawl = request.url.path.strip("/").removesuffix("-index")
        cc = request.url.host.startswith("index.")
        if "showNumPages" in q:
            count = -(-self.pages // int(q["pageSize"]))
            return httpx.Response(200, text=json.dumps({"pages": count}) if cc else str(count))
        if "page" not in q:
            self.asked.append("probe")
            if self.down:
                return httpx.Response(503)
            return httpx.Response(200, text="https://e.example/?probe=1\nRESUME\n")
        size, page = int(q["pageSize"]), int(q["page"])
        blocks = range(page * size, min((page + 1) * size, self.pages))
        self.asked.append((crawl, page) if cc else page)
        if self.down & set(blocks):
            return httpx.Response(503)
        rows = [
            f"https://e.example/{crawl if cc else ''}?b{b}_{i}=1" for b in blocks for i in (0, 1)
        ]
        return httpx.Response(
            200, text="".join((json.dumps({"url": r}) if cc else r) + "\n" for r in rows)
        )


@pytest.fixture
def archive(monkeypatch):
    return Archive(monkeypatch)


def _cfg(tmp_path, **kw):
    defaults = {
        "domains": ["e.example"],
        "outdir": tmp_path,
        "http": HttpConfig(retries=0),
        "cdx": CdxOptions(pagination="blocks", block_size=1),
    }
    return RunConfig(**{**defaults, **kw})


def _run(cfg, **kw):
    return asyncio.run(core.run(cfg, **kw))


def _names(tmp_path):
    return sorted(p.name for p in tmp_path.iterdir())


def _rows(tmp_path, name="e.example.txt"):
    return (tmp_path / name).read_text().splitlines()


def _expected(blocks=PAGES):
    return [f"https://e.example/?b{b}_{i}=FUZZ" for b in range(blocks) for i in (0, 1)]


# ---- earlier results ------------------------------------------------------


@pytest.mark.parametrize(
    "mode", [[], ["--history"], ["--report", "--format", "jsonl"], ["--source-summary"]]
)
def test_a_failed_search_leaves_the_earlier_result_alone(tmp_path, monkeypatch, mode):
    up = [True]

    def answer(request):
        if not up[0]:
            return httpx.Response(503)
        meta = "20200101000000 200 a/b " if "timestamp" in request.url.params.get("fl", "") else ""
        return httpx.Response(200, text=f"{meta}https://e.example/?a=1\n")

    transport = httpx.MockTransport(answer)
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: _real_client(transport=transport, **kw))
    argv = ["-d", "e.example", "-o", str(tmp_path), "--retries", "0", *mode]
    if "--source-summary" in mode:
        argv += ["--source", "wayback,commoncrawl", "--cc-index", "CC-MAIN-2024-10"]
    cli.main(argv)
    (result,) = tmp_path.iterdir()
    if "--source-summary" in mode:  # the mocked Common Crawl rows are not JSON
        result.write_text("earlier\n")
    before = result.read_bytes()
    assert before

    up[0] = False
    assert cli.main(argv) == 2
    assert result.read_bytes() == before
    assert _names(tmp_path) == [result.name]


def test_a_successful_search_replaces_the_earlier_result(tmp_path, archive):
    (tmp_path / "e.example.txt").write_text("old\n" * 100)
    assert _run(_cfg(tmp_path)).ok
    assert _rows(tmp_path) == _expected()
    assert _names(tmp_path) == ["e.example.txt"]


def test_a_search_without_results_still_says_so_with_an_empty_file(tmp_path, archive):
    archive.pages = 0
    assert _run(_cfg(tmp_path)).ok
    assert _rows(tmp_path) == []


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permissions")
def test_a_private_result_stays_private(tmp_path, archive):
    path = tmp_path / "e.example.txt"
    path.write_text("old\n")
    path.chmod(0o600)
    assert _run(_cfg(tmp_path)).ok
    assert path.stat().st_mode & 0o777 == 0o600


# ---- continuing -----------------------------------------------------------


@pytest.mark.parametrize("out_format", ["txt", "jsonl"])
def test_an_interrupted_search_continues_where_it_stopped(tmp_path, archive, out_format):
    cfg = _cfg(tmp_path, out_format=out_format)
    name = f"e.example.{out_format}"
    archive.down = {3}
    assert not _run(cfg).ok
    assert _names(tmp_path) == [f"{name}.partial", f"{name}.resume"]

    archive.down, archive.asked = set(), []
    seen = []
    result = _run(cfg, on_record=lambda rec: seen.append(rec.url))
    assert result.ok
    assert archive.asked == [3, 4, 5]
    assert seen == _expected()  # the consumer gets everything, not just the rest
    assert result.stats[0].kept == len(_expected())
    rows = _rows(tmp_path, name)
    assert [json.loads(r)["url"] for r in rows] if out_format == "jsonl" else rows == _expected()
    assert _names(tmp_path) == [name]


def test_pages_without_useful_rows_count_as_progress(tmp_path, archive):
    """A site's first pages may hold nothing but images."""
    cfg = _cfg(tmp_path, filters=build_filter_options(exclude_path_regex=["."]))
    archive.down = {3}
    assert not _run(cfg).ok
    archive.down, archive.asked = set(), []
    assert _run(cfg).ok
    assert archive.asked == [3, 4, 5]
    assert _rows(tmp_path) == []


def test_auto_mode_does_not_probe_again(tmp_path, archive):
    cfg = _cfg(tmp_path, cdx=CdxOptions(block_size=1))
    archive.asked = []
    real = archive.answer

    def fail_third(request):
        if request.url.params.get("page") == "2":
            return httpx.Response(503)
        return real(request)

    archive.answer = fail_third
    assert not _run(cfg).ok
    archive.answer, archive.asked = real, []
    assert _run(cfg).ok
    assert archive.asked == [2, 3, 4, 5]


def test_a_smaller_block_size_keeps_the_progress(tmp_path, archive):
    """That is what the advice for slow queries tells people to do."""
    archive.down = {5}
    assert not _run(_cfg(tmp_path, cdx=CdxOptions(pagination="blocks", block_size=2))).ok
    archive.down, archive.asked = set(), []
    assert _run(_cfg(tmp_path)).ok
    assert archive.asked == [4, 5]
    assert _rows(tmp_path) == _expected()


def test_only_the_source_that_failed_is_asked_again(tmp_path, archive):
    crawls = ("CC-MAIN-2024-10", "CC-MAIN-2024-18")
    cfg = _cfg(
        tmp_path,
        sources=("wayback", "commoncrawl"),
        commoncrawl=CommonCrawlOptions(indexes=crawls, page_size=3, rps=0),
    )
    real = archive.answer

    def second_crawl_fails(request):
        if "2024-18" in request.url.path and request.url.params.get("page") == "1":
            return httpx.Response(503)
        return real(request)

    archive.answer = second_crawl_fails
    assert not _run(cfg).ok
    archive.answer, archive.asked = real, []
    assert _run(cfg).ok
    assert archive.asked == [("CC-MAIN-2024-18", 1)]
    assert len(_rows(tmp_path)) == 3 * len(_expected())


def test_a_killed_process_loses_at_most_the_torn_row(tmp_path, archive):
    archive.down = {3}
    _run(_cfg(tmp_path))
    partial = tmp_path / "e.example.txt.partial"
    with partial.open("a") as fh:
        fh.write("https://e.example/?half")
    archive.down = set()
    assert _run(_cfg(tmp_path)).ok
    assert _rows(tmp_path) == _expected()


def test_rows_lost_after_the_position_was_saved_are_fetched_again(tmp_path, archive):
    """A power failure may keep the small state file and lose the end of the big one."""
    archive.down = {3}
    _run(_cfg(tmp_path))
    partial = tmp_path / "e.example.txt.partial"
    os.truncate(partial, partial.stat().st_size - 40)
    archive.down = set()
    assert _run(_cfg(tmp_path)).ok
    assert sorted(_rows(tmp_path)) == sorted(_expected())


def test_ctrl_c_keeps_the_progress(tmp_path, archive):
    def interrupt(rec):
        if "b2_1" in rec.url:
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        _run(_cfg(tmp_path), on_record=interrupt)
    archive.asked = []
    assert _run(_cfg(tmp_path)).ok
    assert archive.asked == [2, 3, 4, 5]
    assert _rows(tmp_path) == _expected()


def test_restart_ignores_the_interrupted_search(tmp_path, archive):
    archive.down = {3}
    _run(_cfg(tmp_path))
    archive.down, archive.asked = set(), []
    assert _run(_cfg(tmp_path, restart=True)).ok
    assert archive.asked == list(range(PAGES))
    assert _rows(tmp_path) == _expected()


@pytest.mark.parametrize(
    "change",
    [
        {"cdx": CdxOptions(pagination="blocks", block_size=1, from_ts="2020")},
        {"filters": build_filter_options(exclude_path_regex=["admin"])},
        {"max_results": 1000},
        {"sources": ("commoncrawl",)},
    ],
)
def test_a_different_search_does_not_continue_this_one(tmp_path, archive, change):
    cfg = _cfg(tmp_path, commoncrawl=CommonCrawlOptions(indexes=("CC-MAIN-2024-10",), rps=0))
    archive.down = {3}
    _run(cfg)
    archive.down, archive.asked = set(), []
    _run(replace(cfg, **change))
    assert 0 in archive.asked or ("CC-MAIN-2024-10", 0) in archive.asked


def test_an_index_that_shrank_is_read_from_the_start(tmp_path, archive):
    archive.down = {5}
    _run(_cfg(tmp_path))
    archive.down, archive.asked, archive.pages = set(), [], 2
    assert _run(_cfg(tmp_path)).ok
    assert archive.asked == [0, 1]
    assert _rows(tmp_path) == _expected(5)  # nothing collected before is dropped


@pytest.mark.parametrize(
    "state",
    [
        "",
        "not json",
        "[]",
        "null",
        '{"version": 99}',
        '{"version": 1, "signature": "x", "updated": 0, "size": 0, "sources": {}}',
        '{"version": 1, "signature": "SIG", "updated": 1, "size": 0, "sources": {}}',
        '{"version": 1, "signature": "SIG", "updated": NOW, "size": 0, "sources": {"wayback": 3}}',
        '{"version": 1, "signature": "SIG", "updated": NOW, "size": 0, "sources": {"wayback": {"block": -4}}}',
        '{"version": 1, "signature": "SIG", "updated": NOW, "size": 0, "sources": {"wayback": {"block": "x"}}}',
        "[" * 100_000,
    ],
)
def test_a_damaged_state_file_never_costs_results(tmp_path, archive, state):
    archive.down = {3}
    _run(_cfg(tmp_path))
    path = tmp_path / "e.example.txt.resume"
    signature = json.loads(path.read_text())["signature"]
    path.write_text(state.replace("SIG", signature).replace("NOW", str(int(time.time()))))
    archive.down = set()
    assert _run(_cfg(tmp_path)).ok
    assert sorted(_rows(tmp_path)) == sorted(_expected())


@pytest.mark.parametrize(
    ("out_format", "junk"),
    [
        ("txt", b"\xff\xfe\n"),
        ("txt", b"no url here\n"),
        ("txt", b"\n"),
        ("jsonl", b"{}\n"),
        ("jsonl", b"3\n"),
        ("jsonl", b"[" * 100_000 + b"\n"),
    ],
)
def test_a_damaged_partial_file_is_started_over(tmp_path, archive, out_format, junk):
    archive.down = {3}
    cfg = _cfg(tmp_path, out_format=out_format)
    _run(cfg)
    with (tmp_path / f"e.example.{out_format}.partial").open("ab") as fh:
        fh.write(junk)
    archive.down = set()
    seen = []
    assert _run(cfg, on_record=lambda rec: seen.append(rec.url)).ok
    assert seen == _expected()
    assert len(_rows(tmp_path, f"e.example.{out_format}")) == len(seen)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX links")
@pytest.mark.parametrize("suffix", [".partial", ".resume", ".resume.new"])
def test_the_working_files_are_not_written_through_links(tmp_path, archive, suffix):
    victim = tmp_path / "victim"
    victim.write_text("precious")
    out = tmp_path / "out"
    out.mkdir()
    os.symlink(victim, out / f"e.example.txt{suffix}")
    archive.down = {3}
    _run(_cfg(out))
    assert victim.read_text() == "precious"


def test_nothing_is_left_behind_without_files(tmp_path, archive):
    archive.down = {3}
    _run(_cfg(tmp_path, write_files=False))
    assert _names(tmp_path) == []
