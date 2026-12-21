# License

wayparam is free software released under the **GNU General Public License,
version 3 only** (SPDX: `GPL-3.0-only`). The full text is in `LICENSE`.

## Inspiration notice

This project is **inspired by ParamSpider**: it targets the same high-level objective (collect archived URLs from Wayback/CDX, filter noise, and focus on parameterized endpoints), but it is a rewrite with a different internal architecture.

## Keep the repository consistent

Every place that states the license uses the same form:
- `LICENSE` contains the GPLv3 text
- `pyproject.toml`: `license = {text = "GPL-3.0-only"}`
- `snap/snapcraft.yaml`: `license: GPL-3.0-only`
- `debian/copyright`: `License: GPL-3.0-only`
- README and manpage say "version 3 only"
- every source file starts with `# SPDX-License-Identifier: GPL-3.0-only`

`GPL-3.0` without a suffix is a deprecated SPDX identifier; do not use it.

## Third-party notices

If any code or snippets were incorporated from other projects (including MIT-licensed sources), keep the required attribution and license text in a `THIRD_PARTY_NOTICES.md` file.
