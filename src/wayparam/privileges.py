# SPDX-License-Identifier: GPL-3.0-only

"""Keep a delegated wayparam from lending its privileges to whoever runs it.

wayparam reads a file the caller names (--list) and writes files where the
caller says (--outdir, or the web UI). A sudo rule meant to allow "just
wayparam" would therefore allow reading and creating files as the target user.
Nothing here needs privileges, so they are given up before any argument is
acted upon.
"""

from __future__ import annotations

import os
import sys


class PrivilegeError(Exception):
    """The process runs with someone else's privileges and cannot shed them."""


_ADVICE = (
    "Run it without sudo. An administrator who really means to use another "
    "account can clear the variable: sudo -u USER env -u {var} wayparam ..."
)


def _invoking_user() -> tuple[str, int] | None:
    """The (variable, uid) recorded by sudo, doas or pkexec, if any.

    Each tool sets its own variable itself, but may be configured to let the
    caller's others through. Disagreement means one of them is forged.
    """
    import pwd

    found: dict[int, str] = {}
    for var in ("SUDO_UID", "PKEXEC_UID", "DOAS_USER"):
        value = os.environ.get(var)
        if not value:
            continue
        try:
            uid = pwd.getpwnam(value).pw_uid if var == "DOAS_USER" else int(value)
        except (KeyError, ValueError):
            raise PrivilegeError(f"cannot tell who is running wayparam: bad {var}") from None
        if uid < 0:
            raise PrivilegeError(f"cannot tell who is running wayparam: bad {var}")
        if uid != 0:
            found.setdefault(uid, var)
    if len(found) > 1:
        raise PrivilegeError(
            f"cannot tell who is running wayparam: {' and '.join(found.values())} disagree"
        )
    return next(((var, uid) for uid, var in found.items()), None)


def _become(uid: int, gid: int, login: str | None = None) -> None:
    """Switch every uid and gid for good, or raise."""
    if login is not None:
        os.initgroups(login, gid)
    # Setting both ids also replaces the saved one. Groups go first: once the
    # uid is gone there is no permission left to change them.
    os.setregid(gid, gid)
    os.setreuid(uid, uid)
    if (os.getuid(), os.geteuid(), os.getgid(), os.getegid()) != (uid, uid, gid, gid):
        raise PrivilegeError("the operating system did not switch user")


def drop_privileges() -> None:
    """Continue as the person who started the process, or raise PrivilegeError.

    A plain root login, a container or a service has no such person behind it
    and is left alone.
    """
    if sys.platform == "win32":
        return

    import pwd

    uid, euid, gid, egid = os.getuid(), os.geteuid(), os.getgid(), os.getegid()
    try:
        if uid != euid or gid != egid:  # started through a set-uid/set-gid wrapper
            _become(uid, gid)
            return
        invoker = _invoking_user()
        if invoker is None:
            return
        var, target = invoker
        if target == euid:
            # "sudo -g GROUP" keeps the user and lends a group.
            if os.environ.get("SUDO_GID", str(egid)) != str(egid):
                raise PrivilegeError(
                    f"refusing to use the group of gid {egid} on behalf of uid {target}. "
                    "Run it without sudo."
                )
            return
        if euid != 0:
            raise PrivilegeError(
                f"refusing to use the account of uid {euid} on behalf of uid {target}. "
                + _ADVICE.format(var=var)
            )
        try:
            entry = pwd.getpwuid(target)
        except KeyError:
            raise PrivilegeError(f"cannot continue as unknown uid {target}") from None
        _become(target, entry.pw_gid, entry.pw_name)
    except OSError as exc:
        raise PrivilegeError(
            f"cannot give up elevated privileges ({exc.strerror}). Run it without sudo."
        ) from exc
    # Whatever is started from here, such as a browser, belongs to them.
    os.environ.update(HOME=entry.pw_dir, USER=entry.pw_name, LOGNAME=entry.pw_name)
    print(f"wayparam: root is not needed, continuing as {entry.pw_name}", file=sys.stderr)
