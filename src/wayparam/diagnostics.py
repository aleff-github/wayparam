# SPDX-License-Identifier: GPL-3.0-only

"""Why an archive request failed, and what the user can do about it.

An archive that says "slow down", one that is offline and a query that is too
expensive all look like "it does not work", but call for opposite reactions.

What is known about the Wayback CDX API, as of December 2026:

* About 30 requests per minute per IP address. Internet Archive staff asked
  client authors to default to 80% of that.
  https://github.com/edgi-govdata-archiving/wayback/issues/205
* Going over answers 429. Ignoring 429s for more than a minute gets the address
  blocked at the firewall for an hour, doubling on each repetition.
  https://github.com/edgi-govdata-archiving/wayback/issues/137
* 503 is not aimed at the client: its page reads "Internet Archive services are
  temporarily offline". 504 after 60 seconds is the gateway giving up on a query
  that was too slow.

Common Crawl documents 503 as "slow down" and asks blocked addresses to wait 24
hours: https://commoncrawl.org/faq
"""

from __future__ import annotations

import socket
import ssl
import textwrap
from typing import Literal, NamedTuple

import httpx

#: Requests per second: 80% of the 30 per minute that Wayback allows.
WAYBACK_DEFAULT_RPS = 0.4
WAYBACK_MAX_RPS = 0.5

Reason = Literal[
    "rate_limited",
    "overloaded",
    "too_slow",
    "unreachable",
    "dns",
    "tls",
    "proxy",
    "interrupted",
    "refused",
    "excluded",
    "rejected",
    "redirected",
]


class HttpRequestError(RuntimeError):
    """An archive request that failed for good."""

    def __init__(
        self,
        message: str,
        *,
        url: str = "",
        status: int | None = None,
        reason: Reason | None = None,
        retry_after: float | None = None,
    ):
        super().__init__(message)
        self.url = url
        self.status = status
        self.reason = reason
        #: Seconds the service asked to wait, when that is too long to do so.
        self.retry_after = retry_after


def reason_for_status(status: int, body: str = "") -> Reason:
    if status == 429:
        return "rate_limited"
    if status in (408, 504):
        return "too_slow"
    if status >= 500 or status == 425:
        return "overloaded"
    if "AccessControlException" in body:
        return "excluded"
    return "refused" if status in (401, 403, 451) else "rejected"


def _causes(exc: BaseException | None) -> list[BaseException]:
    chain: list[BaseException] = []
    while exc is not None and exc not in chain:
        chain.append(exc)
        exc = exc.__cause__ or exc.__context__
    return chain


def reason_for_exception(exc: Exception) -> Reason:
    if isinstance(exc, httpx.ProxyError):
        return "proxy"
    if isinstance(exc, (httpx.ReadTimeout, httpx.WriteTimeout, httpx.PoolTimeout)):
        return "too_slow"
    if isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout)):
        causes = _causes(exc)
        if any(isinstance(c, ssl.SSLError) for c in causes) or "CERTIFICATE_VERIFY" in str(exc):
            return "tls"
        if any(isinstance(c, socket.gaierror) for c in causes):
            return "dns"
        return "unreachable"
    return "interrupted"


class Advice(NamedTuple):
    """What a user needs to know about one kind of failure."""

    #: Plain-language summary, also shown while waiting to try again.
    summary: str
    why: str
    steps: tuple[str, ...]


_WAYBACK: dict[Reason, Advice] = {
    "rate_limited": Advice(
        "too many requests",
        "The Wayback Machine allows about 30 index requests per minute for each IP address, "
        "counting every program and person behind the same address or VPN. wayparam stopped on "
        "purpose: addresses that ignore this answer get blocked for an hour or more.",
        (
            "Wait a few minutes before running it again.",
            "Close other tools that use the archive, or leave a VPN shared with many people.",
            "Keep --rps at 0.4 or lower.",
            "Pass many domains together with -l FILE instead of starting wayparam in a loop.",
        ),
    ),
    "overloaded": Advice(
        "the service is overloaded or offline",
        "The problem is on the Internet Archive's side. You are not blocked: too many requests "
        "would be answered with status 429 instead.",
        (
            "Try again later. Changing VPN or settings does not help.",
            "If it answers now and then, raise --retries, for example --retries 8.",
            "Meanwhile, --source commoncrawl searches another archive.",
        ),
    ),
    "too_slow": Advice(
        "no answer in time",
        "The Wayback Machine gives up on a query after 60 seconds. Either it is under heavy load, "
        "or the query covers too much. You are not blocked.",
        (
            "Narrow the search with --from and --to, for example --from 2020 --to 2021.",
            "Leave out --include-subdomains, or search one subdomain at a time.",
            "Lower --block-size, for example --block-size 3.",
            "Or simply try again later.",
        ),
    ),
    "unreachable": Advice(
        "no connection",
        "web.archive.org did not accept a connection. If it answered status 429 shortly before, "
        "your IP address is probably blocked at its firewall, for an hour the first time and "
        "longer after each repetition. Otherwise the cause is the network, or a VPN or proxy "
        "whose address is blocked.",
        (
            "Open https://web.archive.org in a browser on the same network. If that fails too, "
            "the problem is not wayparam.",
            "If you were sent a 429, wait at least an hour.",
            "Try without VPN or proxy, or with another one.",
        ),
    ),
    "refused": Advice(
        "access refused",
        "The Wayback Machine does not accept requests from this address. This often happens with "
        "VPN and proxy addresses.",
        (
            "Try without VPN or proxy, or with another one.",
            "If you think it is a mistake, write to info@archive.org with your IP address.",
        ),
    ),
    "excluded": Advice(
        "this site is excluded from the archive",
        "The Wayback Machine does not show this site, at its owner's request or by policy. "
        "Other sites are not affected.",
        ("No setting changes this, but --source commoncrawl may have the site.",),
    ),
}

_COMMON_CRAWL: dict[Reason, Advice] = {
    "rate_limited": Advice(
        "too many requests",
        "The Common Crawl index is a single shared server and asked to slow down.",
        ("Wait a few minutes before running it again.", "Lower --cc-rps, for example 0.5."),
    ),
    "overloaded": Advice(
        "the service is overloaded, or asks to slow down",
        "Common Crawl uses status 503 for both. Its index is a single shared server.",
        ("Try again later.", "Lower --cc-rps, for example 0.5."),
    ),
    "too_slow": Advice(
        "no answer in time",
        "The Common Crawl index is under heavy load, or the query covers too much.",
        (
            "Lower --cc-page-size, for example 1.",
            "Leave out --include-subdomains.",
            "Or simply try again later.",
        ),
    ),
    "unreachable": Advice(
        "no connection",
        "index.commoncrawl.org did not accept a connection. The cause may be the network, or a "
        "temporary block of your IP address after many requests.",
        ("Check the network, and any VPN or proxy.", "If you were blocked, wait 24 hours."),
    ),
    "refused": Advice(
        "access refused",
        "Common Crawl usually answers this way when it has blocked an IP address after too many "
        "requests.",
        ("Wait 24 hours, as they ask, before trying again.", "Then use a lower --cc-rps."),
    ),
}

_ANY: dict[Reason, Advice] = {
    "dns": Advice(
        "the archive's address could not be found",
        "The name lookup (DNS) failed, so nothing was sent to the archive.",
        ("Check that this computer is online.", "Check the DNS settings, or those of the VPN."),
    ),
    "tls": Advice(
        "the secure connection could not be verified",
        "The certificate received is not one this computer trusts for the archive. Something is "
        "probably intercepting the connection: a corporate proxy, an antivirus, or the login page "
        "of a public Wi-Fi. No request was sent.",
        (
            "Log in to the Wi-Fi network, or try another network.",
            "Check that the date and time of this computer are right.",
            "Behind a corporate proxy, set SSL_CERT_FILE to the company's certificates.",
        ),
    ),
    "proxy": Advice(
        "the proxy did not work",
        "The connection to the proxy failed, or the proxy refused it. The archive is not involved.",
        ("Check the address and credentials given with --proxy or HTTPS_PROXY.",),
    ),
    "interrupted": Advice(
        "the connection was cut",
        "The transfer stopped halfway. This is usually temporary.",
        ("Try again.", "If it keeps happening, lower --block-size or --cc-page-size."),
    ),
    "rejected": Advice(
        "the archive did not accept the query",
        "The request reached the archive, which found something wrong in it.",
        (
            "Check --from and --to: digits only, such as 2020 or 20200131.",
            "Check --filter, --cc-filter and --cc-index.",
        ),
    ),
    "redirected": Advice(
        "the answer pointed somewhere else",
        "The request was redirected outside the archive, and wayparam did not follow. A proxy or "
        "the login page of a public Wi-Fi may be answering in the archive's place.",
        ("Open https://web.archive.org in a browser and log in to the network if asked.",),
    ),
}


def advice_for(reason: Reason, url: str) -> Advice:
    specific = _COMMON_CRAWL if "commoncrawl.org" in url else _WAYBACK
    return specific.get(reason) or _ANY.get(reason) or _WAYBACK["overloaded"]


def _duration(seconds: float) -> str:
    return f"{seconds / 60:.0f} minutes" if seconds >= 120 else f"{seconds:.0f} seconds"


def explain(exc: BaseException) -> str | None:
    """What happened, why, and what to do, or None when there is nothing to add."""
    for cause in _causes(exc):
        if isinstance(cause, HttpRequestError) and cause.reason is not None:
            advice = advice_for(cause.reason, cause.url)
            service = "Common Crawl" if "commoncrawl.org" in cause.url else "Wayback Machine"
            status = f" (status {cause.status})" if cause.status else ""
            steps = advice.steps
            if cause.retry_after:  # more precise than the general "wait a few minutes"
                wait = _duration(cause.retry_after)
                steps = (f"Wait {wait} before running it again: the archive asks so.", *steps[1:])
            lines = [f"{service}: {advice.summary}{status}", "", *textwrap.wrap(advice.why, 78), ""]
            lines.append("What you can do:")
            for step in steps:
                lines += textwrap.wrap(step, 78, initial_indent="  - ", subsequent_indent="    ")
            return "\n".join(lines)
    return None


def explanations(errors: list[tuple[str, Exception]]) -> list[str]:
    """Each distinct explanation once, however many domains it applies to."""
    found = (explain(exc) for _, exc in errors)
    return list(dict.fromkeys(text for text in found if text))
