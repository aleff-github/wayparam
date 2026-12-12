"""Deterministic, offline PR34 benchmarks. Run with --help; Linux I/O counters."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import resource
import subprocess
import sys
import tempfile
import time
from dataclasses import replace
from pathlib import Path

CASES = [
    "parse",
    "normalize",
    "cooccurrence",
    "timeline",
    "topology",
    "sources",
    "jsonl",
    "http",
    "dual-history-txt",
    "dual-history-jsonl",
    "dual-summary-jsonl",
    "dual-report-jsonl",
    "solo-history-jsonl",
]


def urls(n):
    for i in range(n):
        yield f"https://example.com/p{i % 128}?id={i}&q=caf%C3%A9&a=1&a=2&b=&utm_source=x"


def io_counts():
    return {
        k: int(v)
        for k, v in (line.split(":") for line in Path("/proc/self/io").read_text().splitlines())
    }


def worker(repo, case, n):
    sys.path.insert(0, str(Path(repo).resolve() / "src"))
    import httpx

    from wayparam import analysis, filters, normalize, output, wayback
    from wayparam.config import RunConfig
    from wayparam.core import DomainStats
    from wayparam.http import HttpConfig
    from wayparam.source_analysis import _Accumulator

    data = list(urls(n))
    cfg = RunConfig(domains=["example.com"])
    opt = normalize.NormalizeOptions(keep_values=True)
    history = None
    if case in ("cooccurrence", "timeline", "topology") or case.startswith("solo-"):
        history = analysis.DomainHistory("example.com")
        for i, url in enumerate(data):
            history.add(
                url,
                wayback.CaptureRecord(
                    url, f"{2020 + i % 5}{1 + i % 12:02d}01000000", "200", "text/html"
                ),
            )
        history.fetched = n
    dual_histories = {}
    if case.startswith("dual-"):
        for domain, start in [("example.com", 0), ("example.org", n // 2)]:
            h = analysis.DomainHistory(domain)
            stop = n // 2 if start == 0 else n
            for i in range(start, stop):
                url = data[i].replace("example.com", domain)
                h.add(
                    url,
                    wayback.CaptureRecord(
                        url, f"{2020 + i % 5}{1 + i % 12:02d}01000000", "200", "text/html"
                    ),
                )
            h.fetched = h.accepted
            dual_histories[domain] = h
        history = None
    accumulator = _Accumulator(("wayback", "commoncrawl"))
    if case == "sources":
        for i, url in enumerate(data):
            accumulator.add(output.UrlRecord("example.com", url, "wayback"))
            if i % 3:
                accumulator.add(output.UrlRecord("example.com", url, "commoncrawl"))
    serialized = (
        [output.UrlRecord("example.com", u, "wayback", "2020-01-01T00:00:00+00:00") for u in data]
        if case == "jsonl"
        else None
    )
    digest = hashlib.sha256()
    count = 0
    temp_bytes = 0
    handles = []
    if hasattr(analysis, "TemporaryFile"):
        original_temp = analysis.TemporaryFile

        class TrackedTemp:
            def __init__(self, *args, **kwargs):
                self.file = original_temp(*args, **kwargs)

            def __enter__(self):
                handles.append(self.file)
                return self.file

            def __exit__(self, *exc):
                nonlocal temp_bytes
                self.file.flush()
                temp_bytes += os.fstat(self.file.fileno()).st_size
                self.file.close()

        analysis.TemporaryFile = TrackedTemp
    with tempfile.TemporaryDirectory() as folder:
        cfg = replace(cfg, outdir=Path(folder) / "files")
        # A buffered disk sink represents redirected stdout; no terminal rendering.
        sink = open(Path(folder) / "display", "w", encoding="utf-8", newline="\n")
        requests = []

        async def http_run():
            async def handler(request):
                requests.append(str(request.url))
                if "showNumPages" in request.url.params:
                    return httpx.Response(200, text=str((n + 9999) // 10000))
                page = int(request.url.params.get("page", "0"))
                return httpx.Response(200, text="\n".join(data[page * 10000 : (page + 1) * 10000]))

            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                rows = wayback.iter_original_urls(
                    "example.com",
                    client=client,
                    http_config=HttpConfig(retries=0),
                    rate_limiter=None,
                    opt=wayback.CdxOptions(pagination="blocks"),
                )
                try:
                    async for row in rows:
                        digest.update((row + "\n").encode())
                finally:
                    await rows.aclose()

        before_io = io_counts()
        before_cpu = time.process_time()
        before_wall = time.perf_counter()
        if case in ("parse", "normalize"):
            for i, url in enumerate(data):
                if case == "normalize":
                    value = normalize.canonicalize_url(url, opt)
                else:
                    # 20% filtered static resources and 10% repeated inputs.
                    url = (
                        url.replace("/p", "/asset.png#")
                        if i % 5 == 0
                        else data[i - i % 10]
                        if i % 10 == 1
                        else url
                    )
                    if hasattr(filters, "filter_and_canonicalize"):
                        value = filters.filter_and_canonicalize(url, cfg.filters, opt)
                    else:
                        value = (
                            None
                            if filters.is_boring(url, cfg.filters)
                            else normalize.canonicalize_url(url, opt)
                        )
                if value:
                    count += 1
                    digest.update((value + "\n").encode())
        elif case in ("cooccurrence", "timeline", "topology"):
            result = getattr(history, case)()
        elif case == "sources":
            result = accumulator.summary("example.com", complete=True).as_record()
        elif case == "jsonl":
            for record in serialized:
                output.write_record(sink, record, "jsonl")
        elif case == "http":
            asyncio.run(http_run())
            count = n
        else:
            _, mode, fmt = case.split("-")
            cfg = replace(cfg, out_format=fmt)
            histories = {"example.com": history}
            if case.startswith("dual-"):
                histories = dual_histories
            cfg = replace(cfg, domains=list(histories))
            run = analysis.HistoryRunResult(
                stats=[DomainStats(d, h.fetched, h.accepted) for d, h in histories.items()],
                analyses=histories,
            )
            if hasattr(analysis, "iter_analysis_output"):
                stream = analysis.iter_analysis_output(run, cfg, mode)
            else:
                analysis.write_analysis_files(run, cfg, mode)
                stream = (
                    record
                    for h in histories.values()
                    for record in analysis.records_for(h, mode, report_complete=True)
                )
            try:
                for record in stream:
                    sink.write(analysis.format_record(record, fmt) + "\n")
                    count += 1
            finally:
                stream.close() if hasattr(stream, "close") else None
        sink.flush()
        wall = time.perf_counter() - before_wall
        cpu = time.process_time() - before_cpu
        peak_rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        after_io = io_counts()
        sink.close()
        if case in ("cooccurrence", "timeline", "topology", "sources"):
            digest.update(json.dumps(result, ensure_ascii=False).encode())
        file_bytes = 0
        for path in sorted(Path(folder).rglob("*")):
            if path.is_file():
                file_bytes += path.stat().st_size
                with path.open("rb") as file:
                    for block in iter(lambda: file.read(1024 * 1024), b""):
                        digest.update(block)
        return dict(
            case=case,
            n=n,
            wall_s=wall,
            cpu_s=cpu,
            rss_kib=peak_rss,
            urls_per_s=n / wall,
            io={k: after_io[k] - before_io[k] for k in before_io},
            temp_bytes=temp_bytes,
            output_bytes=file_bytes,
            sha256=digest.hexdigest(),
            count=count,
            requests=len(requests),
            python=sys.version,
            repo=str(Path(repo).resolve()),
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", action="append", help="label=/path/to/checkout")
    parser.add_argument("--sizes", default="1000,10000,100000,1000000")
    parser.add_argument("--cases", default=",".join(CASES))
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--out", default="benchmark.jsonl")
    parser.add_argument("--worker", nargs=3, metavar=("REPO", "CASE", "N"))
    args = parser.parse_args()
    if args.worker:
        print(json.dumps(worker(args.worker[0], args.worker[1], int(args.worker[2]))))
        return
    repos = [item.split("=", 1) for item in args.repo]
    with open(args.out, "a", encoding="utf-8") as out:
        for n in map(int, args.sizes.split(",")):
            for case in args.cases.split(","):
                for repeat in range(args.repeats):
                    # Rotate order to avoid always giving one branch the warm cache.
                    order = repos[repeat % len(repos) :] + repos[: repeat % len(repos)]
                    for label, repo in order:
                        proc = subprocess.run(
                            [sys.executable, __file__, "--worker", repo, case, str(n)],
                            capture_output=True,
                            text=True,
                            env=dict(os.environ, PYTHONHASHSEED="0"),
                        )
                        if proc.returncode:
                            raise RuntimeError(proc.stderr)
                        row = dict(json.loads(proc.stdout), label=label, repeat=repeat)
                        out.write(json.dumps(row) + "\n")
                        out.flush()
                        print(label, case, n, repeat, round(row["wall_s"], 4), flush=True)


if __name__ == "__main__":
    main()
