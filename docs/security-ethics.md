# Security & ethics

wayparam is designed as an OSINT collection tool.

- It queries the Internet Archive (Wayback CDX).
- It does not actively scan or crawl target domains.

Nevertheless, how you use collected URLs matters:
- respect laws and policies in your jurisdiction
- avoid unauthorized testing of systems you do not own or have permission to assess
- be mindful of privacy (parameter values can contain identifiers)

Defaults are chosen to be safer:
- values are replaced with a placeholder unless you explicitly request `--keep-values`
- tracking parameters are dropped by default

Only parameter values are masked. Credentials archived in the URL itself
(`https://user:password@host/`) and identifiers in the path are kept: review the
output before sharing it.

## Archive data is untrusted

Anyone can get a URL of their choosing archived for any domain, so wayparam does
not trust what an index returns:

- control characters, terminal escape sequences, line separators and
  bidirectional controls are percent-encoded in URLs and TXT fields, and written
  as `\uXXXX` escapes in JSONL. One archived URL cannot drive your terminal or
  forge extra records
- only HTTPS requests to `archive.org` and `commoncrawl.org` hosts are made;
  redirects and endpoints pointing elsewhere are refused
- rows and co-occurrence pairs are bounded, so a crafted URL cannot exhaust
  memory

The output still consists of URLs chosen by third parties. Treat it as untrusted
input for whatever consumes it next, in particular shell commands.

## Other users of the same machine

wayparam needs no privileges. It reads the file named by `--list` and writes
where `--outdir` says, so running it with someone else's privileges would lend
them to the caller. Therefore:

- started as root through `sudo`, `doas` or `pkexec`, it continues as the
  calling user before reading or writing anything. If that is impossible, for
  instance in a sandbox that forbids it, it refuses to run
- started through them as another unprivileged account, or with a borrowed group
  (`sudo -g`), it refuses to run
- result files are not written through symbolic links, hard links or special
  files, which somebody else could have planted in the output directory
- on Linux, the web UI refuses connections from other users even if they have
  the token

An administrator who really wants to run it as a service account can clear the
variable that identifies the caller: `sudo -u scanner env -u SUDO_UID wayparam ...`.
A `sudo` rule limited to wayparam does not allow that command. Do not add rules
that allow `env`, `python3`, or wayparam together with `SETENV`.

What wayparam cannot protect you from:

- a root login, cron job or service is not a delegated run and keeps its
  privileges. Do not point `--outdir` at a directory other users control: they
  can replace the directory itself with a link
- command lines are visible to other users. Pass proxy credentials through the
  `HTTPS_PROXY` environment variable instead of `--proxy`
- result files follow your umask, which usually makes them readable by others.
  Use `umask 077` when the target list or `--keep-values` output is sensitive
- on macOS and Windows the web UI cannot tell who is connecting, so the token is
  what keeps other local users out
