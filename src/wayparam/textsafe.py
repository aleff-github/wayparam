# SPDX-License-Identifier: GPL-3.0-only

"""Neutralize control characters coming from archive data.

Anyone can get a URL of their choosing archived for a domain, so everything an
index returns is untrusted. Two things must not reach the output verbatim:
terminal escape sequences (ESC, but also the one-byte C1 forms) and characters
that end a line or a TAB-separated field, which would let one archived URL
forge extra records. Bidirectional controls are included because they make a
line read differently from what it contains.
"""

from __future__ import annotations

import re
from urllib.parse import quote

_UNSAFE = re.compile(
    r"[\x00-\x1f\x7f-\x9f\u061c\u200e\u200f\u2028-\u202e\u2066-\u2069\ud800-\udfff]"
)


def escape_controls(text: str) -> str:
    """Percent-encode unsafe characters, leaving any other text untouched."""
    # Every unsafe character is non-printable, and isprintable() runs in C.
    if text.isprintable():
        return text
    # A Common Crawl JSON row can carry a lone surrogate, which strict UTF-8
    # refuses to encode.
    return _UNSAFE.sub(lambda m: quote(m.group(), safe="", errors="surrogatepass"), text)


def escape_json_controls(line: str) -> str:
    """Same guarantee for serialized JSON, using escapes that decode losslessly.

    json.dumps(ensure_ascii=False) already escapes U+0000-U+001F only.
    """
    if line.isprintable():
        return line
    return _UNSAFE.sub(lambda m: f"\\u{ord(m.group()):04x}", line)
