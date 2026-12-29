"""Supply-chain guards: pinned Actions, least-privilege workflows, audited floors."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS = sorted((ROOT / ".github" / "workflows").glob("*.yml"))
USES = re.compile(r"^\s*-?\s*uses:\s*(\S+)", re.M)


def test_every_action_is_pinned_to_a_full_sha() -> None:
    assert WORKFLOWS
    for wf in WORKFLOWS:
        for ref in USES.findall(wf.read_text(encoding="utf-8")):
            if ref.startswith("./"):
                continue
            _, _, version = ref.partition("@")
            assert re.fullmatch(r"[0-9a-f]{40}", version), f"{wf.name}: {ref} is not SHA-pinned"


def test_every_workflow_has_top_level_read_only_permissions() -> None:
    for wf in WORKFLOWS:
        text = wf.read_text(encoding="utf-8")
        assert re.search(r"^permissions:\n  contents: read\n", text, re.M), wf.name


def test_publish_keeps_trusted_publishing_scope() -> None:
    text = (ROOT / ".github" / "workflows" / "publish.yml").read_text(encoding="utf-8")
    assert "id-token: write" in text


def test_security_floors_present() -> None:
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    for floor in ("urllib3>=2.8.0", "certifi>=2026.10.19", "anyio>=4.14.2"):
        assert floor in pyproject, floor
    constraints = (ROOT / "constraints.txt").read_text(encoding="utf-8")
    for pin in ("urllib3==", "certifi==", "anyio==", "qrcode==", "pypng=="):
        assert pin in constraints, pin

    # QR is write-only; keep both replacement dependencies audited and prevent
    # re-introducing the vulnerable optional image backend.
    assert "pillow" not in pyproject.lower()
    assert "qrcode[pil]" not in pyproject.lower()
    assert "pillow==" not in constraints.lower()
    for dep in ("qrcode>=7.4.2", "pypng>=0.20220715.0"):
        assert pyproject.count(dep) == 2, dep


def test_every_workflow_parses_as_yaml() -> None:
    """A YAML error makes GitHub fail the run as a "workflow file issue"."""
    yaml = pytest.importorskip("yaml")
    for wf in WORKFLOWS:
        doc = yaml.safe_load(wf.read_text(encoding="utf-8"))
        assert isinstance(doc, dict) and doc.get("jobs"), wf.name
