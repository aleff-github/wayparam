"""Development-only GUI fixture: the real wayparam GUI server, archive HTTP mocked.

Nothing here is shipped. Every httpx.AsyncClient the runtime builds gets an
httpx.MockTransport, so no request can reach Wayback or Common Crawl. The GUI's
loopback bind, random token and Host checks are the unmodified runtime code.

Synthetic targets
  example.com / example.org  small, distinct capture sets (URL and metadata rows)
  slow.example.test          probe answers with a resumeKey, so auto pagination
                             switches to streamed block pages: 40 blocks x 3 rows,
                             0.4 s apart (~48 s). Rows reach the page progressively.
  error.example.test         every request fails with httpx.ConnectError
  many.example.test          500 distinct parameterised URLs, answered at once
  anything else              empty result
"""

import asyncio
import json
import logging
import signal
import sys
import threading
import time
from pathlib import Path

import httpx

from wayparam.gui.server import serve

ROOT = Path(sys.argv[1]).resolve()
ROOT.mkdir(parents=True, exist_ok=True)
REQUEST_LOG = ROOT / "archive-requests.jsonl"
_real_client = httpx.AsyncClient
_lock = threading.Lock()

logging.basicConfig(
    filename=str(ROOT / "server.log"),
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)


def record(event: dict) -> None:
    event["t"] = round(time.time(), 3)
    with _lock, REQUEST_LOG.open("a") as fh:
        fh.write(json.dumps(event) + "\n")


DATA = {
    "example.com": [
        ("20200101000000", "https://example.com/search?q=one&utm_source=news"),
        ("20210101000000", "https://example.com/search?q=two"),
        ("20220101000000", "https://example.com/item?id=3&lang=en"),
        ("20220601000000", "https://example.com/logo.png?v=2"),
        ("20230101000000", "https://example.com/about"),
    ],
    "example.org": [
        ("20190101000000", "https://example.org/login?next=/home"),
        ("20210101000000", "https://example.org/api/v1/users?page=2&sort=asc"),
        ("20240101000000", "https://example.org/api/v1/users?page=3&sort=desc&debug=1"),
    ],
}

SLOW_BLOCKS = 40
SLOW_ROWS_PER_BLOCK = 3
SLOW_DELAY_S = 0.4


class SlowBlock(httpx.AsyncByteStream):
    def __init__(self, page: int, metadata: bool):
        self.page = page
        self.metadata = metadata

    async def __aiter__(self):
        for i in range(SLOW_ROWS_PER_BLOCK):
            await asyncio.sleep(SLOW_DELAY_S)
            n = self.page * SLOW_ROWS_PER_BLOCK + i
            url = f"https://slow.example.test/page{n}?id={n}"
            row = f"2021{(n % 12) + 1:02d}01000000 200 text/html {url}" if self.metadata else url
            yield (row + "\n").encode()

    async def aclose(self):
        record({"event": "slow_block_closed", "page": self.page})


async def respond(request: httpx.Request) -> httpx.Response:
    params = request.url.params
    record({"event": "request", "url": str(request.url)})
    if request.url.host != "web.archive.org":
        raise httpx.ConnectError("offline fixture: only Wayback is mocked", request=request)
    target = params.get("url", "")
    metadata = "timestamp" in params.get("fl", "")
    if target == "error.example.test":
        raise httpx.ConnectError("Synthetic archive connection failure", request=request)
    if target == "slow.example.test":
        if "showNumPages" in params:
            return httpx.Response(200, text=f"{SLOW_BLOCKS}\n")
        if "page" in params:
            return httpx.Response(200, stream=SlowBlock(int(params["page"]), metadata))
        # auto-mode probe: a non-URL last line is a resumeKey -> block walk
        row = (
            "20210101000000 200 text/html https://slow.example.test/probe?x=1"
            if metadata
            else "https://slow.example.test/probe?x=1"
        )
        return httpx.Response(200, text=f"{row}\n\nslowresumekey\n")
    if target == "many.example.test":
        rows = [("20220101000000", f"https://many.example.test/p{n}?id={n}") for n in range(500)]
    else:
        rows = DATA.get(target, [])
    if "showNumPages" in params:
        return httpx.Response(200, text="1\n")
    text = "".join((f"{ts} 200 text/html {url}\n" if metadata else f"{url}\n") for ts, url in rows)
    return httpx.Response(200, text=text)


def offline_client(*args, **kwargs):
    for key in ("transport", "proxy", "proxies", "mounts"):
        kwargs.pop(key, None)
    kwargs["trust_env"] = False
    return _real_client(*args, transport=httpx.MockTransport(respond), **kwargs)


httpx.AsyncClient = offline_client  # type: ignore[misc]

httpd, token = serve("127.0.0.1", 0)
url = f"http://127.0.0.1:{httpd.server_address[1]}/?t={token}"
url_file = ROOT / "url.txt"
url_file.touch(mode=0o600)
url_file.write_text(url)
print("ready", flush=True)
stop = threading.Event()
signal.signal(signal.SIGTERM, lambda *_: stop.set())
signal.signal(signal.SIGINT, lambda *_: stop.set())
try:
    stop.wait()
finally:
    httpd.shutdown()
    httpd.server_close()
