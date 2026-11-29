#!/usr/bin/env python3
"""Enforce the version bump implied by the unreleased CHANGELOG section.

    python3 scripts/check-version.py

Rule: a Removed entry, or a Changed entry marked BREAKING, needs a major bump;
Added-only needs a minor bump; Fixed-only needs a patch bump. Non-breaking
Changed counts as a minor bump. The first `## [X.Y.Z]` heading must match
mvm.__version__.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path


def parse_version(value: str) -> tuple[int, int, int]:
    match = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)", value)
    if not match:
        raise SystemExit(f"check-version: invalid version {value!r}")
    return tuple(int(part) for part in match.groups())  # type: ignore[return-value]


def main() -> int:
    repo = Path(__file__).resolve().parents[1]
    changelog = (repo / "CHANGELOG.md").read_text(encoding="utf-8")
    versions = list(re.finditer(r"^## \[(\d+\.\d+\.\d+)\]", changelog, re.M))
    if len(versions) < 2:
        raise SystemExit("check-version: need an unreleased section and a previous release")
    current = parse_version(versions[0].group(1))
    previous = parse_version(versions[1].group(1))
    section = changelog[versions[0].end():versions[1].start()]
    headings = set(re.findall(r"^### (.+)$", section, re.M))
    breaking = "Removed" in headings or bool(re.search(r"^-\s*BREAKING:", section, re.M))

    sys.path.insert(0, str(repo))
    from mvm import __version__  # noqa: E402

    if versions[0].group(1) != __version__:
        raise SystemExit(
            f"check-version: CHANGELOG {versions[0].group(1)} != mvm {__version__}")
    if breaking:
        needed = "major"
        ok = current[0] > previous[0]
    elif "Added" in headings or "Changed" in headings:
        needed = "minor"
        ok = current[:2] > previous[:2]
    elif "Fixed" in headings:
        needed = "patch"
        ok = current > previous
    else:
        raise SystemExit("check-version: unreleased section has no change categories")
    if not ok:
        raise SystemExit(
            f"check-version: {needed} bump required ({previous} -> {current})")
    print(f"version ok: {previous} -> {current} ({needed})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
