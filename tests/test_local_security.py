# SPDX-License-Identifier: GPL-3.0-only

"""Another user of the same machine must not gain anything through wayparam.

They may be allowed to run it as someone else (sudo), may control the output
directory, and can always reach the loopback interface and read /proc.
"""

from __future__ import annotations

import os
import socket
import stat
import subprocess
import sys
from pathlib import Path

import pytest

import wayparam.gui as gui_pkg
from wayparam import cli, privileges
from wayparam.gui import peer, server
from wayparam.output import open_outfile
from wayparam.privileges import PrivilegeError, drop_privileges

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="POSIX users and links")
linux_only = pytest.mark.skipif(not peer.can_identify_peers(), reason="needs /proc/net/tcp")


# ---- result files ---------------------------------------------------------


@posix_only
@pytest.mark.parametrize("kind", ["symlink", "dangling", "hardlink", "fifo"])
def test_a_planted_result_file_is_refused_and_its_target_untouched(tmp_path, kind):
    victim = tmp_path / "victim"
    if kind != "dangling":
        victim.write_text("precious")
    planted = tmp_path / "example.com.txt"
    if kind == "hardlink":
        os.link(victim, planted)
    elif kind == "fifo":
        os.mkfifo(planted)
    else:
        planted.symlink_to(victim)

    with pytest.raises(OSError):
        open_outfile(planted)
    assert not victim.exists() if kind == "dangling" else victim.read_text() == "precious"


def test_an_ordinary_result_file_is_replaced(tmp_path):
    path = tmp_path / "new" / "example.com.txt"
    for text in ("a longer first run\n", "short\n"):
        with open_outfile(path) as fh:
            fh.write(text)
        assert path.read_bytes() == text.encode()


@posix_only
def test_the_source_summary_writer_uses_the_same_guard(tmp_path):
    from wayparam.config import RunConfig
    from wayparam.source_analysis import (
        SourceSummary,
        SourceSummaryRunResult,
        write_source_summary_files,
    )

    victim = tmp_path / "victim"
    victim.write_text("precious")
    (tmp_path / "e.com.sources.txt").symlink_to(victim)
    summary = SourceSummary("e.com", ("wayback",), 0, 0, {"wayback": 0}, {"wayback": 0}, 0, 0)
    with pytest.raises(OSError, match="symbolic link"):
        write_source_summary_files(
            SourceSummaryRunResult(summaries={"e.com": summary}),
            RunConfig(domains=["e.com"], outdir=tmp_path),
        )
    assert victim.read_text() == "precious"


# ---- delegated privileges -------------------------------------------------


@pytest.fixture
def ids(monkeypatch):
    """Pretend to run with the given ids and record the switch."""
    became = []

    def pretend(uid, euid):
        for name, value in (("getuid", uid), ("geteuid", euid), ("getgid", uid), ("getegid", euid)):
            monkeypatch.setattr(privileges.os, name, lambda value=value: value)
        return became

    monkeypatch.setattr(
        privileges, "_become", lambda uid, gid, login=None: became.append((uid, gid, login))
    )
    # Restored afterwards: a successful switch rewrites them.
    for var in ("HOME", "USER", "LOGNAME"):
        monkeypatch.setenv(var, "before")
    return pretend


@posix_only
@pytest.mark.parametrize("var", ["SUDO_UID", "PKEXEC_UID"])
def test_root_through_sudo_continues_as_the_caller(ids, monkeypatch, var):
    import pwd

    entry = next(e for e in pwd.getpwall() if e.pw_uid != 0)
    became = ids(0, 0)
    monkeypatch.setenv(var, str(entry.pw_uid))
    drop_privileges()
    login = pwd.getpwuid(entry.pw_uid)
    assert became == [(login.pw_uid, login.pw_gid, login.pw_name)]
    assert os.environ["HOME"] == login.pw_dir


@posix_only
def test_an_unknown_caller_is_refused(ids, monkeypatch):
    became = ids(0, 0)
    monkeypatch.setenv("SUDO_UID", "3999999999")
    with pytest.raises(PrivilegeError, match="unknown uid"):
        drop_privileges()
    assert became == []


@posix_only
def test_a_borrowed_group_is_refused(ids, monkeypatch):
    """sudo -g shadow: the uid is the caller's own, the group is not."""
    ids(1000, 1000)
    monkeypatch.setenv("SUDO_UID", "1000")
    monkeypatch.setenv("SUDO_GID", "1000")
    drop_privileges()
    monkeypatch.setattr(privileges.os, "getgid", lambda: 42)
    monkeypatch.setattr(privileges.os, "getegid", lambda: 42)
    with pytest.raises(PrivilegeError, match="group of gid 42"):
        drop_privileges()


@posix_only
def test_a_set_uid_wrapper_is_shed(ids):
    became = ids(1000, 0)
    drop_privileges()
    assert became == [(1000, 1000, None)]


@posix_only
@pytest.mark.parametrize(("uid", "env"), [(0, None), (0, "0"), (1000, None), (1000, "1000")])
def test_a_process_nobody_delegated_is_left_alone(ids, monkeypatch, uid, env):
    became = ids(uid, uid)
    if env is not None:
        monkeypatch.setenv("SUDO_UID", env)
    drop_privileges()
    assert became == []


@posix_only
def test_another_unprivileged_account_is_not_lent(ids, monkeypatch):
    ids(1001, 1001)
    monkeypatch.setenv("SUDO_UID", "1000")
    with pytest.raises(PrivilegeError, match="on behalf of uid 1000"):
        drop_privileges()


@posix_only
@pytest.mark.parametrize(
    "env",
    [
        {"SUDO_UID": "nobody-knows"},
        {"SUDO_UID": "-1"},
        {"DOAS_USER": "no-such-user-here"},
        {"SUDO_UID": "1000", "PKEXEC_UID": "1001"},
    ],
)
def test_unclear_or_conflicting_callers_are_refused(ids, monkeypatch, env):
    became = ids(0, 0)
    for var, value in env.items():
        monkeypatch.setenv(var, value)
    with pytest.raises(PrivilegeError, match="cannot tell who"):
        drop_privileges()
    assert became == []


@posix_only
def test_failing_to_switch_is_fatal(ids, monkeypatch):
    import pwd

    ids(0, 0)
    other = next(e for e in pwd.getpwall() if e.pw_uid != 0)
    monkeypatch.setenv("SUDO_UID", str(other.pw_uid))

    def denied(*_args, **_kw):
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(privileges, "_become", denied)
    with pytest.raises(PrivilegeError, match="cannot give up"):
        drop_privileges()


@pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() != 0, reason="needs root")
def test_dropped_privileges_cannot_be_regained():
    code = (
        "import os\n"
        "from wayparam.privileges import drop_privileges\n"
        "drop_privileges()\n"
        "assert os.getresuid() == (65534,) * 3, os.getresuid()\n"
        "assert 0 not in (*os.getresgid(), *os.getgroups())\n"
        "for regain in (os.setuid, os.seteuid, os.setgid):\n"
        "    try: regain(0)\n"
        "    except PermissionError: pass\n"
        "    else: raise SystemExit('regained root')\n"
    )
    env = {**os.environ, "SUDO_UID": "65534"}
    subprocess.run([sys.executable, "-c", code], env=env, check=True)


@pytest.mark.parametrize("main", [cli.main, gui_pkg.main])
def test_commands_drop_privileges_before_using_any_argument(main, monkeypatch, capsys):
    def refuse():
        raise PrivilegeError("not with these privileges")

    module = cli if main is cli.main else gui_pkg
    monkeypatch.setattr(module, "drop_privileges", refuse)
    monkeypatch.setattr(sys, "argv", ["wayparam", "--list", "/does/not/matter"])
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 2
    assert "not with these privileges" in capsys.readouterr().err


# ---- who is connecting to the web UI --------------------------------------


@linux_only
def test_our_own_connection_is_recognized():
    for family, host in ((socket.AF_INET, "127.0.0.1"), (socket.AF_INET6, "::1")):
        try:
            listener = socket.create_server((host, 0), family=family)
        except OSError:
            continue  # no IPv6 here
        with listener, socket.create_connection(listener.getsockname()[:2]) as client:
            conn, address = listener.accept()
            with conn:
                assert peer.peer_is_trusted(address, conn.getsockname()) is True
                assert client.getpeername() == listener.getsockname()


def _table(tmp_path, monkeypatch, *rows):
    path = tmp_path / "tcp"
    path.write_text("header\n" + "".join(rows))
    monkeypatch.setattr(peer, "_TABLES", (str(path),))


def _row(local, uid, state="01"):
    return f"0: {local} 0100007F:1F90 {state} 0:0 0:0 0 {uid} 0 1\n"


@posix_only
@pytest.mark.skipif(sys.byteorder != "little", reason="fixture is little-endian")
@pytest.mark.parametrize("local", ["0100007F:9C40", "0000000000000000FFFF00000100007F:9C40"])
def test_peer_ownership_rules(tmp_path, monkeypatch, local):
    monkeypatch.setattr(peer.os, "geteuid", lambda: 1000)
    remote = "0100007F:1F90"
    if len(local) > 13:  # an IPv6 socket reaching us through a mapped address
        remote = "0000000000000000FFFF00000100007F:1F90"
    client, listener = ("127.0.0.1", 40000), ("127.0.0.1", 8080)
    for uid, state, expected in (
        (1000, "01", True),
        (1000, "04", True),
        (0, "01", True),
        (0, "06", False),  # closed by its owner, whoever that was
        (1001, "01", False),
    ):
        _table(tmp_path, monkeypatch, _row(local, uid, state).replace("0100007F:1F90", remote))
        assert peer.peer_is_trusted(client, listener) is expected
    _table(tmp_path, monkeypatch)
    assert peer.peer_is_trusted(client, listener) is None


def _get(port, target):
    with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
        head = f"GET {target} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\n\r\n"
        sock.sendall(head.encode())
        data = b""
        while chunk := sock.recv(65536):
            data += chunk
    return data.decode()


@pytest.mark.parametrize(("trusted", "page", "launch"), [(False, 403, 403), (None, 200, 403)])
def test_other_users_are_refused_even_with_the_token(monkeypatch, trusted, page, launch):
    monkeypatch.setattr(server, "peer_is_trusted", lambda *_: trusted)
    httpd, token = server.serve("127.0.0.1", 0)
    try:
        port = httpd.server_address[1]
        assert _get(port, f"/?t={token}").startswith(f"HTTP/1.1 {page} ")
        answer = _get(port, httpd.new_launch_path())
        assert answer.startswith(f"HTTP/1.1 {launch} ")
        assert token not in answer
    finally:
        httpd.shutdown()
        httpd.server_close()


# ---- how the browser is opened --------------------------------------------


class _Threading:
    """threading, but the browser timer only records and Ctrl+C is immediate."""

    def __init__(self, seen):
        import threading

        self._real = threading
        self._seen = seen

    def __getattr__(self, name):
        return getattr(self._real, name)

    def Timer(self, _delay, _fn, args):  # noqa: N802
        self._seen.extend(args)
        return self

    def Event(self):  # noqa: N802
        return self

    def start(self):
        pass

    def wait(self):
        raise KeyboardInterrupt


def test_without_peer_checks_the_token_travels_in_a_private_file(monkeypatch, capsys, tmp_path):
    from urllib.parse import urlsplit
    from urllib.request import url2pathname

    seen = []
    opened = {}
    real = gui_pkg._redirect_file

    def recording(url):
        path = real(url)
        opened.update(text=path.read_text(), mode=stat.S_IMODE(path.stat().st_mode))
        return path

    monkeypatch.setattr(gui_pkg.tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(gui_pkg, "threading", _Threading(seen))
    monkeypatch.setattr(gui_pkg, "can_identify_peers", lambda: False)
    monkeypatch.setattr(gui_pkg, "_redirect_file", recording)
    assert gui_pkg.main(["--port", "0"]) == 130
    token = capsys.readouterr().err.split("?t=")[1].split()[0]
    assert len(seen) == 1 and seen[0].startswith("file:")
    assert token not in seen[0]
    assert token in opened["text"]
    if sys.platform != "win32":
        assert opened["mode"] == 0o600
    assert not Path(url2pathname(urlsplit(seen[0]).path)).exists()


@linux_only
def test_the_browser_is_given_a_launch_link_without_the_token(monkeypatch, capsys):
    seen = []
    monkeypatch.setattr(gui_pkg, "threading", _Threading(seen))
    assert gui_pkg.main(["--port", "0"]) == 130
    token = capsys.readouterr().err.split("?t=")[1].split()[0]
    assert len(seen) == 1 and "/launch?c=" in seen[0]
    assert token not in seen[0]


def test_urls_name_the_bound_address_rather_than_localhost(monkeypatch, capsys):
    """ "localhost" may lead the browser to ::1, where somebody else can listen."""
    monkeypatch.setattr(gui_pkg, "threading", _Threading([]))
    assert gui_pkg.main(["--host", "localhost", "--port", "0", "--no-browser"]) == 130
    err = capsys.readouterr().err
    assert "http://127.0.0.1:" in err
    assert "http://localhost" not in err


def test_a_localhost_that_is_not_loopback_is_refused(monkeypatch, capsys):
    class Elsewhere:
        server_address = ("192.0.2.1", 8765)

        def shutdown(self):
            pass

        server_close = shutdown

    monkeypatch.setattr(gui_pkg, "serve", lambda _h, _p: (Elsewhere(), "t0ken"))
    assert gui_pkg.main(["--host", "localhost"]) == 2
    err = capsys.readouterr().err
    assert "Refusing to serve" in err and "t0ken" not in err
