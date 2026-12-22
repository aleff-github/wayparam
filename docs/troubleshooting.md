# Troubleshooting

## The archive does not answer

wayparam prints the likely cause under the error. The cases differ, and so does
what helps.

### `status=429`: too many requests

The Wayback CDX API allows about **30 requests per minute for each IP address**,
counting every program and person behind the same address or VPN. Internet
Archive staff [asked client authors](https://github.com/edgi-govdata-archiving/wayback/issues/205)
to default to 80% of that, which is what wayparam does (`--rps 0.4`).

After a 429 wayparam holds back all requests for the time the archive asks, or
one minute, and tries once more. If that fails it stops, on purpose: clients that
ignore 429s for more than a minute are
[blocked at the firewall for an hour](https://github.com/edgi-govdata-archiving/wayback/issues/137),
and the time doubles with each repetition.

Wait a few minutes, close other tools that use the archive, lower `--rps`, and
do not start wayparam in a loop: the limit is kept within one run, so pass all
domains together with `-l`.

### `status=503`: overloaded or offline

Not a block. The page behind this status reads "Internet Archive services are
temporarily offline", and it can alternate with normal answers while the service
is under load. Changing VPN or settings does not help: try again later, or use
`--source commoncrawl` meanwhile.

On **Common Crawl** the same status also means "slow down": lower `--cc-rps`.

### `status=504` or `ReadTimeout`: query too slow

The gateway gives up after 60 seconds. wayparam then reads the result in smaller
blocks by itself; if that fails too, narrow the query with `--from` / `--to`,
leave out `--include-subdomains`, or lower `--block-size`.

### `ConnectTimeout` or `ConnectError`: no connection

If the archive answered 429 shortly before, this is most likely the firewall
block described above: wait at least an hour, without retrying. Otherwise check
the network, or a VPN/proxy whose exit address is blocked. Name resolution and
TLS problems (a corporate proxy inspecting traffic, a wrong clock) are reported
as such.

### `status=403`: refused

Either the address is refused, often that of a VPN or proxy exit, or the site is
excluded from the Wayback Machine, which wayparam tells apart when the archive
says so. The Internet Archive handles mistaken blocks at info@archive.org.
Common Crawl asks blocked addresses to [wait 24 hours](https://commoncrawl.org/faq).

### `status=400`: rejected query

Check `--from`, `--to` and `--filter`. It is reported at once, without retries.

## "refusing to use the account of uid ..." or "root is not needed"

wayparam was started through `sudo`, `doas` or `pkexec`. Run it as yourself: see
[Security & ethics](security-ethics.md#other-users-of-the-same-machine).

## "refusing to write through a symbolic link"

A result file with that name exists in the output directory but is a link. If
you created it, remove it or choose another `--outdir`; the directory itself may
be a link.

## Output looks empty

Possible causes:
- `--all-urls` is NOT set (default is only URLs with query params)
- domain has few archived URLs with query strings
- filtering removes most URLs (extension blacklist/regex too strict)

Try:
```bash
wayparam -d example.com --all-urls
```

or relax filters.

## JSONL output parsing issues

Ensure you are using `--format jsonl`. Each line is a standalone JSON object.

Example:
```bash
wayparam -d example.com --stdout --no-files --format jsonl | jq .
```
