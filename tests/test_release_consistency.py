"""Version numbers agree across the code, the changelog and the citation.

Between releases the code is ahead of the published release CITATION.cff and the
README cite, so they are not required to be equal; publish.yml warns if a tag
goes out with a stale citation. What must always hold: the code's version has a
changelog section, the cited release is a real released section with the same
date, the README entry matches CITATION.cff, and versions only go forward.
"""

from __future__ import annotations

import re
from pathlib import Path

from solvent import __version__

ROOT = Path(__file__).resolve().parents[1]
CHANGELOG = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
CITATION = (ROOT / "CITATION.cff").read_text(encoding="utf-8")
README = (ROOT / "README.md").read_text(encoding="utf-8")
SECTION = re.compile(r"^## \[(\d+\.\d+\.\d+)\] - (\d{4}-\d{2}-\d{2})$", re.M)


def _version(text: str) -> tuple[int, ...]:
    return tuple(int(part) for part in text.split("."))


def _cff(key: str) -> str:
    match = re.search(rf"^{key}:\s*\"?([^\"\n]+)\"?\s*$", CITATION, re.M)
    assert match, f"CITATION.cff has no {key}"
    return match[1].strip()


def _released() -> dict[str, str]:
    return {version: date for version, date in SECTION.findall(CHANGELOG)}


def test_the_code_version_has_a_changelog_section():
    assert __version__ in _released(), f"CHANGELOG.md has no [{__version__}] section"


def test_released_sections_go_newest_first():
    versions = [_version(v) for v, _ in SECTION.findall(CHANGELOG)]
    assert versions == sorted(versions, reverse=True), "CHANGELOG sections out of order"
    assert CHANGELOG.index("## [Unreleased]") < CHANGELOG.index(f"## [{__version__}]")


def test_the_cited_release_is_a_released_section_with_its_date():
    cited, released = _cff("version"), _released()
    assert cited in released, f"CITATION.cff cites {cited}, which has no CHANGELOG section"
    assert _cff("date-released") == released[cited]
    assert _cff("url").endswith(f"/releases/tag/v{cited}")
    assert _version(cited) <= _version(__version__), "the citation is ahead of the code"


def test_the_readme_citation_matches_citation_cff():
    cited = _cff("version")
    assert f"version = {{{cited}}}" in README
    assert f"url     = {{{_cff('url')}}}" in README
    assert f"cites the published v{cited} release" in README
