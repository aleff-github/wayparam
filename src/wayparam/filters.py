# SPDX-License-Identifier: GPL-3.0-only

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import urlsplit

from .normalize import NormalizeOptions, _canonicalize_parts, clean_url

DEFAULT_EXT_BLACKLIST = {
    ".7z",
    ".avi",
    ".bmp",
    ".css",
    ".csv",
    ".doc",
    ".docx",
    ".eot",
    ".eps",
    ".exe",
    ".gif",
    ".gz",
    ".ico",
    ".iso",
    ".jpeg",
    ".jpg",
    ".js",
    ".json",
    ".map",
    ".mkv",
    ".mov",
    ".mp3",
    ".mp4",
    ".mpeg",
    ".mpg",
    ".otf",
    ".pdf",
    ".png",
    ".ppt",
    ".pptx",
    ".rar",
    ".rss",
    ".svg",
    ".tar",
    ".tif",
    ".tiff",
    ".ttf",
    ".txt",
    ".wav",
    ".webm",
    ".webp",
    ".woff",
    ".woff2",
    ".xml",
    ".zip",
}


@dataclass(frozen=True)
class FilterOptions:
    ext_blacklist: set[str]
    ext_whitelist: set[str] | None = None
    path_exclude_regex: list[re.Pattern] | None = None


def is_boring(url: str, opt: FilterOptions) -> bool:
    # Archive indexes contain malformed historical URLs too. urllib validates
    # bracketed hosts such as https://[example.com]/ as IP literals and raises
    # ValueError for invalid ones. Drop unusable URLs instead of aborting the
    # whole domain.
    try:
        path = urlsplit(url).path
    except ValueError:
        return True

    return _is_boring_path(path, opt)


def _path_suffix(path: str) -> str:
    """Lower-cased extension of the last path segment, "" when there is none.

    Runs on every archived row. PurePosixPath(path).suffix is several times
    slower, and its answer for names such as "a." depends on the Python version.
    """
    name = path.rpartition("/")[2]
    if name in ("", "."):
        # Like pathlib, look through trailing "/" and "/." segments.
        name = next((seg for seg in reversed(path.split("/")) if seg not in ("", ".")), "")
    dot = name.rfind(".")
    return name[dot:].lower() if 0 < dot < len(name) - 1 else ""


def _is_boring_path(path: str, opt: FilterOptions) -> bool:
    ext = _path_suffix(path)

    if ext:
        # A whitelist is an exhaustive statement of what to keep, so it
        # replaces the blacklist rather than being narrowed by it. Otherwise
        # `--ext-whitelist .png` would keep nothing at all, .png being on the
        # default blacklist.
        if opt.ext_whitelist is not None:
            if ext not in opt.ext_whitelist:
                return True
        elif ext in opt.ext_blacklist:
            return True

    if opt.path_exclude_regex:
        return any(rx.search(path) for rx in opt.path_exclude_regex)

    return False


def filter_and_canonicalize(
    url: str, filters: FilterOptions, normalize: NormalizeOptions
) -> str | None:
    """Share the parsed URL while retaining the filter's raw-path semantics."""
    try:
        parts = urlsplit(url)
        if _is_boring_path(parts.path, filters):
            return None
        cleaned = clean_url(url)
        if cleaned != url:
            parts = urlsplit(cleaned)
    except ValueError:
        return None
    return _canonicalize_parts(parts, normalize)


def parse_ext_set(csv: str) -> set[str]:
    """
    Parse comma-separated extensions like ".png,.jpg,css" -> {".png",".jpg",".css"}
    """
    out: set[str] = set()
    for raw in csv.split(","):
        raw = raw.strip()
        if not raw:
            continue
        if not raw.startswith("."):
            raw = "." + raw
        out.add(raw.lower())
    return out
