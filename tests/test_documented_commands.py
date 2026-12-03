"""Every `solvent <command>` the docs show is a real command, and vice versa for help.

A command renamed or removed in the CLI must not live on in README, AGENTS.md or
docs/ (operators copy these lines into terminals and systemd units).
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

import pytest

from solvent import __main__ as cli

ROOT = Path(__file__).resolve().parents[1]
DOCS = [
    ROOT / "README.md",
    ROOT / "AGENTS.md",
    *sorted((ROOT / "docs").rglob("*.md")),
]
CODE = re.compile(r"```.*?```|`[^`\n]+`", re.S)
# `solvent` starting a command: after python -m, a .../bin/ path, a shell
# separator, or at the start of a line or code span. Not `ruff check solvent`
# (the package) or `sudo -u solvent` (the Hetzner service user).
INVOCATION = re.compile(
    r"(?:python3? -m |/bin/|^\s*(?:\$\s*)?|[;&|(`]\s*)solvent ([a-z][a-z0-9|_-]*)", re.M
)


def documented() -> dict[str, set[str]]:
    found: dict[str, set[str]] = {}
    for path in DOCS:
        text = path.read_text(encoding="utf-8")
        for span in CODE.findall(text):
            body = span.strip("`")
            for match in INVOCATION.finditer(body):
                for word in filter(None, match[1].split("|")):
                    found.setdefault(word, set()).add(path.relative_to(ROOT).as_posix())
    return found


def test_commands_matches_the_dispatch_chain():
    source = Path(cli.__file__).read_text(encoding="utf-8")
    dispatched = set(re.findall(r'sys\.argv\[1\] == "([a-z]+)"', source))
    for group in re.findall(r"sys\.argv\[1\] in \(([^)]*)\)", source):
        dispatched |= {w for w in re.findall(r'"([a-z]+)"', group)}
    assert dispatched == set(cli.COMMANDS)


def test_help_lists_every_command():
    missing = [command for command in cli.COMMANDS if command not in cli.HELP]
    assert not missing, f"`solvent help` does not mention {missing}"


def test_every_documented_command_exists():
    unknown = {w: sorted(where) for w, where in documented().items() if w not in cli.COMMANDS}
    assert not unknown, f"docs name commands the CLI does not have: {unknown}"


def test_the_docs_scan_finds_the_command_reference():
    # Guards the scanner itself: AGENTS.md lists commands as a|b|c groups.
    found = documented()
    assert {"init", "status", "backup", "approvals", "doctor", "serve"} <= set(found)


@pytest.mark.parametrize("typo,suggestion", [("stauts", "status"), ("backpu", "backup")])
def test_a_mistyped_command_names_the_right_one(tmp_path, typo, suggestion):
    done = subprocess.run(
        [sys.executable, "-m", "solvent", typo],
        env={"SOLVENT_HOME": str(tmp_path), "PATH": "/usr/bin:/bin"},
        capture_output=True,
        text=True,
        timeout=60,
        cwd=ROOT,
    )
    assert done.returncode == 2
    assert f"Did you mean `solvent {suggestion}`?" in done.stderr
    assert not (tmp_path / "data" / "solvent.db").exists()  # nothing ran
