"""Tests for the optional-dependency QR pairing module (solvent/qr.py).

qr.py deliberately degrades gracefully when the optional ``qrcode`` package is
not installed: render_token() still builds the pairing payload/URI and prints a
hint, while png_bytes()/_ascii_qr() return None/"" respectively. These tests
cover that logic and stay green whether or not qrcode is present.
"""

from __future__ import annotations

import importlib.util
import io
import sys

import pytest

from solvent.qr import _ascii_qr, png_bytes, render_token

_QRCODE_AVAILABLE = importlib.util.find_spec("qrcode") is not None


def test_render_token_no_host_omits_uri() -> None:
    out = render_token("TOK123")
    assert "Pairing token: TOK123" in out
    assert "URI:" not in out
    assert "POST /api/pair/verify" in out


def test_render_token_uri_uses_tls_for_https_ports() -> None:
    for port in (443, 8443):
        out = render_token("TOK123", host="pair.example.com", port=port)
        assert f"URI: solvent://pair?host=pair.example.com&port={port}&tls=1&token=TOK123" in out


def test_render_token_uri_omits_tls_for_other_ports() -> None:
    out = render_token("TOK123", host="pair.example.com", port=8080)
    assert "URI: solvent://pair?host=pair.example.com&port=8080&tls=0&token=TOK123" in out


def test_png_bytes_returns_none_when_qrcode_absent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "qrcode", None)
    assert png_bytes("TOK123") is None
    assert png_bytes("TOK123", host="h", port=443) is None


@pytest.mark.skipif(not _QRCODE_AVAILABLE, reason="qrcode not installed in this env")
def test_png_bytes_returns_png_when_qrcode_present() -> None:
    png = pytest.importorskip("png")
    import qrcode

    payload = "solvent://pair?host=pair.example.com&port=443&tls=1&token=TOK123"
    data = png_bytes("TOK123", host="pair.example.com", port=443)
    assert data is not None
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    width, height, rows, _info = png.Reader(file=io.BytesIO(data)).asRGBA8()
    qr = qrcode.QRCode()
    qr.add_data(payload)
    qr.make(fit=True)
    matrix = qr.get_matrix()
    size = len(matrix)
    assert width == height == size * qr.box_size
    # Compare each module of the PNG to the full expected pairing payload.
    pixels = list(rows)
    for y, modules in enumerate(matrix):
        for x, dark in enumerate(modules):
            offset = x * qr.box_size * 4
            assert pixels[y * qr.box_size][offset] == (0 if dark else 255)


def test_ascii_qr_empty_when_qrcode_absent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "qrcode", None)
    assert _ascii_qr("anything") == ""


@pytest.mark.skipif(not _QRCODE_AVAILABLE, reason="qrcode not installed in this env")
def test_ascii_qr_nonempty_when_qrcode_present() -> None:
    assert _ascii_qr("anything") != ""
