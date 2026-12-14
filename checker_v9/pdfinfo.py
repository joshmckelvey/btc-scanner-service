"""File sniffing and native PDF inspection (no AI)."""
from __future__ import annotations

import io

from pypdf import PdfReader, PdfWriter


def sniff(data: bytes) -> str:
    head = data[:1024]
    if b"%PDF" in head:
        return "pdf"
    if data[:3] == b"\xff\xd8\xff":
        return "image"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image"
    if data[:4] in (b"GIF8",) or (data[:4] == b"RIFF" and data[8:12] == b"WEBP"):
        return "image"
    if data[4:8] == b"ftyp" and data[8:12] in (b"heic", b"heix", b"mif1", b"msf1", b"hevc", b"avif"):
        return "image"
    if data[:2] == b"PK":
        return "office_or_zip"
    return "other"


def _reader(data: bytes) -> PdfReader:
    r = PdfReader(io.BytesIO(data))
    if r.is_encrypted:
        if not r.decrypt(""):
            raise PermissionError("password protected")
    return r


def inspect_pdf(data: bytes) -> dict:
    try:
        r = PdfReader(io.BytesIO(data))
    except Exception as e:  # corrupt / not really a PDF
        return {"ok": False, "problem": "unreadable", "detail": str(e)[:200]}
    if r.is_encrypted:
        try:
            if not r.decrypt(""):
                return {"ok": False, "problem": "password"}
        except Exception:
            return {"ok": False, "problem": "password"}
    try:
        n = len(r.pages)
    except Exception as e:
        return {"ok": False, "problem": "unreadable", "detail": str(e)[:200]}
    if n == 0:
        return {"ok": False, "problem": "unreadable", "detail": "no pages"}
    text_pages = 0
    for p in r.pages:
        try:
            if len((p.extract_text() or "").strip()) > 40:
                text_pages += 1
        except Exception:
            pass
    meta = {}
    try:
        md = r.metadata or {}
        meta = {k.strip("/"): str(v)[:120] for k, v in md.items()}
    except Exception:
        pass
    return {"ok": True, "pages": n, "text_pages": text_pages, "metadata": meta}


def split_pdf(data: bytes, start: int, end: int) -> bytes:
    """Return pages [start, end) (0-based) as a new PDF."""
    r = _reader(data)
    w = PdfWriter()
    for i in range(start, end):
        w.add_page(r.pages[i])
    buf = io.BytesIO()
    w.write(buf)
    return buf.getvalue()


def is_encrypted(data: bytes) -> bool:
    """PDFs that open with an empty password are readable but must be re-written before sending to the reader."""
    try:
        return bool(PdfReader(io.BytesIO(data)).is_encrypted)
    except Exception:
        return False
