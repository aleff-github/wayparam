# SPDX-License-Identifier: GPL-3.0-only

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import lru_cache
from urllib.parse import SplitResult, quote_plus, unquote, urlsplit, urlunsplit

from .textsafe import escape_controls

TRACKING_PREFIXES = ("utm_",)
TRACKING_KEYS = {
    "gclid",
    "fbclid",
    "msclkid",
    "igshid",
    "mc_cid",
    "mc_eid",
    "ref",
    "ref_src",
    "yclid",
    "gbraid",
    "wbraid",
    "twclid",
}

# What urlsplit drops from a URL on current Python versions, applied here so
# that every supported version agrees on it.
_C0_AND_SPACE = "".join(map(chr, range(0x21)))
_DROP_TAB_NEWLINE = {ord(c): None for c in "\t\r\n"}


@dataclass(frozen=True)
class NormalizeOptions:
    placeholder: str = "FUZZ"
    keep_values: bool = False
    only_params: bool = True
    drop_tracking: bool = True
    drop_empty: bool = True
    sort_params: bool = True


def _is_tracking_key(k: str) -> bool:
    k_l = k.lower()
    return k_l in TRACKING_KEYS or k_l.startswith(TRACKING_PREFIXES)


_DEFAULT_PORTS = {("http", 80), ("https", 443)}


def clean_url(url: str) -> str:
    """Strip a raw archived URL and percent-encode its control characters."""
    url = url.strip()
    if url.isprintable():
        return url
    return escape_controls(url.strip(_C0_AND_SPACE).translate(_DROP_TAB_NEWLINE))


def _decode(component: str) -> str:
    if "+" in component:
        component = component.replace("+", " ")
    return unquote(component) if "%" in component else component


def query_names(query: str) -> set[str]:
    """Decoded parameter names, as parse_qsl(keep_blank_values=True) sees them.

    Values are never decoded: nothing that needs only the names should pay for
    them, and they are usually the longest part of a query.
    """
    return {_decode(field.partition("=")[0]) for field in query.split("&") if field}


_SAFE_NAME = re.compile(r"[A-Za-z0-9_.~-]*")


def _quote(component: str) -> str:
    # Most parameter names need no quoting, and quote_plus is slow to say so.
    return component if _SAFE_NAME.fullmatch(component) else quote_plus(component)


# Archive indexes are sorted by host, so consecutive rows nearly always share
# one. The cache is small on purpose: hosts are untrusted and may be long.
@lru_cache(maxsize=256)
def _normalize_netloc(scheme: str, netloc: str) -> str | None:
    """Lower-case the host and drop a default port; None when unusable."""
    parts = SplitResult("", netloc, "", "", "")
    try:
        host = parts.hostname
        port = parts.port
    except ValueError:
        return None
    if not host:
        return None

    # urllib.parse already separates bracketed IPv6 literals from ports.
    # Splitting netloc on ":" breaks because ":" is part of an IPv6 host.
    host = host.lower()
    out = f"[{host}]" if ":" in host else host
    if port is not None and (scheme, port) not in _DEFAULT_PORTS:
        out += f":{port}"

    userinfo = netloc.rpartition("@")[0]
    return f"{userinfo}@{out}" if userinfo else out


def canonicalize_url(url: str, opt: NormalizeOptions) -> str | None:
    """
    Returns a canonicalized URL or None if filtered out by only_params / drop_empty.

    - removes fragments
    - normalizes default ports
    - sorts params
    - percent-encodes control characters
    - optionally drops tracking params
    - optionally masks values
    """
    try:
        parts = urlsplit(clean_url(url))
    except ValueError:
        return None
    return _canonicalize_parts(parts, opt)


def _canonicalize_parts(parts: SplitResult, opt: NormalizeOptions) -> str | None:
    if opt.only_params and not parts.query:
        return None

    scheme = parts.scheme.lower()
    if not scheme or not parts.netloc:
        return None
    netloc = _normalize_netloc(scheme, parts.netloc)
    if netloc is None:
        return None

    # Deduplicate after masking, preserving the first occurrence of each pair.
    pairs: dict[tuple[str, str], None] = {}
    for field in parts.query.split("&"):
        if not field:
            continue
        name, _, value = field.partition("=")
        name = _decode(name)
        if opt.drop_tracking and _is_tracking_key(name):
            continue
        if opt.drop_empty and not name.strip():
            continue
        pairs[(name, _decode(value) if opt.keep_values else opt.placeholder)] = None

    if opt.only_params and not pairs:
        return None

    out = list(pairs)
    if opt.sort_params and len(out) > 1:
        out.sort(key=lambda kv: (kv[0].lower(), kv[0], kv[1]))

    if opt.keep_values:
        query = "&".join([f"{_quote(k)}={_quote(v)}" for k, v in out])
    else:
        masked = "=" + quote_plus(opt.placeholder)
        query = "&".join([_quote(k) + masked for k, _ in out])

    return urlunsplit((scheme, netloc, parts.path or "/", query, ""))
