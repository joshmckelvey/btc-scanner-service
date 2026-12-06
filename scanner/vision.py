"""Bounded AI fact extraction; money arithmetic and completeness checks run here.
Applicant pages exist in memory only. No prompts/images/document bytes are logged
or written to disk. An incomplete read cannot become a verified month.
"""
from __future__ import annotations

import base64
import datetime as dt
import io
import json
import math
import os
import re
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextvars import copy_context
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation

import pymupdf

from . import budget
from .rules import MonthResult, bank_identity, name_match

MAX_PAGES_PER_FILE = 40
MAX_PAGES_TOTAL = 80
MAX_FILES = 20
MAX_PAGE_TEXT = 24000
MODEL = lambda: os.environ.get("VISION_MODEL", "gpt-4.1-mini")
PRICE_IN, PRICE_OUT = 0.40, 1.60
_CALL_CONTEXT = threading.local()

PROMPT = """Extract only account headers, PRINTED statement summary totals, and dated
DAILY ENDING/LEDGER BALANCE tables from the supplied bank statement pages.
Do NOT list every transaction, sum transactions, calculate totals, count negative
days, or infer a missing value as zero. Do not use a transaction amount as a balance.
Return ONLY JSON:
{"pages_read":[1,2],"partial":false,"statements":[{
"period_start":"YYYY-MM-DD","period_end":"YYYY-MM-DD",
"bank":"printed bank name","account_names":["account holders / DBA only"],
"account_type":"business|personal|unclear","account_product":"printed product",
"last4":"","source_pages":[1,2],
"summary_rows":[{"kind":"beginning_balance|ending_balance|total_deposits|total_withdrawals|deposit_component|withdrawal_component",
"label":"exact printed summary label","amount":123.45,"source_page":1}],
"daily_balances":[{"date":"YYYY-MM-DD","balance":123.45,"source_page":2}],
"balance_evidence":{"basis":"printed_daily|unknown","all_rows_extracted":true,
"source_pages":[2],"coverage_start":"YYYY-MM-DD","coverage_end":"YYYY-MM-DD",
"carry_forward_text":null}}]}.
Use null for missing amounts. Summary rows are PERIOD totals, never page subtotals,
transaction lines, or inferred totals. Prefer an overall printed deposit/withdrawal
total. Only if no overall total exists, copy separately labelled, non-overlapping
printed summary components; do NOT add them yourself. Repeat a printed summary
row only once per account/period, even when its header appears on several pages.
Copy every dated daily ending balance row on THESE pages, with its exact date,
amount and ORIGINAL source page number. all_rows_extracted means all balance rows
on the ACTUAL pages in this group were extracted; false for unreadable/clipped rows.
A table may continue in another group: do not invent that group's rows.
Coverage dates refer only to the supplied printed table, not an inferred whole month.
carry_forward_text is the EXACT bank-printed explanation, if any, that the table
lists only balance changes / balances remain unchanged on omitted dates; otherwise
null. Never infer that explanation from a sparse table.
Account names and business classification MUST come only from the account title,
account-holder/DBA block, or named account product. Ignore transaction counterparties,
merchants, payees, bank logos, advertising and business names in transaction details.
Business: a business/trade/LLC/Inc/Corp/DBA ACCOUNT HOLDER or Business/Commercial
ACCOUNT PRODUCT. Personal: only individual holders and a personal/consumer product.
Otherwise unclear. A business payee does not make a personal account business.
Header context, if supplied, is IDENTITY ONLY: never recopy its summary/balance facts,
never include its page in pages_read/source_pages unless also supplied as an actual
page. Return one entry per account/period seen in the actual pages. pages_read must
list all actual pages inspected, including pages with no relevant summary/table.
Unreadable pages, unclear identity or clipped text mean partial=true.
Do not fabricate rows, page numbers, coverage or completeness. No commentary."""


def enabled() -> bool:
    return os.environ.get("VISION_ENABLED") == "1" and bool(os.environ.get("VISION_API_KEY") or os.environ.get("OPENAI_API_KEY"))


def _key() -> str:
    return os.environ.get("VISION_API_KEY") or os.environ["OPENAI_API_KEY"]


def _bounded_env(name: str, default: float, low: float, high: float) -> float:
    try:
        value = float(os.environ.get(name, default))
        if not math.isfinite(value):
            raise ValueError
    except (TypeError, ValueError, OverflowError):
        value = default
    return min(high, max(low, value))


def _img_part(image: bytes, mime: str) -> dict:
    return {"type": "image_url", "image_url": {"url": f"data:{mime};base64," + base64.b64encode(image).decode(), "detail": "high"}}


@dataclass
class _Page:
    number: int
    parts: list[dict]
    context: str = ""


@dataclass
class _Source:
    name: str
    total_pages: int
    pages: list[_Page] = field(default_factory=list)
    incomplete: bool = False


def _pages_for_pdf(name: str, data: bytes, notes: list[str], remaining: int, deadline: float) -> _Source:
    with pymupdf.open(stream=data, filetype="pdf") as doc:
        source = _Source(name, doc.page_count)
        if doc.needs_pass and not doc.authenticate(""):
            notes.append(f"{name}: password protected")
            source.incomplete = True
            return source
        n = min(doc.page_count, MAX_PAGES_PER_FILE, remaining)
        context = ""
        for i in range(n):
            if time.monotonic() >= deadline or budget.remaining() <= 0:
                break
            page = doc[i]
            text = page.get_text("text", sort=True)
            head = "\n".join(text.splitlines()[:24])[:2200]
            # Nearest period header is identity context, never numeric evidence.
            if i == 0 or re.search(r"statement\s+period|account\s+summary|beginning\s+balance|\bthrough\b|\bthru\b", head, re.I):
                context = f"Header from page {i + 1} (identity only):\n{head}"
            if len(text.strip()) >= 60:
                clipped = len(text) > MAX_PAGE_TEXT
                source.incomplete |= clipped
                parts = [{"type": "text", "text": f"--- actual source page {i + 1} ---\n{text[:MAX_PAGE_TEXT]}" + ("\n[TEXT CLIPPED: INCOMPLETE]" if clipped else "")}]
            else:
                scale = min(150 / 72, 2200 / max(page.rect.width, page.rect.height, 1))
                pix = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale))
                parts = [{"type": "text", "text": f"--- actual source page {i + 1} (image) ---"}, _img_part(pix.tobytes("jpeg"), "image/jpeg")]
                del pix
            source.pages.append(_Page(i + 1, parts, context))
        source.incomplete |= len(source.pages) != source.total_pages
        if source.incomplete:
            notes.append(f"{name}: partial/incomplete page read ({len(source.pages)}/{source.total_pages} pages; page, text or time budget)")
        return source


def _pages_for_image(name: str, data: bytes) -> _Source:
    from PIL import Image
    with Image.open(io.BytesIO(data)) as original:
        if original.width * original.height > 16_000_000:
            raise ValueError("image exceeds safe reader size")
        image = original.convert("RGB")
        image.thumbnail((1800, 1800))
        buf = io.BytesIO()
        image.save(buf, "JPEG", quality=85)
    return _Source(name, 1, [_Page(1, [{"type": "text", "text": "--- actual source page 1 (photo) ---"}, _img_part(buf.getvalue(), "image/jpeg")])])


def _call(parts: list[dict]) -> tuple[dict, int, int]:
    timeout = min(_bounded_env("VISION_TIMEOUT_S", 25, 1, 40), getattr(_CALL_CONTEXT, "timeout", 40), budget.remaining())
    budget.check()
    body = json.dumps({"model": MODEL(), "temperature": 0, "response_format": {"type": "json_object"},
                       "max_tokens": int(_bounded_env("VISION_MAX_TOKENS", 4000, 1000, 6000)),
                       "messages": [{"role": "system", "content": PROMPT}, {"role": "user", "content": parts}]}).encode()
    req = urllib.request.Request("https://api.openai.com/v1/chat/completions", data=body,
                                 headers={"Authorization": "Bearer " + _key(), "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=max(0.01, timeout)) as response:
        result = json.load(response)
    usage = result.get("usage", {})
    choice = result["choices"][0]
    data = json.loads(choice["message"]["content"])
    if not isinstance(data, dict):
        raise ValueError("invalid reader JSON")
    if choice.get("finish_reason") == "length":
        data["partial"] = True
    return data, usage.get("prompt_tokens", 0), usage.get("completion_tokens", 0)


def _transient(error: Exception) -> bool:
    if isinstance(error, budget.ScanDeadline):
        return False
    if isinstance(error, (TimeoutError, ConnectionError)):
        return True
    if isinstance(error, urllib.error.HTTPError):
        return error.code == 429 or 500 <= error.code <= 599
    if isinstance(error, urllib.error.URLError):
        return isinstance(error.reason, (TimeoutError, ConnectionError))
    return False


def _number(value) -> Decimal | None:
    # bool is an int subclass; JSON NaN/Infinity and overflowing values are not money.
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    try:
        if not math.isfinite(value):
            return None
        number = Decimal(str(value))
        return number if number.is_finite() else None
    except (ValueError, OverflowError, InvalidOperation):
        return None


def _page_number(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _dates(statement: dict):
    try:
        start = dt.date.fromisoformat(statement["period_start"])
        end = dt.date.fromisoformat(statement["period_end"])
        if 20 <= (end - start).days + 1 <= 35:
            return start, end
    except (KeyError, TypeError, ValueError):
        pass
    return None


def _identity(statement: dict) -> tuple:
    names = statement.get("account_names")
    names = tuple(sorted(n.strip().casefold() for n in names if isinstance(n, str))) if isinstance(names, list) else ()
    last4 = str(statement.get("last4") or "")[-4:]
    bank = bank_identity(str(statement.get("bank") or ""))
    account = ("last4", bank, last4) if last4 else ("holder", names, bank)
    return statement.get("period_start"), statement.get("period_end"), account


def _merge_groups(responses: list[tuple[list[int], dict]], file_incomplete: bool) -> list[dict]:
    """Merge evidence, not chunk totals. Each account/period summary is used once."""
    merged: dict[tuple, dict] = {}
    for actual_pages, data in responses:
        actual = set(actual_pages)
        read = data.get("pages_read")
        group_complete = (isinstance(read, list) and all(_page_number(p) for p in read)
                          and set(read) == actual and data.get("partial") is False)
        statements = data.get("statements")
        if not isinstance(statements, list):
            continue
        for statement in statements[:12]:
            if not isinstance(statement, dict) or not _dates(statement):
                continue
            key = _identity(statement)
            if key not in merged:
                merged[key] = {k: statement.get(k) for k in ("period_start", "period_end", "bank", "account_names", "account_type", "account_product", "last4")}
                merged[key].update(summary_rows=[], daily_balances=[], balance_evidence=[], source_pages=[], _issues=[], _partial=file_incomplete)
            target = merged[key]
            pages = statement.get("source_pages")
            provenance = isinstance(pages, list) and bool(pages) and all(_page_number(p) and p in actual for p in pages)
            if not provenance:
                target["_issues"].append("missing or invalid statement page provenance")
                pages = []
            target["source_pages"] = sorted(set(target["source_pages"]) | set(pages))
            target["_partial"] |= not group_complete or not provenance
            if not statement.get("last4") and not statement.get("account_names"):
                target["_issues"].append("account identity missing; cannot merge period evidence safely")
            if statement.get("account_type") != target.get("account_type"):
                target["account_type"] = "unclear"
                target["_issues"].append("conflicting account header classification")
            # Legacy flat totals are unverified observations only; unkeyed
            # credit/debit lists are deliberately NEVER summed across groups.
            rows = statement.get("summary_rows")
            if not isinstance(rows, list):
                rows = []
                for field_name, kind in (("beginning_balance", "beginning_balance"), ("ending_balance", "ending_balance"),
                                         ("printed_total_deposits", "total_deposits"), ("printed_total_withdrawals", "total_withdrawals")):
                    if statement.get(field_name) is not None:
                        rows.append({"kind": kind, "label": field_name, "amount": statement[field_name], "source_page": None})
            for field_name, evidence_rows in (("summary_rows", rows), ("daily_balances", statement.get("daily_balances", []))):
                if not isinstance(evidence_rows, list):
                    target["_issues"].append("invalid evidence rows")
                    continue
                for row in evidence_rows[:200]:
                    if not isinstance(row, dict):
                        target["_issues"].append("invalid evidence row")
                        continue
                    page = row.get("source_page")
                    if not _page_number(page) or page not in actual or page not in pages:
                        target["_issues"].append("evidence lacks valid source page")
                        if field_name == "summary_rows" and page is None:
                            target[field_name].append(dict(row))
                        continue
                    target[field_name].append(dict(row))
                if len(evidence_rows) > 200:
                    target["_partial"] = True
            evidence = statement.get("balance_evidence")
            if isinstance(evidence, dict):
                evidence = dict(evidence)
                ev_pages = evidence.get("source_pages")
                evidence["_valid_pages"] = (isinstance(ev_pages, list) and bool(ev_pages)
                                             and all(_page_number(p) and p in actual and p in pages for p in ev_pages))
                target["balance_evidence"].append(evidence)
            claimed = statement.get("negative_balance_days")
            if claimed is not None:
                days = (_dates(statement)[1] - _dates(statement)[0]).days + 1
                if not isinstance(claimed, int) or isinstance(claimed, bool) or not 0 <= claimed <= days:
                    target["_issues"].append("invalid claimed negative-day count")
            if len(statements) > 12:
                target["_partial"] = True
    return list(merged.values())


def _summary(statement: dict, issues: list[str]):
    values: dict[str, dict[str, Decimal]] = {}
    for row in statement.get("summary_rows", []):
        kind = row.get("kind")
        if kind not in ("beginning_balance", "ending_balance", "total_deposits", "total_withdrawals", "deposit_component", "withdrawal_component"):
            issues.append("unrecognized summary row")
            continue
        amount = _number(row.get("amount"))
        if amount is None or (kind not in ("beginning_balance", "ending_balance") and amount < 0):
            issues.append("invalid financial value")
            continue
        label = " ".join(str(row.get("label") or "").lower().split())
        if not label:
            issues.append("summary row has no printed label")
        bucket = values.setdefault(kind, {})
        if label in bucket and bucket[label] != amount:
            issues.append("conflicting repeated summary row")
        else:
            bucket[label] = amount

    def single(kind):
        found = set(values.get(kind, {}).values())
        if len(found) > 1:
            issues.append("conflicting printed period totals")
            return None
        return next(iter(found)) if found else None

    def total(kind, component):
        overall = single(kind)
        if overall is not None:
            return overall
        if kind in values:
            return None
        pieces = values.get(component, {})
        return sum(pieces.values(), Decimal(0)) if pieces else None

    begin, end = single("beginning_balance"), single("ending_balance")
    deposits, withdrawals = total("total_deposits", "deposit_component"), total("total_withdrawals", "withdrawal_component")
    for value in (begin, end, deposits, withdrawals):
        if value is not None and _number(float(value)) is None:
            issues.append("non-finite financial total")
            return None, None, None, None
    return begin, end, deposits, withdrawals


def _negative_days(statement: dict, start: dt.date, end: dt.date, begin, ending, reconciled: bool, issues: list[str]):
    dated: dict[dt.date, Decimal] = {}
    conflict = False
    for row in statement.get("daily_balances", []):
        try:
            day = dt.date.fromisoformat(row["date"])
        except (KeyError, TypeError, ValueError):
            issues.append("invalid daily balance date")
            continue
        balance = _number(row.get("balance"))
        if balance is None or not start <= day <= end:
            issues.append("invalid daily balance evidence")
            continue
        if day in dated and dated[day] != balance:
            issues.append("conflicting daily balances for date")
            conflict = True
        else:
            dated[day] = balance
    if not dated or conflict:
        return None, False
    days = (end - start).days + 1
    evidence = statement.get("balance_evidence", [])
    proven = bool(evidence) and all(e.get("basis") == "printed_daily" and e.get("all_rows_extracted") is True and e.get("_valid_pages") is True for e in evidence)
    evidence_pages = {p for e in evidence if isinstance(e.get("source_pages"), list)
                      for p in e["source_pages"] if _page_number(p)}
    row_pages = {r.get("source_page") for r in statement.get("daily_balances", [])}
    proven &= row_pages <= evidence_pages
    # Sparse tables are UNKNOWN unless the bank explicitly prints its
    # carry-forward convention; an AI integer is never coverage evidence.
    carry = False
    for ev in evidence:
        text = ev.get("carry_forward_text")
        if isinstance(text, str) and re.search(r"(?:balances?.{0,60}(?:unchanged|changes? only|changes? occur)|only.{0,40}balance changes|unchanged.{0,40}balances?)", text, re.I):
            try:
                a, b = dt.date.fromisoformat(ev["coverage_start"]), dt.date.fromisoformat(ev["coverage_end"])
                carry |= a == start and b == end
            except (KeyError, TypeError, ValueError):
                pass
    complete_dates = len(dated) == days
    if not complete_dates and carry and (start in dated or begin is not None):
        current = begin
        for offset in range(days):
            day = start + dt.timedelta(days=offset)
            current = dated.get(day, current)
            if current is not None:
                dated[day] = current
        complete_dates = len(dated) == days
    count = sum(balance < 0 for balance in dated.values())
    end_ties = ending is not None and end in dated and abs(dated[end] - ending) <= Decimal("0.02")
    complete = (complete_dates and proven and end_ties and reconciled
                and not statement.get("_partial", True) and not issues)
    return count, bool(complete)


def _to_months(data: dict, name_candidates: list[str], src: str) -> list[MonthResult]:
    """Legacy JSON remains review-only; claimed counts cannot certify coverage."""
    statements = data.get("statements", []) if isinstance(data, dict) else []
    if not isinstance(statements, list):
        return []
    if any(isinstance(s, dict) and "_partial" not in s for s in statements):
        pages = data.get("pages_read", [])
        pages = [p for p in pages if _page_number(p)] if isinstance(pages, list) else []
        statements = _merge_groups([(pages, data)], False)
    out = []
    for statement in statements:
        period = _dates(statement)
        if not period:
            continue
        start, end = period
        issues = list(statement.get("_issues", []))
        begin, ending, deposits, withdrawals = _summary(statement, issues)
        reconciled = (None not in (begin, ending, deposits, withdrawals)
                      and abs(begin + deposits - withdrawals - ending) <= Decimal("0.02"))
        nd, nd_complete = _negative_days(statement, start, end, begin, ending, reconciled, issues)
        incomplete = bool(statement.get("_partial", True) or issues)
        verified_financial = bool(reconciled and not incomplete)
        confidence = 0.92 if verified_financial else (0.6 if deposits is not None else 0.0)
        notes = ["read by AI reader"]
        if incomplete:
            notes.append("partial/incomplete AI extraction; manual review required")
        if not reconciled:
            notes.append("printed summary does not reconcile or is missing; needs a person")
        if not nd_complete:
            notes.append("daily balances incomplete/unknown; negative-day coverage unverified")
        notes.extend(sorted(set(issues)))
        names = statement.get("account_names")
        names = " ; ".join(n for n in names if isinstance(n, str)) if isinstance(names, list) else ""
        mid = start + (end - start) / 2
        result = MonthResult(month=f"{mid.year:04d}-{mid.month:02d}", gross_deposits=float(deposits) if deposits is not None else None,
                             deposit_count=None, negative_days=nd, negative_days_complete=nd_complete,
                             confidence=confidence, bank=str(statement.get("bank") or ""), last4=str(statement.get("last4") or "")[-4:],
                             holder_text_match=name_match(name_candidates, names) if name_candidates else "no",
                             account_type=statement.get("account_type") if statement.get("account_type") in ("business", "personal", "unclear") else "unclear",
                             notes=notes)
        # Compatible both with the old dataclass and new optional fields.
        result.source_file = src
        result.period_start, result.period_end = start.isoformat(), end.isoformat()
        result.financial_reconciled = verified_financial
        result.incomplete = incomplete
        out.append(result)
    return out


def read_files(files: list[tuple[str, bytes]], name_candidates: list[str], call=None):
    """Return (months, notes, usage). Default 3 pages/group, 1 active request,
    24 total attempts, 25s/request and 100s pack budget (hard cap 120s), also
    bounded by the parent request deadline including time already spent on OCR.
    Resolve _call at execution time: mocks never retain a real-network default.
    """
    started = time.monotonic()
    deadline = started + min(_bounded_env("VISION_BUDGET_S", 100, 1, 120), budget.remaining())
    group_size = int(_bounded_env("VISION_GROUP_PAGES", 3, 1, 4))
    workers = 1  # one request at a time, including when an old parallel setting exists
    max_calls = int(_bounded_env("VISION_MAX_CALLS", 24, 1, 48))
    timeout = _bounded_env("VISION_TIMEOUT_S", 25, 1, 40)
    caller = _call if call is None else call
    notes: list[str] = []
    sources: list[_Source] = []
    page_budget = MAX_PAGES_TOTAL
    extra_files = len(files) > MAX_FILES
    if extra_files:
        notes.append(f"partial/incomplete pack: only first {MAX_FILES} files considered")
    for name, data in files[:MAX_FILES]:
        if page_budget <= 0 or time.monotonic() >= deadline:
            notes.append(f"{name}: partial/incomplete read; pack page/time budget reached")
            sources.append(_Source(name, 0, incomplete=True))
            continue
        try:
            low = name.lower()
            if data[:5] == b"%PDF-" or low.endswith(".pdf"):
                source = _pages_for_pdf(name, data, notes, page_budget, deadline)
            elif low.endswith((".jpg", ".jpeg", ".png", ".webp")):
                source = _pages_for_image(name, data)
            else:
                notes.append(f"{name}: unsupported file type")
                source = _Source(name, 0, incomplete=True)
        except Exception:
            notes.append(f"{name}: could not be opened")
            source = _Source(name, 0, incomplete=True)
        source.incomplete |= extra_files
        page_budget -= len(source.pages)
        sources.append(source)

    jobs = []
    file_metadata = []
    for index, source in enumerate(sources):
        for offset in range(0, len(source.pages), group_size):
            pages = source.pages[offset:offset + group_size]
            numbers = [page.number for page in pages]
            parts = [{"type": "text", "text": f"Actual pages in this group: {numbers}. File has {source.total_pages} pages. "
                      f"File preprocessing incomplete: {source.incomplete}. " + pages[0].context}]
            if offset and not pages[0].context:
                # Scan-only PDFs have no text header to carry. Repeat one
                # header image as identity-only context, not an actual page.
                header_images = [p for p in source.pages[0].parts if p["type"] == "image_url"]
                if header_images:
                    parts.append({"type": "text", "text": "Header context image from page 1, IDENTITY ONLY; do not copy its summary or balances or count it as an actual page."})
                    parts.extend(header_images)
            for page in pages:
                parts.extend(page.parts)
            jobs.append((index, numbers, parts))
        file_metadata.append({"file": source.name, "pages_total": source.total_pages, "pages_prepared": [p.number for p in source.pages],
                              "parts": [(part["type"], len(part.get("text", ""))) for page in source.pages for part in page.parts]})

    lock = threading.Lock()
    attempts = 0

    def run(job):
        nonlocal attempts
        for attempt in range(2):
            with lock:
                remaining = min(deadline - time.monotonic(), budget.remaining())
                if attempts >= max_calls or remaining <= 0:
                    return None, "call/time budget reached"
                attempts += 1
            _CALL_CONTEXT.timeout = min(timeout, remaining)
            try:
                response = caller(job[2])
                if not isinstance(response, tuple) or len(response) != 3 or not isinstance(response[0], dict):
                    return None, "invalid reader response"
                return response, None
            except Exception as error:
                # Never retain exception strings: they can contain URLs/secrets.
                if attempt == 0 and _transient(error):
                    continue
                return None, type(error).__name__
            finally:
                if hasattr(_CALL_CONTEXT, "timeout"):
                    del _CALL_CONTEXT.timeout
        return None, "reader failed"

    responses: dict[int, list[tuple[list[int], dict]]] = {i: [] for i in range(len(sources))}
    completed_pages: dict[int, set[int]] = {i: set() for i in range(len(sources))}
    raw: list[dict] = []
    tin = tout = 0
    next_job = 0
    pending = {}
    executor = ThreadPoolExecutor(max_workers=workers)
    try:
        while next_job < len(jobs) or pending:
            with lock:
                exhausted = attempts >= max_calls
            while next_job < len(jobs) and len(pending) < workers and not exhausted and time.monotonic() < deadline:
                job = jobs[next_job]
                next_job += 1
                # Each request gets its own context; deadlines survive threads.
                pending[executor.submit(copy_context().run, run, job)] = job
            remaining = min(deadline - time.monotonic(), budget.remaining())
            if not pending or remaining <= 0:
                break
            done, _ = wait(pending, timeout=remaining, return_when=FIRST_COMPLETED)
            if not done:
                break
            for future in done:
                index, numbers, _ = pending.pop(future)
                result, error = future.result()
                if error or result is None:
                    sources[index].incomplete = True
                    notes.append(f"{sources[index].name}: AI group pages {numbers} failed ({error}); partial/incomplete")
                    continue
                data, inputs, outputs = result
                tin += inputs if isinstance(inputs, int) and not isinstance(inputs, bool) and inputs >= 0 else 0
                tout += outputs if isinstance(outputs, int) and not isinstance(outputs, bool) and outputs >= 0 else 0
                responses[index].append((numbers, data))
                read = data.get("pages_read")
                valid_read = isinstance(read, list) and all(_page_number(p) for p in read) and set(read) == set(numbers)
                valid_shape = isinstance(data.get("statements"), list) and all(isinstance(s, dict) and _dates(s) for s in data["statements"])
                if valid_read and valid_shape and data.get("partial") is False:
                    completed_pages[index].update(numbers)
                else:
                    sources[index].incomplete = True
                raw.append({"file": sources[index].name, "source_pages": numbers, "model_json": data})
    finally:
        # Default network calls receive remaining-budget timeouts. Do not wait
        # past the pack deadline; unfinished groups stay unknown. A blocking
        # custom callback cannot be forcibly stopped by Python threads.
        for future in pending:
            future.cancel()
        executor.shutdown(wait=False, cancel_futures=True)

    months: list[MonthResult] = []
    for index, source in enumerate(sources):
        missing = sorted({p.number for p in source.pages} - completed_pages[index])
        source.incomplete |= bool(missing)
        file_metadata[index].update(incomplete=source.incomplete, missing_pages=missing)
        if missing:
            notes.append(f"{source.name}: partial/incomplete AI read; unverified pages {missing}")
        merged = _merge_groups(responses[index], source.incomplete)
        got = _to_months({"statements": merged}, name_candidates, source.name)
        months.extend(got)
        if responses[index] and not got:
            notes.append(f"{source.name}: not read as a bank statement")
    pi = _bounded_env("VISION_PRICE_IN", PRICE_IN, 0, 1000)
    po = _bounded_env("VISION_PRICE_OUT", PRICE_OUT, 0, 1000)
    usage = {"model": MODEL(), "input_tokens": tin, "output_tokens": tout,
             "cost_usd": round(tin / 1e6 * pi + tout / 1e6 * po, 5), "raw": raw, "files": file_metadata,
             "calls": attempts, "groups": len(jobs), "groups_succeeded": len(raw),
             "partial": extra_files or any(s.incomplete for s in sources) or any(m.incomplete for m in months),
             "budget_exhausted": next_job < len(jobs) or bool(pending),
             "elapsed_ms": int((time.monotonic() - started) * 1000)}
    return months, notes, usage
