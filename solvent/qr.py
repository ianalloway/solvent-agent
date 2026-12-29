"""QR codes for SOLVENT pairing tokens (the OpenClaw apps pair with a Gateway, not these)."""

from __future__ import annotations

import io


def _ascii_qr(data: str) -> str:
    try:
        import qrcode  # type: ignore[import-untyped]

        qr = qrcode.QRCode(border=1)
        qr.add_data(data)
        qr.make(fit=True)
        f = io.StringIO()
        qr.print_ascii(out=f)
        return f.getvalue()
    except ImportError:
        return ""


def _png_bytes(data: str) -> bytes | None:
    try:
        import qrcode
        from qrcode.image.pure import PyPNGImage

        img = qrcode.make(data, image_factory=PyPNGImage)
        buf = io.BytesIO()
        img.save(buf)
        return buf.getvalue()
    except ImportError:
        return None


def render_token(token: str, host: str = "", port: int = 0) -> str:
    """Return a text block with ASCII QR (if qrcode installed) + plain token."""
    payload = token
    if host:
        tls = "1" if port in (443, 8443) else "0"
        payload = f"solvent://pair?host={host}&port={port}&tls={tls}&token={token}"

    lines = [f"Pairing token: {token}"]
    if payload != token:
        lines.append(f"URI: {payload}")

    ascii_art = _ascii_qr(payload)
    if ascii_art:
        lines.append("")
        lines.append(ascii_art)
    else:
        lines.append("(Install solvent-agent[qr] for a scannable QR image)")

    lines.append("\nIt works once: redeem it with POST /api/pair/verify before it expires.")
    return "\n".join(lines)


def png_bytes(token: str, host: str = "", port: int = 0) -> bytes | None:
    """Return raw PNG bytes for the QR code, or None if qrcode not installed."""
    payload = token
    if host:
        tls = "1" if port in (443, 8443) else "0"
        payload = f"solvent://pair?host={host}&port={port}&tls={tls}&token={token}"
    return _png_bytes(payload)
