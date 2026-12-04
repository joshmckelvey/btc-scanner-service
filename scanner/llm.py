"""Optional LLM fallback for statements the rule-based reader cannot tie out. Off unless LLM_API_KEY is set.
OpenAI-compatible chat API. The model only EXTRACTS facts as JSON; every pass/fail rule still runs in rules.py."""
from __future__ import annotations
import datetime as dt
import json
import os
import urllib.request

from .rules import MonthResult, name_match

PROMPT = (
    "You read US bank statement text. Return ONLY JSON: {\"statements\":[{\"period_start\":\"YYYY-MM-DD\",\"period_end\":\"YYYY-MM-DD\","
    "\"account_type\":\"business|personal|unclear\",\"holder\":\"\",\"bank\":\"\",\"last4\":\"\",\"beginning_balance\":number|null,"
    "\"ending_balance\":number|null,\"total_deposits\":number|null,\"total_withdrawals\":number|null,"
    "\"negative_balance_days\":integer|null}]}. total_deposits is ALL credits for the period as printed by the bank. "
    "Use null when not printed. One entry per statement period. No commentary."
)


def enabled() -> bool:
    return bool(os.environ.get("LLM_API_KEY"))


def _call(text: str) -> dict:
    url = os.environ.get("LLM_BASE_URL", "https://api.openai.com/v1") + "/chat/completions"
    body = json.dumps({"model": os.environ.get("LLM_MODEL", "gpt-4o-mini"), "temperature": 0,
                       "response_format": {"type": "json_object"},
                       "messages": [{"role": "system", "content": PROMPT}, {"role": "user", "content": text[:60000]}]}).encode()
    req = urllib.request.Request(url, data=body, headers={"Authorization": "Bearer " + os.environ["LLM_API_KEY"], "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=int(os.environ.get("LLM_TIMEOUT_S", "40"))) as r:
        return json.loads(json.load(r)["choices"][0]["message"]["content"])


def extract(text: str, name_candidates: list[str], call=_call) -> list[MonthResult]:
    out = []
    data = call(text)
    for s in data.get("statements", []):
        try:
            a = dt.date.fromisoformat(s["period_start"]); b = dt.date.fromisoformat(s["period_end"])
        except Exception:
            continue
        mid = a + (b - a) / 2
        dep = s.get("total_deposits")
        conf = 0.8 if dep is not None else 0.0
        bb, eb, wd = s.get("beginning_balance"), s.get("ending_balance"), s.get("total_withdrawals")
        notes = ["read by LLM"]
        reconciled = False
        if dep is not None and None not in (bb, eb, wd):
            try:
                tied = abs(float(bb) + float(dep) - abs(float(wd)) - float(eb)) <= max(5.0, 0.005 * abs(float(eb)))
            except (TypeError, ValueError):
                tied = False
            if tied:
                reconciled = True
            else:
                conf = 0.5; notes.append("LLM numbers do not tie to balances")
        # The model does not return a daily-balance series, so the negative-day count is unverified.
        out.append(MonthResult(month=f"{mid.year:04d}-{mid.month:02d}", gross_deposits=float(dep) if dep is not None else None,
                               negative_days=None, negative_days_complete=False, confidence=conf, bank=s.get("bank", ""), last4=str(s.get("last4") or ""),
                               holder_text_match=name_match(name_candidates, s.get("holder", "")) if name_candidates else "no",
                               account_type=s.get("account_type", "unclear"), notes=notes, deposits_reconciled=reconciled))
    return out
