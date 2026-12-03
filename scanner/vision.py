"""AI reader: sends statement pages (text layer, or page images when there is no text) to a vision-capable model and
gets structured JSON back. The model only EXTRACTS facts; every pass/fail rule still runs in rules.py.
Nothing is stored. Off unless VISION_ENABLED=1 and an API key is set."""
from __future__ import annotations
import base64
import datetime as dt
import io
import json
import os
import urllib.request
from concurrent.futures import ThreadPoolExecutor

import pymupdf

from .rules import MonthResult, name_match

MAX_PAGES_PER_FILE = 40
MODEL = lambda: os.environ.get("VISION_MODEL", "gpt-4.1-mini")
PRICE_IN, PRICE_OUT = 0.40, 1.60   # USD per 1M tokens, gpt-4.1-mini list price (override with VISION_PRICE_IN/OUT)

PROMPT = (
    "You read US bank statements (text and/or page images). The pages may hold ONE or SEVERAL monthly statements. "
    "Return ONLY JSON: {\"statements\":[{\"period_start\":\"YYYY-MM-DD\",\"period_end\":\"YYYY-MM-DD\","
    "\"bank\":\"bank name as printed\",\"account_names\":[\"every account holder / business / DBA name printed\"],"
    "\"account_type\":\"business|personal|unclear\",\"last4\":\"\","
    "\"beginning_balance\":number|null,\"ending_balance\":number|null,"
    "\"total_deposits\":number|null,\"total_withdrawals\":number|null,"
    "\"negative_balance_days\":integer|null,\"negative_basis\":\"printed_daily|running_balance|none_seen|unknown\"}]}. "
    "total_deposits = ALL money in for the period (deposits + credits + transfers in) as the bank prints it; if it prints "
    "several credit totals add them; never invent. account_type is business only if the account itself is a business/commercial account "
    "(business name on it, 'Business Checking', LLC/Inc holder), personal otherwise. negative_balance_days = number of days whose ending "
    "balance was below zero, only if a daily or running balance is printed (negative_basis says which); if the balance never goes below 0 "
    "in the printed balances use 0 with basis running_balance or printed_daily; if you cannot tell use null and unknown. "
    "Use null for anything not printed. One entry per statement period. No commentary."
)


def enabled() -> bool:
    return os.environ.get("VISION_ENABLED") == "1" and bool(os.environ.get("VISION_API_KEY") or os.environ.get("OPENAI_API_KEY"))


def _key() -> str:
    return os.environ.get("VISION_API_KEY") or os.environ["OPENAI_API_KEY"]


def _img_part(png_or_jpg: bytes, mime: str) -> dict:
    return {"type": "image_url", "image_url": {"url": f"data:{mime};base64," + base64.b64encode(png_or_jpg).decode(), "detail": "high"}}


def _parts_for_pdf(name: str, data: bytes, notes: list[str]) -> list[dict]:
    parts: list[dict] = []
    doc = pymupdf.open(stream=data, filetype="pdf")
    if doc.needs_pass and not doc.authenticate(""):
        notes.append(f"{name}: password protected")
        return []
    n = min(doc.page_count, MAX_PAGES_PER_FILE)
    if doc.page_count > MAX_PAGES_PER_FILE:
        notes.append(f"{name}: {doc.page_count} pages, only the first {MAX_PAGES_PER_FILE} were read")
    text_buf: list[str] = []
    for i in range(n):
        pg = doc[i]
        txt = pg.get_text("text", sort=True)
        if len(txt.strip()) >= 60:
            text_buf.append(f"--- page {i+1} ---\n{txt}")
        else:
            if text_buf:
                parts.append({"type": "text", "text": "\n".join(text_buf)}); text_buf = []
            pix = pg.get_pixmap(dpi=130)
            parts.append({"type": "text", "text": f"--- page {i+1} (image) ---"})
            parts.append(_img_part(pix.tobytes("jpeg"), "image/jpeg"))
    if text_buf:
        parts.append({"type": "text", "text": "\n".join(text_buf)})
    doc.close()
    return parts


def _parts_for_image(name: str, data: bytes, notes: list[str]) -> list[dict]:
    try:
        from PIL import Image
        im = Image.open(io.BytesIO(data)); im = im.convert("RGB")
        im.thumbnail((1800, 1800))
        buf = io.BytesIO(); im.save(buf, "JPEG", quality=85)
        return [{"type": "text", "text": f"--- photo {name} ---"}, _img_part(buf.getvalue(), "image/jpeg")]
    except Exception:
        notes.append(f"{name}: image could not be opened")
        return []


def _call(parts: list[dict]) -> tuple[dict, int, int]:
    body = json.dumps({"model": MODEL(), "temperature": 0, "response_format": {"type": "json_object"},
                       "messages": [{"role": "system", "content": PROMPT}, {"role": "user", "content": parts}]}).encode()
    req = urllib.request.Request("https://api.openai.com/v1/chat/completions", data=body,
                                 headers={"Authorization": "Bearer " + _key(), "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=int(os.environ.get("VISION_TIMEOUT_S", "110"))) as r:
        j = json.load(r)
    u = j.get("usage", {})
    return json.loads(j["choices"][0]["message"]["content"]), u.get("prompt_tokens", 0), u.get("completion_tokens", 0)


def _to_months(data: dict, name_candidates: list[str], src: str) -> list[MonthResult]:
    out = []
    for s in data.get("statements", []) or []:
        try:
            a = dt.date.fromisoformat(s["period_start"]); b = dt.date.fromisoformat(s["period_end"])
        except Exception:
            continue
        if not 20 <= (b - a).days + 1 <= 35:
            continue
        mid = a + (b - a) / 2
        dep = s.get("total_deposits")
        dep = float(dep) if isinstance(dep, (int, float)) else None
        bb, eb, wd = (s.get(k) for k in ("beginning_balance", "ending_balance", "total_withdrawals"))
        notes = ["read by AI reader"]
        conf = 0.8 if dep is not None else 0.0
        if dep is not None and all(isinstance(x, (int, float)) for x in (bb, eb, wd)):
            if abs(bb + dep - wd - eb) <= max(5.0, 0.005 * abs(eb)):
                conf = 0.92
            else:
                conf = 0.6; notes.append("AI numbers do not tie to balances; needs a person")
        basis = s.get("negative_basis", "unknown")
        nd = s.get("negative_balance_days")
        nd = int(nd) if isinstance(nd, (int, float)) else None
        names = " ; ".join(str(x) for x in (s.get("account_names") or []))
        out.append(MonthResult(
            month=f"{mid.year:04d}-{mid.month:02d}", gross_deposits=dep, deposit_count=None, negative_days=nd,
            negative_days_complete=(nd is not None and basis in ("printed_daily", "running_balance")), confidence=conf,
            bank=str(s.get("bank") or ""), last4=str(s.get("last4") or "")[-4:],
            holder_text_match=name_match(name_candidates, names) if name_candidates else "no",
            account_type=s.get("account_type") if s.get("account_type") in ("business", "personal", "unclear") else "unclear",
            notes=notes))
    return out


def read_files(files: list[tuple[str, bytes]], name_candidates: list[str], call=_call):
    """Returns (months, notes, usage dict). One model call per file, a few in parallel."""
    notes: list[str] = []
    jobs: list[tuple[str, list[dict]]] = []
    for name, data in files[:20]:
        low = name.lower()
        try:
            if data[:5] == b"%PDF-" or low.endswith(".pdf"):
                parts = _parts_for_pdf(name, data, notes)
            elif low.endswith((".jpg", ".jpeg", ".png", ".webp")):
                parts = _parts_for_image(name, data, notes)
            else:
                notes.append(f"{name}: unsupported file type"); parts = []
        except Exception:
            notes.append(f"{name}: could not be opened"); parts = []
        if parts:
            jobs.append((name, parts))
    tin = tout = 0
    months: list[MonthResult] = []

    def run(j):
        try:
            return j[0], call(j[1]), None
        except Exception as e:
            return j[0], None, type(e).__name__
    with ThreadPoolExecutor(max_workers=int(os.environ.get("VISION_PARALLEL", "3"))) as ex:
        for name, res, err in ex.map(run, jobs):
            if err or res is None:
                notes.append(f"{name}: AI reader failed ({err})"); continue
            d, i, o = res
            tin += i; tout += o
            months += _to_months(d, name_candidates, name)
    pi = float(os.environ.get("VISION_PRICE_IN", PRICE_IN)); po = float(os.environ.get("VISION_PRICE_OUT", PRICE_OUT))
    usage = {"model": MODEL(), "input_tokens": tin, "output_tokens": tout, "cost_usd": round(tin / 1e6 * pi + tout / 1e6 * po, 5)}
    return months, notes, usage
