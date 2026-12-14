"""The judgement step: a reviewer's common sense on top of the calculated facts.

Code calculates everything numeric (coverage, deposits, negative days) and enforces the limits.
The judge answers only the questions rigid rules keep getting wrong:
  - which entries are really the same account,
  - which account is the business's operating account,
  - whether that account is acceptable as the business on the application.
Its answer is then run back through the same calculations, so it can never approve a pack that
fails the minimums or is missing a whole month, and never decline one that passes.

If the judge cannot be reached, the rule-based result stands. Clean packs skip the judge entirely.
"""
from __future__ import annotations

import json
import logging
import os

from .config import settings
from .decide import _best, _month_out, decide, render_report
from .ledger import _concurrent, _dedupe, analyze_account
from .ownership import owner_lines

log = logging.getLogger("checker")

TOOL = {
    "name": "record_judgement",
    "description": "Record your decision about this pack's accounts.",
    "input_schema": {
        "type": "object",
        "properties": {
            "same_account_groups": {
                "type": "array",
                "description": "Groups of account indexes that are really ONE account split across documents. Usually empty.",
                "items": {"type": "array", "items": {"type": "integer"}},
            },
            "chosen_account": {"type": ["integer", "null"], "description": "Index of the business's operating account to review, or null if none is acceptable."},
            "acceptable": {"type": "boolean", "description": "True if the chosen account can be accepted as the business on the application."},
            "account_type": {"type": "string", "enum": ["business", "personal_used_for_business", "personal", "unclear"]},
            "message_to_applicant": {"type": "string", "description": "Required when not acceptable: one short, specific, friendly message. Empty otherwise."},
            "reason": {"type": "string", "description": "One or two sentences on why, for the internal record."},
        },
        "required": ["same_account_groups", "chosen_account", "acceptable", "account_type", "message_to_applicant", "reason"],
    },
}


def policy_text() -> str:
    path = settings.policy_file or os.path.join(os.path.dirname(__file__), "policy.md")
    with open(path, encoding="utf-8") as f:
        return f.read()


def build_case(accounts: list[dict], window: dict, application: dict, baseline: dict) -> dict:
    return {
        "application": {"business_name": application.get("business_name"), "dba_name": application.get("dba_name") or None,
                        "owner_names": application.get("owner_names") or []},
        "review_window": baseline["window"],
        "accounts": [
            {
                "index": i,
                "bank": a["bank_name"], "last4": a["last4"], "product_label": a.get("product_label"),
                "owner_lines_printed": owner_lines(a["holder_names"]),
                "bank_labels_it_primary": bool(a.get("primary")),
                "reader_account_type": a.get("account_type"),
                "reader_saw_other_business_account": a.get("other_business_account"),
                "reader_ownership_view": a.get("ownership") or {},
                "name_check": {k: a["match"].get(k) for k in ("matched", "score", "how")},
                "months": [
                    {"month": m["label"], "role": m["role"], "coverage": m["coverage"],
                     "missing_ranges": [(x.isoformat(), y.isoformat()) for x, y in m["gaps"]],
                     "gross_deposits": m["deposits"], "negative_days_on_supplied_days": m.get("negative_days_in_covered_period"),
                     "statement_periods": [(s["period_start"], s["period_end"]) for s in m["sources"]]}
                    for m in a.get("months", [])
                ],
            }
            for i, a in enumerate(accounts) if a.get("in_window")
        ],
        "rule_based_result": {"outcome": baseline["outcome"], "reason": baseline["reason"],
                              "applicant_message": baseline["applicant_message"],
                              "account_last4": (baseline.get("account") or {}).get("last4")},
    }


def needs_judgement(baseline: dict, accounts: list[dict]) -> bool:
    """Clean packs are decided by the rules alone: one account, an exact name, nothing unusual."""
    if baseline.get("technical_problems"):
        return False                                   # nothing to judge; it is our failure, not a grey area
    live = [a for a in accounts if a.get("in_window")]
    if not live:
        return False
    if len(live) > 1:
        return True
    m = live[0]["match"]
    exact = m["matched"] and not m.get("inexact") and (m["score"] == 100 or m["how"].startswith("documented"))
    personal = (live[0].get("account_type") or "") == "personal"
    return (not exact) or personal


def ask(case: dict) -> dict:
    """One model call. Raises on any failure; the caller falls back to the rule-based result."""
    from .extract import _client

    prompt = (policy_text() + "\n\nHere is the pack, already read and calculated:\n\n" + json.dumps(case, indent=1, default=str)
              + "\n\nDecide, then respond ONLY by calling the record_judgement tool exactly once.")
    msg = _client().messages.create(model=settings.judge_model or settings.model, max_tokens=2000, tools=[TOOL],
                                    tool_choice={"type": "auto"}, messages=[{"role": "user", "content": prompt}])
    for block in msg.content:
        if block.type == "tool_use":
            return block.input
    raise RuntimeError("judge returned no decision")


def _merge(accounts: list[dict], groups: list[list[int]], notes: list[str]) -> dict[int, dict]:
    """Join entries the judge says are one account. Entries covering the same days are never joined."""
    by_index = {i: a for i, a in enumerate(accounts)}
    for grp in groups or []:
        idx = [i for i in dict.fromkeys(grp) if i in by_index]
        if len(idx) < 2:
            continue
        keep = by_index[idx[0]]
        for i in idx[1:]:
            other = by_index[i]
            if other is keep:
                continue
            if _concurrent(keep, other):
                notes.append(f"Judgement asked to join accounts ending {keep['last4']} and {other['last4']}, "
                             "but both have statements for the same days, so they were kept separate.")
                continue
            keep["sections"] += other["sections"] + other.get("undated_sections", [])
            for h in other["holder_names"]:
                if h not in keep["holder_names"]:
                    keep["holder_names"].append(h)
            keep["primary"] = keep.get("primary") or other.get("primary")
            keep["last4"] = keep["last4"] or other["last4"]
            if other["match"]["matched"] and not keep["match"]["matched"]:
                keep["match"] = other["match"]
            _dedupe(keep)
            accounts[:] = [a for a in accounts if a is not other]
            for k, v in list(by_index.items()):
                if v is other:
                    by_index[k] = keep
            notes.append(f"Judgement: entries for the account ending {keep['last4']} were treated as one account.")
    return by_index


def decide_with_judgement(file_infos: list[dict], accounts: list[dict], window: dict, application: dict, cfg, asker=None) -> dict:
    baseline = decide(file_infos, accounts, window, application, cfg)
    if not getattr(cfg, "judge", False) or not needs_judgement(baseline, accounts):
        baseline["judgement"] = {"used": False}
        return baseline
    try:
        verdict = (asker or ask)(build_case(accounts, window, application, baseline))
        if not isinstance(verdict, dict) or "acceptable" not in verdict:
            raise ValueError("malformed judgement")
    except Exception as e:                              # the judge is an improvement, never a dependency
        log.warning("judgement unavailable, using rule-based result: %s", e)
        baseline["judgement"] = {"used": False, "error": f"{type(e).__name__}: {str(e)[:200]}"}
        baseline["internal_notes"].append("Judgement step unavailable; the rule-based result was used.")
        return baseline

    notes: list[str] = []
    by_index = _merge(accounts, verdict.get("same_account_groups") or [], notes)
    for a in accounts:
        analyze_account(a, window)
    chosen = by_index.get(verdict.get("chosen_account")) if verdict.get("chosen_account") is not None else None
    business = application.get("business_name") or "your business"
    record = {"used": True, "acceptable": bool(verdict.get("acceptable")), "account_type": verdict.get("account_type"),
              "chosen_last4": chosen["last4"] if chosen else None, "reason": (verdict.get("reason") or "")[:600]}

    if verdict.get("acceptable") and chosen is not None and chosen.get("in_window"):
        # Accepted: every number and limit is recalculated for that account by the normal rules.
        result = _best(file_infos, accounts, window, application, cfg, force=chosen)
        result.pop("_candidate", None)
        if not chosen["match"]["matched"]:
            notes.append(f"Judgement accepted the account in the name {', '.join(owner_lines(chosen['holder_names'])[:2])} "
                         f"as {business}: {record['reason']}")
    else:
        # Not accepted: nothing qualifies on this pack until the applicant fixes it.
        result = baseline
        who = ", ".join(owner_lines((chosen or {}).get("holder_names") or [])[:2])
        msg = (verdict.get("message_to_applicant") or "").strip()[:500]
        if not msg:
            msg = (f"The statements we received are for {who or 'a different account'}, but your application is for {business}. "
                   f"Please upload the bank statements for {business}'s business account.")
        result.update(outcome="needs_documents", deliver_full_pack=False, applicant_message=msg, required_corrections=[msg],
                      optional_corrections=[], failed_requirements=[], averages=None, qualified_with_gaps=[],
                      reason="Judgement: " + (record["reason"] or "the account is not acceptable as the business on the application."))
        result["review"] = {"held": False, "kind": None, "reason": ""}
        if result.get("account"):
            result["account"]["selected"] = False
        for m in result.get("months", []):
            m["in_average"] = False
    result["internal_notes"] = result.get("internal_notes", []) + notes
    result["judgement"] = record
    result["report_markdown"] = render_report(result, business) + f"\n\n**Judgement:** {record['reason']}"
    return result
