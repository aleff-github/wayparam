# SPDX-License-Identifier: GPL-3.0-only

"""Entry point for the wayparam web UI (`wayparam-gui`)."""

from __future__ import annotations

import argparse
import ipaddress
import logging
import os
import sys
import tempfile
import threading
import webbrowser
from contextlib import suppress
from pathlib import Path

from .. import __version__
from ..privileges import PrivilegeError, drop_privileges
from .peer import can_identify_peers
from .server import format_http_authority, serve

log = logging.getLogger("wayparam.gui")

__all__ = ["main"]


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="wayparam-gui",
        description="Serve the wayparam web UI on the loopback interface.",
    )
    p.add_argument("--host", default="127.0.0.1", help="Bind address (default: 127.0.0.1).")
    p.add_argument("--port", type=int, default=8765, help="Bind port, 0 to pick a free one.")
    p.add_argument("--no-browser", action="store_true", help="Do not open a browser.")
    p.add_argument("-v", "--verbose", action="count", default=0, help="Increase log verbosity.")
    p.add_argument("--version", action="version", version=f"wayparam-gui {__version__}")
    return p


def _open_browser(url: str) -> None:
    """Best effort: a confined snap cannot reach the host browser, and a
    headless or SSH session has none. The URL is on stderr either way."""
    try:
        webbrowser.open(url)
    except Exception:  # noqa: BLE001
        log.debug("could not open a browser", exc_info=True)


def _redirect_file(url: str) -> Path:
    """A file only this user can read, which forwards the browser to `url`."""
    fd, name = tempfile.mkstemp(prefix="wayparam-", suffix=".html")  # created 0600
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(f'<!doctype html><meta http-equiv="refresh" content="0; url={url}">\n')
    return Path(name)


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    if argv is None:
        try:
            drop_privileges()
        except PrivilegeError as exc:
            parser.error(str(exc))
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG
        if args.verbose >= 2
        else logging.INFO
        if args.verbose
        else logging.WARNING,
        format="%(levelname)s %(message)s",
    )

    if args.host not in ("127.0.0.1", "::1", "localhost"):
        # The UI performs outbound requests for whoever can reach it, so it is
        # deliberately awkward to expose beyond the machine it runs on.
        print(
            f"Refusing to bind {args.host}: the wayparam UI is loopback-only. "
            "Use SSH port forwarding to reach it from another machine.",
            file=sys.stderr,
        )
        return 2

    try:
        httpd, token = serve(args.host, args.port)
    except OSError as exc:
        print(f"Cannot listen on {args.host}:{args.port}: {exc}", file=sys.stderr)
        return 1

    # The address actually bound, never the name: "localhost" may resolve to ::1
    # in the browser, where another user could be listening for the token.
    address, port = str(httpd.server_address[0]), int(httpd.server_address[1])
    if not ipaddress.ip_address(address).is_loopback:
        httpd.shutdown()
        httpd.server_close()
        print(f"Refusing to serve: {args.host} resolves to {address}.", file=sys.stderr)
        return 2

    if hasattr(os, "geteuid") and os.geteuid() == 0:
        print(
            "Warning: running as root. Everything the web UI saves is written as root.",
            file=sys.stderr,
        )

    origin = f"http://{format_http_authority(address, port)}"
    url = f"{origin}/?t={token}"
    print(f"wayparam UI: {url}", file=sys.stderr)
    print("The token in that URL is required; press Ctrl+C to stop.", file=sys.stderr)

    redirect: Path | None = None
    launch_url: str | None = None
    if not args.no_browser:
        # Not the URL above: a browser's command line is readable by every user
        # of the machine. The launch link is useless to them, because the server
        # checks who is connecting; where it cannot, the token goes in a file.
        if can_identify_peers():
            launch_url = origin + httpd.new_launch_path()
        else:
            with suppress(OSError):  # no usable temporary directory
                redirect = _redirect_file(url)
                launch_url = redirect.as_uri()
    if launch_url is not None:
        threading.Timer(0.3, _open_browser, args=(launch_url,)).start()

    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        print(file=sys.stderr)
        return 130
    finally:
        httpd.shutdown()
        if redirect is not None:
            with suppress(OSError):
                redirect.unlink()
    return 0
