"""Offline output snapshot: run separately with each checkout's PYTHONPATH."""

from __future__ import annotations

import contextlib
import io
import itertools
import json
import re
import tempfile
from dataclasses import asdict
from pathlib import Path

import httpx

from wayparam import cli, core, filters, normalize
from wayparam.config import RunConfig
from wayparam.gui.server import Handler

URLS = [
    "https://EXAMPLE.com:443/a?id=1&id=2&utm_source=x",
    "https://example.com/a.png?id=1",
    "https://example.com/a.png ?id=1",
    " https://example.com/a?id=1 ",
    "https://[2001:db8::1]:8443/a?x=1",
    "https://[invalid]/a?x=1",
    "https://example.com:bad/a?x=1",
    "https://example.com/?=x&a=&a=x&b=2",
    "https://example.com/path#fragment",
    "HTTP://User:Pass@EXAMPLE.com:80/?a=1&A=2&a=1&b=%FF",
    "//example.com/?x=1",
    "javascript:alert(1)",
    "",
    "\x00https://example.com/?q=x",
    "https://example.com/?q=%26%3D&u=%E2%98%83&z=a+b",
    "https://example.com:65536/?x=1",
    "https://example.com/a.",
    "https://example.com/?x=1;x=2&x=3",
    "https://example.com/a?UTM_x=1&ref=2",
    "https://example.com/hidden?a=1",
    "https://example.com/a?=1& =2",
]


def main():
    snapshot = {}
    default_filter = RunConfig(domains=[]).filters
    filter_options = [
        default_filter,
        filters.FilterOptions(set(), {".png"}),
        filters.FilterOptions(set(), path_exclude_regex=[re.compile("hidden| ")]),
    ]
    normalized = []
    for bits in itertools.product([False, True], repeat=5):
        opt = normalize.NormalizeOptions(
            keep_values=bits[0],
            only_params=bits[1],
            drop_tracking=bits[2],
            drop_empty=bits[3],
            sort_params=bits[4],
            placeholder="é&=",
        )
        for filt in filter_options:
            for url in URLS:
                if hasattr(filters, "filter_and_canonicalize"):
                    value = filters.filter_and_canonicalize(url, filt, opt)
                else:
                    value = (
                        None
                        if filters.is_boring(url, filt)
                        else normalize.canonicalize_url(url, opt)
                    )
                normalized.append(value)
    snapshot["normalization"] = normalized
    core.now_utc_iso = lambda: "2020-01-01T00:00:00+00:00"
    requests = []
    # Metadata lines use the real CDX wire order. Duplicates cross pages.
    raw = [URLS[0], URLS[0], URLS[1], URLS[5], URLS[6], URLS[7], URLS[14], URLS[18]]

    def handler(request):
        query = dict(request.url.params)
        requests.append(query)
        if "showNumPages" in query:
            return httpx.Response(200, text="2")
        page = int(query.get("page", "1" if "resumeKey" in query else "0"))
        metadata = "timestamp" in query.get("fl", "")
        rows = [
            f"{2020 + i % 5}0101000000 200 text/html {url}" if metadata else url
            for i, url in enumerate(raw[page * 4 : (page + 1) * 4], start=page * 4)
        ]
        if "page" not in query and page == 0:
            rows.append("resumeKey: NEXT")
        return httpx.Response(200, text="\n".join(rows) + "\n")

    real_client = httpx.AsyncClient

    def patched_client(**kwargs):
        return real_client(transport=httpx.MockTransport(handler), **kwargs)

    httpx.AsyncClient = patched_client
    with tempfile.TemporaryDirectory() as folder:
        out = Path(folder)
        for pagination, mode, fmt, write_files in itertools.product(
            ["auto", "blocks", "resume"],
            [
                None,
                "history",
                "params",
                "summary",
                "timeline",
                "changes",
                "topology",
                "cooccurrence",
                "report",
            ],
            ["txt", "jsonl"],
            [False, True],
        ):
            if mode == "report" and fmt == "txt":
                continue
            for child in out.iterdir():
                child.unlink()
            requests.clear()
            args = [
                "-d",
                "example.com",
                "--stdout",
                "--quiet",
                "--stats",
                "--format",
                fmt,
                "--pagination",
                pagination,
                "--outdir",
                str(out),
                "--rps",
                "0",
                "--retries",
                "0",
            ]
            if mode:
                args.append("--" + mode)
            if mode == "changes":
                args.extend(["2020", "2024"])
            if not write_files:
                args.append("--no-files")
            stdout, stderr = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                code = cli.main(args)
            key = f"cli/{pagination}/{mode}/{fmt}/{write_files}"
            snapshot[key] = dict(
                code=code,
                stdout=stdout.getvalue(),
                stderr=stderr.getvalue().replace(str(out), "<OUT>"),
                files={p.name: p.read_text() for p in sorted(out.iterdir())},
                requests=list(requests),
            )
        for mode, fmt, write_files in itertools.product(
            [
                None,
                "history",
                "params",
                "summary",
                "timeline",
                "changes",
                "topology",
                "cooccurrence",
                "report",
            ],
            ["txt", "jsonl"],
            [False, True],
        ):
            if mode == "report" and fmt == "txt":
                continue
            for child in out.iterdir():
                child.unlink()
            from wayparam.gui.server import config_from_request

            cfg = config_from_request(
                dict(
                    domains="example.com,example.org",
                    analysis=mode,
                    format=fmt,
                    outdir=str(out) if write_files else "",
                    change_baseline="2020",
                    change_comparison="2024",
                    rps=0,
                )
            )
            # Invoke the real GUI request-stream handler with an in-memory socket sink.
            gui = object.__new__(Handler)
            gui.wfile = io.BytesIO()
            gui.send_response = lambda *a: None
            gui.send_header = lambda *a: None
            gui.end_headers = lambda: None
            Handler._stream_run(gui, cfg)
            snapshot[f"gui/{mode}/{fmt}/{write_files}"] = dict(
                stream=gui.wfile.getvalue().decode(),
                files={p.name: p.read_text() for p in sorted(out.iterdir())},
            )
    # Document exact public signatures, including backwards-compatible additions.
    snapshot["url_record"] = asdict(core.UrlRecord("example.com", "https://example.com/?a=1"))
    print(json.dumps(snapshot, ensure_ascii=False, sort_keys=True))


if __name__ == "__main__":
    main()
