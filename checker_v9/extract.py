"""Read statement PDFs with Claude and return structured ledger data.

The model only READS (who owns the account, dates, balances, every transaction).
All math and every pass/fail decision happens in plain code (ledger.py / decide.py),
so a decision can always be traced back to a page.
"""
from __future__ import annotations

import base64
import json
import time

from .config import settings
from .pdfinfo import is_encrypted, split_pdf

PROMPT_VERSION = "2026-12-10.6"

TOOL = {
    "name": "record_pages",
    "description": "Record everything read from these bank statement pages.",
    "input_schema": {
        "type": "object",
        "properties": {
            "pages": {
                "type": "array",
                "description": "One entry for EVERY page in this chunk.",
                "items": {
                    "type": "object",
                    "properties": {
                        "page": {"type": "integer", "description": "Page number in the ORIGINAL file."},
                        "content_type": {
                            "type": "string",
                            "enum": ["bank_statement", "transaction_history", "application_or_other", "blank", "unreadable"],
                        },
                        "fully_readable": {"type": "boolean"},
                        "printed_page_number": {"type": ["integer", "null"], "description": "From 'Page X of Y', else null."},
                        "printed_page_total": {"type": ["integer", "null"]},
                    },
                    "required": ["page", "content_type", "fully_readable"],
                },
            },
            "accounts": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "account_ref": {"type": "string", "description": "Short id you assign (A1, A2...). Reuse refs given in the context."},
                        "bank_name": {"type": ["string", "null"]},
                        "holder_names": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "Account owner lines EXACTLY as printed for THIS account (include DBA lines). Names only: not the mailing address, not bank product names.",
                        },
                        "account_last4": {"type": ["string", "null"], "description": "Last four digits only."},
                        "product_label": {"type": ["string", "null"], "description": "The account/product name as printed, including any sub-account or share ID, e.g. 'Business Advantage Checking', 'Share Draft ID 71'. Give the SAME label every time the same account appears."},
                        "account_type": {"type": "string", "enum": ["business", "personal", "unclear"],
                                         "description": "business = a business product or a business/DBA name in the title. personal = a consumer product titled only in an individual's name. Otherwise unclear."},
                        "other_business_account": {"type": ["string", "null"],
                                                   "description": "If transactions on THIS account show transfers to or from a different account held in the business's name, quote that description briefly (e.g. 'Online transfer to Maharaj Trucking LLC Business Checking ...0916'). Otherwise null."},
                        "labelled_primary": {"type": "boolean", "description": "True ONLY if the statement itself explicitly labels this account as the primary account (e.g. 'Your primary account'). Otherwise false."},
                        "ownership": {
                            "type": "object",
                            "properties": {
                                "matches_business": {"type": "string", "enum": ["yes", "no", "unclear"]},
                                "relationship": {
                                    "type": "string",
                                    "enum": ["same_entity", "dba", "sole_proprietor", "different_entity", "unclear"],
                                },
                                "evidence": {"type": "string", "description": "What on which page supports this."},
                            },
                            "required": ["matches_business", "relationship", "evidence"],
                        },
                    },
                    "required": ["account_ref", "holder_names", "ownership"],
                },
            },
            "sections": {
                "type": "array",
                "description": "One per account per statement period (a PDF can hold several).",
                "items": {
                    "type": "object",
                    "properties": {
                        "account_ref": {"type": "string"},
                        "section_type": {"type": "string", "enum": ["monthly_statement", "transaction_history"]},
                        "period_start": {"type": ["string", "null"], "description": "YYYY-MM-DD, first day covered as printed."},
                        "period_end": {"type": ["string", "null"], "description": "YYYY-MM-DD, last day covered as printed."},
                        "opening_balance": {"type": ["number", "null"], "description": "Balance BEFORE the first day's activity (beginning/previous balance). Negative if overdrawn."},
                        "closing_balance": {"type": ["number", "null"]},
                        "printed_total_credits": {"type": ["number", "null"], "description": "Printed total of ALL deposits/credits for this section, if printed. Do not compute."},
                        "printed_total_debits": {"type": ["number", "null"]},
                        "transactions_complete": {"type": "boolean", "description": "True if every transaction row of this section that appears ON THE PAGES YOU WERE GIVEN was readable and recorded. A section that continues on later pages you were not given is still true. False only if rows on these pages could not be read."},
                        "continues_from_previous_chunk": {"type": "boolean"},
                        "pages": {"type": "array", "items": {"type": "integer"}},
                        "transactions": {
                            "type": "array",
                            "description": "EVERY posted transaction, chronological. amount: credits/deposits positive, debits/withdrawals/fees negative.",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "date": {"type": "string", "description": "YYYY-MM-DD"},
                                    "amount": {"type": "number"},
                                    "page": {"type": "integer"},
                                },
                                "required": ["date", "amount"],
                            },
                        },
                        "daily_balances": {
                            "type": "array",
                            "description": "End-of-day balances that are PRINTED (daily balance table, or the final running balance for a date). Never computed.",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "date": {"type": "string"},
                                    "balance": {"type": "number"},
                                    "page": {"type": "integer"},
                                },
                                "required": ["date", "balance"],
                            },
                        },
                    },
                    "required": ["account_ref", "section_type", "transactions_complete", "transactions", "daily_balances"],
                },
            },
            "notes": {"type": "string"},
        },
        "required": ["pages", "accounts", "sections"],
    },
}

INSTRUCTIONS = """You are reading original bank documents for a business-funding underwriting file. \
Your job is ONLY to read accurately and record what is printed. Do not judge whether the applicant qualifies.

Application on file
- Business name: {business_name}
- DBA / trade name: {dba_name}
- Owner name(s): {owner_names}

This is pages {first_page}-{last_page} of {total_pages} of the file "{filename}". \
Report page numbers as ORIGINAL file page numbers (the first page you see is page {first_page}).
{context}
Rules
1. Read every page. Classify each one. A page is "unreadable" only if you truly cannot read it; an unfamiliar layout is not unreadable.
2. A file may contain several months, several accounts, or non-statement pages (applications, IDs, voided checks). Keep each account separate. \
Sub-accounts under one member or account number (a credit union's share, share draft and tax accounts; checking and savings on a combined statement) are SEPARATE accounts with their own account_ref. \
Never attach one account's owner, dates, deposits or balances to another account, even if the last four digits look alike.
3. Record EVERY transaction row with its real posting date (YYYY-MM-DD; infer the year from the statement period). \
Do not summarize, skip, or estimate. Credits/deposits are positive, debits negative. \
Amounts printed with a trailing minus ("125.00-"), in parentheses, or marked DR/OD are NEGATIVE for balances and debits.
4. Include ALL credits as printed (transfers in, loan proceeds, refunds, reversals). Do not exclude anything.
5. printed_total_credits: only a total that is actually printed for that account and period. If none is printed, use null and still record the transactions.
6. opening_balance is the balance before the first day's activity (often labelled beginning/previous balance, or the prior day's closing balance). \
closing_balance is the ending balance as printed.
7. daily_balances: only balances actually printed. If there is a daily-balance table, record each line. \
If rows show a running balance, record the balance after the LAST transaction of each date. Never compute a balance yourself. Overdrawn balances are negative.
8. If something is not printed or not readable, use null / transactions_complete=false. Unknown is never zero. \
A section that clearly shows no deposits has zero credit transactions and transactions_complete=true.
9. Ownership: compare the account's printed owner lines to the application. Use meaning, not spelling. \
Punctuation, apostrophes, capitalization, "&" vs "and", small words ("of", "the"), and legal suffixes (LLC, Inc, Corp) are harmless differences -> "yes". \
A printed DBA line linking the names, or the owner's personal name with the business as DBA, is a legitimate match (relationship "dba" or "sole_proprietor"). \
A genuinely different company or person is "no". Bank product labels are not owner names. Use only evidence printed for THIS account. \
An individual's own name on the account is a sole-proprietor match ("yes") when that person is an owner on the application or their surname is part of the business name (ANDY MAHARAJ for Maharaj Trucking). \
Judge ownership only from pages that print the account title. If the pages you were given are disclosures or boilerplate with no account title, answer "unclear" with evidence "no account title on these pages" — never "no".
10. Only the last four digits of any account number.
11. labelled_primary is true only when the bank's own printed wording calls this account the primary account. Never infer it from order, size or activity.
12. Record POSTED ledger activity only. Do not record pending items, memo holds, authorizations or "available balance" adjustments as transactions. \
For balances use the posted / ledger / collected end-of-day balance; if both a ledger balance and an available balance are printed, use the ledger balance.
13. Do not record the same transaction twice: check images, deposit-slip images and summary sections that repeat rows already listed are not additional transactions.
14. You were given only some pages of the file. transactions_complete describes the rows on THESE pages only; it is true when you read all of them, even if the statement continues on later pages.
"""


class ExtractionError(Exception):
    pass


def _client():
    import anthropic

    if not settings.anthropic_api_key:
        raise ExtractionError("ANTHROPIC_API_KEY is not set")
    return anthropic.Anthropic(api_key=settings.anthropic_api_key, max_retries=2, timeout=900)


def _call(pdf_bytes: bytes, prompt: str) -> dict:
    client = _client()
    content = [
        {
            "type": "document",
            "source": {"type": "base64", "media_type": "application/pdf", "data": base64.b64encode(pdf_bytes).decode()},
        },
        {"type": "text", "text": prompt + "\nRespond ONLY by calling the record_pages tool, exactly once, with everything you read."},
    ]
    last_err = None
    for attempt in range(3):
        try:
            with client.messages.stream(
                model=settings.model,
                max_tokens=32000,
                tools=[TOOL],
                tool_choice={"type": "auto"},   # current models reject a forced tool; the prompt requires the call instead
                messages=[{"role": "user", "content": content}],
            ) as stream:
                msg = stream.get_final_message()
            if msg.stop_reason == "max_tokens":
                raise ExtractionError("output_truncated")
            for block in msg.content:
                if block.type == "tool_use":
                    return block.input
            raise ExtractionError("no structured output returned")
        except ExtractionError as e:
            last_err = e
            if str(e) == "output_truncated":
                raise
        except Exception as e:  # provider / network problems: retry, never treat as a document problem
            last_err = e
        if attempt < 2:
            time.sleep(settings.connection_backoff * (attempt + 1))   # give a dropped connection time to recover
    raise ExtractionError(f"reader failed: {last_err}")


def _context(accounts: dict, open_section: dict | None) -> str:
    if not accounts:
        return ""
    lines = ["\nContext from earlier pages of this same file (reuse these account_refs for the same accounts):"]
    for ref, a in accounts.items():
        lines.append(f"- {ref}: {a.get('bank_name')} ...{a.get('account_last4')} owner lines {a.get('holder_names')}")
    if open_section:
        lines.append(
            f"The previous pages ended inside a section for {open_section['account_ref']} "
            f"({open_section.get('period_start')} to {open_section.get('period_end')}). If these pages continue it, "
            "set continues_from_previous_chunk=true and repeat the same account_ref, period_start and period_end."
        )
    return "\n".join(lines) + "\n"


def _merge_section(dst: dict, src: dict) -> None:
    for k in ("period_start", "period_end", "opening_balance", "closing_balance", "printed_total_credits", "printed_total_debits"):
        if dst.get(k) is None and src.get(k) is not None:
            dst[k] = src[k]
    dst["transactions_complete"] = bool(dst.get("transactions_complete")) and bool(src.get("transactions_complete"))
    new = src.get("transactions", [])
    if len(new) >= 3:
        # A later page that only re-lists rows already recorded (a "deposits" or "checks" recap) adds nothing.
        from collections import Counter
        have = Counter((t.get("date"), round(float(t.get("amount", 0)), 2)) for t in dst.get("transactions", []))
        need = Counter((t.get("date"), round(float(t.get("amount", 0)), 2)) for t in new)
        if all(have[k] >= v for k, v in need.items()):
            new = []
    dst["transactions"] = dst.get("transactions", []) + new
    dst["daily_balances"] = dst.get("daily_balances", []) + src.get("daily_balances", [])
    dst["pages"] = sorted(set(dst.get("pages", []) + src.get("pages", [])))


class Assembler:
    """Merges the reader's per-chunk outputs for one file, in page order, into one reading."""

    def __init__(self) -> None:
        self.accounts: dict[str, dict] = {}
        self.sections: list[dict] = []
        self.pages: list[dict] = []
        self.notes: list[str] = []
        self.open_section: dict | None = None

    def add(self, out: dict) -> None:
        self.pages.extend(out.get("pages") or [])
        if out.get("notes"):
            self.notes.append(out["notes"])
        for a in out.get("accounts") or []:
            ref = a["account_ref"]
            if ref not in self.accounts:
                self.accounts[ref] = a
                continue
            old = self.accounts[ref]
            for k in ("bank_name", "account_last4", "product_label"):
                if not old.get(k) and a.get(k):
                    old[k] = a[k]
            for h in a.get("holder_names") or []:
                if h not in old["holder_names"]:
                    old["holder_names"].append(h)
            old["labelled_primary"] = bool(old.get("labelled_primary")) or bool(a.get("labelled_primary"))
            if (old.get("account_type") or "unclear") == "unclear" and a.get("account_type"):
                old["account_type"] = a["account_type"]
            old["other_business_account"] = old.get("other_business_account") or a.get("other_business_account")
            rank = {"yes": 2, "unclear": 1, "no": 0}
            if rank[a["ownership"]["matches_business"]] > rank[old["ownership"]["matches_business"]]:
                old["ownership"] = a["ownership"]
        last = None
        for s in out.get("sections") or []:
            s["pages"] = s.get("pages") or []
            s["transactions"] = s.get("transactions") or []
            s["daily_balances"] = s.get("daily_balances") or []
            target = None
            for existing in self.sections:
                if (existing["account_ref"] == s["account_ref"] and s.get("period_start") and s.get("period_end")
                        and existing.get("period_start") == s.get("period_start")
                        and existing.get("period_end") == s.get("period_end")):
                    target = existing
                    break
            if target is None and s.get("continues_from_previous_chunk") and self.open_section is not None \
                    and self.open_section["account_ref"] == s["account_ref"]:
                target = self.open_section
            if target is not None:
                _merge_section(target, s)
                last = target
            else:
                self.sections.append(s)
                last = s
        self.open_section = last

    def result(self) -> dict:
        return {
            "prompt_version": PROMPT_VERSION, "model": settings.model, "pages": self.pages,
            "accounts": list(self.accounts.values()), "sections": self.sections, "notes": " | ".join(self.notes),
        }


def extract_pdf(data: bytes, filename: str, total_pages: int, application: dict, _depth_chunk: int | None = None) -> dict:
    """Read a whole PDF (in page chunks, in order) and merge into one result."""
    chunk = _depth_chunk or settings.chunk_pages
    asm = Assembler()
    start = 0
    while start < total_pages:
        end = min(start + chunk, total_pages)
        whole = start == 0 and end == total_pages and not is_encrypted(data)
        part = data if whole else split_pdf(data, start, end)   # split_pdf also writes a decrypted copy
        prompt = INSTRUCTIONS.format(
            business_name=application.get("business_name") or "(not provided)",
            dba_name=application.get("dba_name") or "(none)",
            owner_names=", ".join(application.get("owner_names") or []) or "(not provided)",
            first_page=start + 1, last_page=end, total_pages=total_pages, filename=filename,
            context=_context(asm.accounts, asm.open_section),
        )
        try:
            out = _call(part, prompt)
        except ExtractionError as e:
            if str(e) == "output_truncated" and chunk > 2:
                # Dense pages: re-read the whole file in smaller chunks rather than accept a cut-off ledger.
                return extract_pdf(data, filename, total_pages, application, _depth_chunk=max(2, chunk // 3))
            raise
        asm.add(out)
        start = end
    return asm.result()


def application_key(application: dict) -> str:
    return json.dumps(
        [application.get("business_name"), application.get("dba_name"), sorted(application.get("owner_names") or [])],
        sort_keys=True,
    )
