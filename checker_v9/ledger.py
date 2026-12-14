"""Deterministic math on what the reader recorded.

- Groups sections into real accounts (bank + last four + owner; last four alone is not enough).
- Never splices accounts: every figure for the selected account comes from that account only.
- Allocates activity to calendar months by actual transaction date.
- Unknown is never zero; partial is labelled partial.
"""
from __future__ import annotations

from datetime import date, timedelta

from rapidfuzz import fuzz

from .ownership import account_matches, name_score
from .window import daterange, month_bounds, month_label_long

ONE = timedelta(days=1)


def _d(s) -> date | None:
    try:
        return date.fromisoformat(str(s)[:10])
    except Exception:
        return None


def _bank(s: str | None) -> str:
    return "".join(c for c in (s or "").lower() if c.isalnum())


# ---------------------------------------------------------------- sections

def normalize_section(raw: dict, file_id: str, filename: str, order: int) -> dict:
    txs = []
    for t in raw.get("transactions") or []:
        d = _d(t.get("date"))
        if d is not None and isinstance(t.get("amount"), (int, float)):
            txs.append({"date": d, "amount": float(t["amount"]), "page": t.get("page")})
    daily = {}
    for b in raw.get("daily_balances") or []:
        d = _d(b.get("date"))
        if d is not None and isinstance(b.get("balance"), (int, float)):
            daily[d] = float(b["balance"])
    ps, pe = _d(raw.get("period_start")), _d(raw.get("period_end"))
    derived = False
    if (ps is None or pe is None) and raw.get("section_type") == "transaction_history":
        dates = [t["date"] for t in txs] + list(daily)
        if dates:
            ps, pe, derived = ps or min(dates), pe or max(dates), True
    if ps and pe and ps > pe:
        ps = pe = None
    sec = {
        "file_id": file_id, "filename": filename, "order": order,
        "type": raw.get("section_type") or "monthly_statement",
        "period_start": ps, "period_end": pe, "period_derived": derived,
        "opening": raw.get("opening_balance"), "closing": raw.get("closing_balance"),
        "printed_credits": raw.get("printed_total_credits"),
        "printed_debits": raw.get("printed_total_debits"),
        "complete": bool(raw.get("transactions_complete")), "reader_complete": bool(raw.get("transactions_complete")),
        "pages": sorted(set(raw.get("pages") or [])),
        "txs": txs, "daily": daily,
    }
    _reconcile(sec)
    _eod_series(sec)
    return sec


def _reconcile(sec: dict) -> None:
    """Decide from the ASSEMBLED ledger whether the section is complete and trustworthy.

    A chunk can say "not complete" only because the statement continued on later pages. So the
    per-chunk flag is not the last word: if the assembled transactions reconcile opening to closing
    balance (and agree with any printed totals), the ledger is verified complete whatever the flag said.
    """
    total = sum(t["amount"] for t in sec["txs"])
    credits = sum(t["amount"] for t in sec["txs"] if t["amount"] > 0)
    debits = -sum(t["amount"] for t in sec["txs"] if t["amount"] < 0)
    sec["sum_credits"] = round(credits, 2)
    have_bal = isinstance(sec["opening"], (int, float)) and isinstance(sec["closing"], (int, float))
    ties = have_bal and abs(sec["opening"] + total - sec["closing"]) <= 1.00
    credits_ok = sec["printed_credits"] is None or abs(sec["printed_credits"] - credits) <= 1.00
    debits_ok = sec.get("printed_debits") is None or abs(abs(sec["printed_debits"]) - debits) <= 1.00
    totals_tie = (sec["printed_credits"] is not None and sec.get("printed_debits") is not None and credits_ok and debits_ok)
    if not sec["complete"] and sec["txs"] and ((ties and credits_ok) or totals_tie):
        sec["complete"] = True                      # verified by arithmetic after assembly
        sec["verified_by"] = "balances" if ties else "printed totals"
    if sec["complete"] and have_bal:
        sec["reconciled"] = bool(ties)
    else:
        sec["reconciled"] = None
    sec["credits_agree"] = (abs(sec["printed_credits"] - credits) <= 1.00) if (sec["complete"] and sec["printed_credits"] is not None) else None


def _eod_series(sec: dict) -> None:
    """End-of-day balance for each day of the section; None where it is not supported."""
    sec["eod"] = {}
    if not (sec["period_start"] and sec["period_end"]):
        return
    by_day: dict[date, float] = {}
    has_tx: set[date] = set()
    for t in sec["txs"]:
        by_day[t["date"]] = by_day.get(t["date"], 0.0) + t["amount"]
        has_tx.add(t["date"])
    can_compute = sec["complete"] and sec["reconciled"] is not False
    bal = sec["opening"] if isinstance(sec["opening"], (int, float)) else None
    for d in daterange(sec["period_start"], sec["period_end"]):
        if d in sec["daily"]:
            bal = sec["daily"][d]                       # printed balance always wins
        elif bal is not None and d not in has_tx and sec["complete"]:
            pass                                        # no activity: carry the known balance
        elif bal is not None and can_compute:
            bal = bal + by_day.get(d, 0.0)
        else:
            bal = None                                  # unknown, not zero
        sec["eod"][d] = None if bal is None else round(bal, 2)


# ---------------------------------------------------------------- accounts

def _label(text) -> frozenset:
    import re
    return frozenset(re.findall(r"[a-z0-9]+", (text or "").lower())) - {"id", "account", "acct", "no", "number", "the"}


def _label_similarity(x: frozenset, y: frozenset) -> float:
    if not x or not y:
        return 0.5                                   # nothing printed on one side: neither for nor against
    if x == y:
        return 1.0
    jac = len(x & y) / len(x | y)
    return max(jac, fuzz.token_sort_ratio(" ".join(sorted(x)), " ".join(sorted(y))) / 100 - 0.2)


_KINDS = {
    "checking": {"checking", "chkg", "chk", "check", "draft", "dda"},
    "savings": {"savings", "saving", "share", "shares", "money", "market", "mma", "certificate", "cd"},
    "tax": {"tax", "taxes", "escrow"},
    "loan": {"loan", "credit", "card", "loc", "mortgage"},
}


def _kinds(label: frozenset) -> set:
    k = {name for name, words in _KINDS.items() if label & words}
    if "checking" in k:
        k.discard("savings")                         # "share draft" is a checking account
    return k


def _kind_conflict(x: frozenset, y: frozenset) -> bool:
    """The two labels name different kinds of account (savings vs checking). Wording differences are not a conflict."""
    kx, ky = _kinds(x), _kinds(y)
    return bool(kx) and bool(ky) and not (kx & ky)


def _raw_continuous(raw_sections: list[dict], g: dict) -> bool:
    """A statement being added opens on the balance one of the group's statements closed on (or the reverse)."""
    for r in raw_sections:
        rs, re_ = _d(r.get("period_start")), _d(r.get("period_end"))
        ro, rc = r.get("opening_balance"), r.get("closing_balance")
        for s in g["sections"]:
            if rs and s["period_end"] and isinstance(ro, (int, float)) and isinstance(s["closing"], (int, float)) \
                    and 0 <= (rs - s["period_end"]).days <= 8 and abs(ro - s["closing"]) <= 0.01 and abs(ro) > 1.00:
                return True
            if re_ and s["period_start"] and isinstance(rc, (int, float)) and isinstance(s["opening"], (int, float)) \
                    and 0 <= (s["period_start"] - re_).days <= 8 and abs(rc - s["opening"]) <= 0.01 and abs(rc) > 1.00:
                return True
    return False


def build_accounts(files: list[dict], application: dict, threshold: int) -> list[dict]:
    """Group what the reader recorded into real accounts.

    Two accounts the reader kept apart inside ONE document are different accounts, even when they share
    a number (a credit union's share, share-draft and tax sub-accounts under one member number).
    Across documents an account is matched on bank, last four, owner and its printed product label.
    """
    accounts: list[dict] = []

    def base_match(a: dict, g: dict) -> bool:
        if not (a.get("account_last4") and g["last4"] and a["account_last4"][-4:] == g["last4"]):
            return False
        b1, b2 = _bank(a.get("bank_name")), _bank(g["bank_name"])
        if b1 and b2 and fuzz.partial_ratio(b1, b2) < 80:
            return False
        h1, h2 = a.get("holder_names") or [], g["holder_names"]
        if h1 and h2 and max(name_score(x, y) for x in h1 for y in h2) < 80:
            return False                             # same digits, different owner: different account
        return True

    for order, f in enumerate(files):
        ex = f["extraction"]
        ref_map: dict[str, dict] = {}
        used: set[int] = set()
        pending = list(ex.get("accounts") or [])
        # Best label matches are assigned first so "Share" cannot take "Share Draft"'s place.
        scored = []
        for a in pending:
            la = _label(a.get("product_label"))
            best = max((_label_similarity(la, g["label"]) for g in accounts if base_match(a, g)), default=0)
            scored.append((best, a, la))
        for _, a, la in sorted(scored, key=lambda x: -x[0]):
            cands = [(_label_similarity(la, g["label"]), g) for g in accounts
                     if id(g) not in used and base_match(a, g) and not _kind_conflict(la, g["label"])]
            good = [c for c in cands if c[0] >= 0.5]
            if good:
                g = max(good, key=lambda c: c[0])[1]
            else:
                # The label reads differently (a bank's activity printout vs its monthly statement). The same
                # account is still recognised by matching balances, or by being the only one it could be.
                mine = [x for x in ex.get("sections") or [] if x.get("account_ref") == a["account_ref"]]
                cont = [c[1] for c in cands if _raw_continuous(mine, c[1])]
                g = cont[0] if len(cont) == 1 else (cands[0][1] if len(cands) == 1 and not cont else None)
            if g is None:
                g = {
                    "bank_name": a.get("bank_name"), "last4": (a.get("account_last4") or "")[-4:] or None,
                    "holder_names": list(a.get("holder_names") or []), "product_label": a.get("product_label"),
                    "label": la, "ownership": a.get("ownership") or {}, "sections": [], "duplicates": [],
                    "primary": bool(a.get("labelled_primary")), "files": set(),
                    "account_type": a.get("account_type"), "other_business_account": a.get("other_business_account"),
                }
                accounts.append(g)
            else:
                g["primary"] = g.get("primary") or bool(a.get("labelled_primary"))
                if (g.get("account_type") or "unclear") == "unclear":
                    g["account_type"] = a.get("account_type") or g.get("account_type")
                g["other_business_account"] = g.get("other_business_account") or a.get("other_business_account")
                g["label"] = g["label"] or la
                g["product_label"] = g["product_label"] or a.get("product_label")
                for h in a.get("holder_names") or []:
                    if h not in g["holder_names"]:
                        g["holder_names"].append(h)
                rank = {"yes": 2, "unclear": 1, "no": 0}
                if rank.get((a.get("ownership") or {}).get("matches_business"), 1) > rank.get(g["ownership"].get("matches_business"), 1):
                    g["ownership"] = a["ownership"]
                g["bank_name"] = g["bank_name"] or a.get("bank_name")
            used.add(id(g))
            g.setdefault("files", set()).add(f["file_id"])
            ref_map[a["account_ref"]] = g
        for s in ex.get("sections") or []:
            g = ref_map.get(s.get("account_ref"))
            if g is None:
                g = {"bank_name": None, "last4": None, "holder_names": [], "product_label": None, "label": frozenset(),
                     "ownership": {}, "sections": [], "duplicates": [], "primary": False, "files": {f["file_id"]}}
                accounts.append(g)
                ref_map[s.get("account_ref")] = g
            g["sections"].append(normalize_section(s, f["file_id"], f["filename"], order))

    accounts = _merge_continuous(accounts)
    for g in accounts:
        g["match"] = account_matches(g, application, threshold)
        _dedupe(g)
    return accounts


def _continuous(a: dict, b: dict) -> bool:
    """True if a statement in one group ends on the exact balance the next statement in the other opens with."""
    for x, y in ((a, b), (b, a)):
        for sa in x["sections"]:
            for sb in y["sections"]:
                if (sa["closing"] is not None and sb["opening"] is not None and sa["period_end"] and sb["period_start"]
                        and 0 <= (sb["period_start"] - sa["period_end"]).days <= 3
                        and abs(float(sa["closing"]) - float(sb["opening"])) <= 0.01 and abs(float(sa["closing"])) > 1.00):
                    return True
    return False


def _concurrent(a: dict, b: dict) -> bool:
    """Two ledgers that cover the same days cannot be one account (sub-accounts printed side by side)."""
    for sa in a["sections"]:
        for sb in b["sections"]:
            if not (sa["period_start"] and sa["period_end"] and sb["period_start"] and sb["period_end"]):
                continue
            overlap = (min(sa["period_end"], sb["period_end"]) - max(sa["period_start"], sb["period_start"])).days + 1
            if overlap > 3:
                return True
    return False


def _merge_continuous(accounts: list[dict]) -> list[dict]:
    """A bank rename/merger (or a statement that omits the account number) must not split one account.

    Groups are joined only on hard evidence: same owner, same last four (or one side not printed),
    AND one statement's closing balance equal to the next statement's opening balance.
    """
    changed = True
    while changed:
        changed = False
        for i, a in enumerate(accounts):
            for b in accounts[i + 1:]:
                if a["last4"] and b["last4"] and a["last4"] != b["last4"]:
                    continue
                if not (a["holder_names"] and b["holder_names"]):
                    continue
                if max(name_score(x, y) for x in a["holder_names"] for y in b["holder_names"]) < 80:
                    continue
                if _concurrent(a, b):
                    continue                         # both have statements for the same days: different accounts
                if _kind_conflict(a.get("label") or frozenset(), b.get("label") or frozenset()):
                    continue                         # a savings and a checking account are never one account
                if not _continuous(a, b):
                    continue
                latest = max((a, b), key=lambda g: max((s["period_end"] for s in g["sections"] if s["period_end"]), default=date.min))
                names = [n for n in dict.fromkeys([a["bank_name"], b["bank_name"]]) if n]
                if len(names) > 1:
                    a.setdefault("notes", []).append(
                        "statements printed under " + " and ".join(names) + " were treated as one account "
                        "(same owner and account ending, consecutive closing/opening balances)")
                a["notes"] = a.get("notes", []) + b.get("notes", [])
                a["bank_name"] = latest["bank_name"] or a["bank_name"] or b["bank_name"]
                a["last4"] = a["last4"] or b["last4"]
                a["primary"] = a.get("primary") or b.get("primary")
                a["label"] = a.get("label") or b.get("label") or frozenset()
                a["files"] = a.get("files", set()) | b.get("files", set())
                for h in b["holder_names"]:
                    if h not in a["holder_names"]:
                        a["holder_names"].append(h)
                rank = {"yes": 2, "unclear": 1, "no": 0}
                if rank.get(b["ownership"].get("matches_business"), 1) > rank.get(a["ownership"].get("matches_business"), 1):
                    a["ownership"] = b["ownership"]
                a["sections"] += b["sections"]
                accounts.remove(b)
                changed = True
                break
            if changed:
                break
    return accounts


def _quality(s: dict) -> tuple:
    return (s["type"] == "monthly_statement", s["complete"], s["reconciled"] is not False,
            s["printed_credits"] is not None, len(s["txs"]), -s["order"])


def _dedupe(acct: dict) -> None:
    """Renamed copies / re-downloads of the same statement are counted once."""
    best: dict[tuple, dict] = {}
    undated = []
    for s in acct["sections"]:
        if not (s["period_start"] and s["period_end"]):
            undated.append(s)
            continue
        k = (s["period_start"], s["period_end"])
        if k not in best or _quality(s) > _quality(best[k]):
            if k in best:
                acct["duplicates"].append(best[k]["filename"])
            best[k] = s
        else:
            acct["duplicates"].append(s["filename"])
    acct["sections"] = sorted(best.values(), key=lambda s: s["period_start"])
    acct["undated_sections"] = undated


# ---------------------------------------------------------------- month metrics

def _runs(days: list[date]) -> list[tuple[date, date]]:
    out = []
    for d in sorted(days):
        if out and d - out[-1][1] == ONE:
            out[-1] = (out[-1][0], d)
        else:
            out.append((d, d))
    return out


def analyze_account(acct: dict, window: dict) -> dict:
    lo, hi = window["start"] - ONE, window["end"] + ONE
    # Days no statement prints (a statement that starts on the first business day, say) are still supported
    # when the earlier statement's closing balance equals the later one's opening balance: nothing posted in between.
    sections = list(acct["sections"])
    for a in acct["sections"]:
        for b in acct["sections"]:
            gap = (b["period_start"] - a["period_end"]).days - 1
            if not (1 <= gap <= 7):
                continue
            if not (isinstance(a["closing"], (int, float)) and isinstance(b["opening"], (int, float))
                    and abs(a["closing"] - b["opening"]) <= 0.01):
                continue
            g0, g1 = a["period_end"] + ONE, b["period_start"] - ONE
            if any(s["period_start"] <= g0 and s["period_end"] >= g1 for s in acct["sections"]):
                continue
            sections.append({
                "bridge": True, "type": "bridge", "file_id": a["file_id"], "filename": a["filename"], "order": a["order"],
                "period_start": g0, "period_end": g1, "opening": a["closing"], "closing": a["closing"],
                "printed_credits": None, "complete": True, "reconciled": True, "pages": [], "txs": [], "daily": {},
                "eod": {d: round(float(a["closing"]), 2) for d in daterange(g0, g1)},
            })
            note = (f"{g0:%B} {g0.day}" + (f"–{g1.day}" if g1 != g0 and g1.month == g0.month else (f"–{g1:%B} {g1.day}" if g1 != g0 else ""))
                    + f": not printed on any statement, but the prior closing balance equals the next opening balance "
                      f"(${a['closing']:,.2f}), so no activity occurred and the days count as covered")
            if note not in acct.setdefault("notes", []):
                acct["notes"].append(note)
    chosen: dict[date, dict] = {}
    for d in daterange(lo, hi):
        cands = [s for s in sections if s["period_start"] <= d <= s["period_end"]]
        if cands:
            chosen[d] = max(cands, key=_quality)

    # A single uncovered day sitting against covered days is a normal statement boundary
    # (e.g. an Oct 1-30 statement). Longer gaps are real gaps.
    tolerated: set[date] = set()
    for a, b in _runs([d for d in daterange(window["start"], window["end"]) if d not in chosen]):
        if a == b and ((a - ONE) in chosen or (a + ONE) in chosen):
            tolerated.add(a)

    months = []
    for ym in window["months"]:
        ms, me = month_bounds(ym)
        days = list(daterange(ms, me))
        covered = [d for d in days if d in chosen]
        gaps = _runs([d for d in days if d not in chosen and d not in tolerated])
        coverage = "missing" if not covered else ("partial" if gaps else "complete")
        secs = []
        for d in covered:
            if chosen[d] not in secs and not chosen[d].get("bridge"):
                secs.append(chosen[d])
        carried = [d.isoformat() for d in covered if chosen[d].get("bridge")]

        # ---- gross deposits
        deposits, basis = None, "unknown"
        if covered:
            if (len(secs) == 1 and coverage == "complete" and secs[0]["printed_credits"] is not None
                    and secs[0]["period_start"] >= ms - ONE and secs[0]["period_end"] <= me + ONE):
                deposits, basis = float(secs[0]["printed_credits"]), "printed total"
            elif all(s["complete"] for s in secs):
                deposits = sum(t["amount"] for d in covered for t in chosen[d]["txs"]
                               if t["date"] == d and t["amount"] > 0)
                basis = "sum of credit transactions"
        # ---- negative end-of-day calendar days
        unknown_days = [d for d in covered if chosen[d]["eod"].get(d) is None]
        neg_known = sum(1 for d in covered if (chosen[d]["eod"].get(d) is not None and chosen[d]["eod"][d] < -0.004))
        in_period = None if (unknown_days or not covered) else neg_known     # count within the days actually supplied
        negative_days = in_period if coverage == "complete" else None          # a full-month figure needs the full month

        months.append({
            "ym": ym, "month": f"{ym[0]}-{ym[1]:02d}", "label": month_label_long(ym),
            "role": "optional" if ym == window["optional"] else "required",
            "coverage": coverage,
            "covered_ranges": [(a.isoformat(), b.isoformat()) for a, b in _runs(covered)],
            "gaps": [(a, b) for a, b in gaps],
            "tolerated_boundary_days": sorted(d.isoformat() for d in tolerated if ms <= d <= me),
            "balance_carried_days": carried,
            "missing_days": sum((b - a).days + 1 for a, b in gaps),
            "deposits": None if deposits is None else round(deposits, 2),
            "deposits_basis": basis,
            "negative_days": negative_days,
            "negative_days_seen": neg_known,
            "negative_days_in_covered_period": in_period,
            "unknown_balance_days": len(unknown_days),
            "unreconciled": any(s["reconciled"] is False for s in secs),
            "incomplete_reading": any(not s["complete"] for s in secs),
            "sources": [{"file": s["filename"], "pages": s["pages"],
                         "period_start": s["period_start"].isoformat(), "period_end": s["period_end"].isoformat(),
                         "complete": s["complete"]} for s in secs],
        })

    req = [m for m in months if m["role"] == "required"]
    acct["months"] = months
    acct["score"] = (
        acct["match"]["matched"],
        sum(1 for m in req if m["coverage"] == "complete"),
        sum(1 for d in daterange(window["start"], window["end"]) if d in chosen),
        sum(m["deposits"] or 0 for m in months),
    )
    acct["in_window"] = any(m["coverage"] != "missing" for m in months)
    return acct
