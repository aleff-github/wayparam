# SPDX-License-Identifier: GPL-3.0-only

import pytest


@pytest.fixture(autouse=True)
def _no_inherited_elevation(monkeypatch):
    """The suite must behave the same when a package build runs under sudo."""
    for var in ("SUDO_UID", "SUDO_GID", "PKEXEC_UID", "DOAS_USER"):
        monkeypatch.delenv(var, raising=False)


@pytest.fixture(autouse=True)
def _no_real_pacing(request, monkeypatch):
    """The default rate limit is per process; do not let tests wait for it."""
    from wayparam import ratelimit

    monkeypatch.setattr(ratelimit, "_shared", {})
    if request.module.__name__.rpartition(".")[2] in (
        "test_ratelimit",
        "test_limits",
        "test_httpx_transport",
    ):
        return

    async def immediately(self):
        return None

    monkeypatch.setattr(ratelimit.RateLimiter, "wait", immediately)
