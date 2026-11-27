"""Every CODEOWNERS rule must parse and point at something that exists.

A path that was renamed or removed silently protects nothing, and a rule whose
path runs into its owner (no whitespace) is not a rule at all.
"""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RULE = re.compile(r"^(/\S+)\s+(@\S+(?:\s+@\S+)*)$")


def _rules():
    for line in (ROOT / ".github" / "CODEOWNERS").read_text(encoding="utf-8").splitlines():
        if line.strip() and not line.lstrip().startswith("#"):
            yield line


def test_every_rule_names_an_owner():
    assert [line for line in _rules() if not RULE.match(line)] == []


def test_every_path_exists():
    paths = [RULE.match(line).group(1) for line in _rules() if RULE.match(line)]
    assert [p for p in paths if not (ROOT / p.lstrip("/").rstrip("/")).exists()] == []
