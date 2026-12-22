# SPDX-License-Identifier: GPL-3.0-only

"""Which local user is on the other end of a loopback connection?

Loopback is shared by everyone on the machine. The kernel knows who owns each
socket, which holds even when a token has leaked.
"""

from __future__ import annotations

import os
import socket
import sys

_TABLES = ("/proc/net/tcp", "/proc/net/tcp6")
_ESTABLISHED = "01"


def _hex_endpoint(packed: bytes, port: int) -> str:
    # The kernel prints addresses as native-endian 32-bit words.
    words = (packed[i : i + 4] for i in range(0, len(packed), 4))
    address = "".join(f"{int.from_bytes(word, sys.byteorder):08X}" for word in words)
    return f"{address}:{port:04X}"


def _endpoint_forms(address: tuple) -> set[str]:
    host, port = address[:2]
    if ":" in host:
        return {_hex_endpoint(socket.inet_pton(socket.AF_INET6, host), port)}
    packed = socket.inet_aton(host)
    # An IPv6 socket may reach an IPv4 listener through a mapped address.
    mapped = b"\0" * 10 + b"\xff\xff" + packed
    return {_hex_endpoint(packed, port), _hex_endpoint(mapped, port)}


def can_identify_peers() -> bool:
    return os.access(_TABLES[0], os.R_OK)


def peer_is_trusted(client: tuple, server: tuple) -> bool | None:
    """True for this user or root, False for anybody else, None when unknown."""
    try:
        local, remote = _endpoint_forms(client), _endpoint_forms(server)
    except (OSError, ValueError):
        return None
    for table in _TABLES:
        try:
            with open(table, encoding="ascii") as fh:
                rows = [line.split() for line in fh]
        except OSError:
            continue
        for row in rows:
            if len(row) > 7 and row[1] in local and row[2] in remote:
                uid = int(row[7])
                # A socket its owner already closed is listed under uid 0.
                return uid == os.geteuid() or (uid == 0 and row[3] == _ESTABLISHED)
    return None
