"""Turn the verified ledger into one outcome, exact corrections, and the applicant message.

Outcomes
  qualifies          coverage, ownership and both financial minimums are verified
  financial_dnq      verified averages fail a minimum (the failed one is named)
  needs_documents    exact missing months / date ranges / wrong-account / unreadable files
  needs_review       held for a person in the review portal: a technical failure, figures that could not be
                     verified, or a complete, passing pack whose account name does not clearly match.
                     Never reported to the applicant as a decline or a document gap.
"""
from __future__ import annotations

from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from .ledger import analyze_account
from .ownership import owner_lines
from .window import month_label, month_label_long


def _money(x) -> str:
    if x is None:
        return "unknown"
    return f"${Decimal(str(round(x, 6))).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP):,.2f}"


def _join(items: list[str]) -> str:
    items = [i for i in items if i]
    if len(items) <= 1:
        return "".join(items)
    return ", ".join(items[:-1]) + " and " + items[-1]


def _range_phrase(a: date, b: date) -> str:
    if a == b:
        return f"{a:%B} {a.day}"
    if a.month == b.month:
        return f"{a:%B} {a.day}–{b.day}"
    return f"{a:%B} {a.day}–{b:%B} {b.day}"


def missing_printed_pages(extraction: dict) -> list[dict]:
    """Spot a statement uploaded without all its pages, from printed 'Page X of Y' numbering.

    Deliberately conservative, because a false "pages are missing" sends the merchant on a pointless errand:
    - pages that print a bare number (no total) or no number at all stay in the current statement;
    - a statement is complete if it physically has at least as many pages as its printed total;
    - unnumbered pages (boilerplate, check images) can stand in for any missing number.
    """
    groups, cur = [], None
    for p in sorted(extraction.get("pages") or [], key=lambda p: p.get("page", 0)):
        n, t = p.get("printed_page_number"), p.get("printed_page_total")
        n = n if isinstance(n, int) and n > 0 else None
        t = t if isinstance(t, int) and t > 0 else None
        restart = cur is None or (n is not None and cur["last"] is not None and n <= cur["last"]) \
            or (t is not None and cur["total"] is not None and t != cur["total"])
        if restart:
            cur = {"total": None, "seen": set(), "file_pages": [], "last": None, "blank": 0}
            groups.append(cur)
        cur["total"] = cur["total"] or t
        cur["file_pages"].append(p.get("page"))
        if n is None:
            cur["blank"] += 1
        else:
            cur["seen"].add(n)
            cur["last"] = n
    out = []
    for g in groups:
        if not g["total"] or len(g["file_pages"]) >= g["total"]:
            continue
        missing = sorted(set(range(1, g["total"] + 1)) - g["seen"])
        if len(missing) > g["blank"]:
            out.append({"missing": missing, "total": g["total"], "file_pages": [x for x in g["file_pages"] if x is not None]})
    return out


def _page_list(nums: list[int]) -> str:
    runs, out = [], []
    for n in nums:
        if runs and n == runs[-1][1] + 1:
            runs[-1][1] = n
        else:
            runs.append([n, n])
    for a, b in runs:
        out.append(str(a) if a == b else f"{a}–{b}")
    return ("page " if len(nums) == 1 else "pages ") + ", ".join(out)


def _statement_name(src: dict) -> str:
    a, b = date.fromisoformat(src["period_start"]), date.fromisoformat(src["period_end"])
    return f"{_range_phrase(a, b)} statement"


IN_PROGRESS = ("Thanks — we received your bank statements and our review is still in progress. "
               "No action is needed from you right now.")


def _unclear(acct: dict, cfg) -> bool:
    """Owner neither clearly matches nor is clearly a different entity."""
    m = acct["match"]
    return (not m["matched"]) and m["reader"] != "no" and (m["reader"] == "unclear" or m["score"] >= 78)


def _best(file_infos, accounts, window, application, cfg, force=None) -> dict:
    return _decide(file_infos, accounts, window, application, cfg, force=force)


def decide(file_infos: list[dict], accounts: list[dict], window: dict, application: dict, cfg) -> dict:
    r = _best(file_infos, accounts, window, application, cfg)
    cand = r.pop("_candidate", None)
    if cand is None:
        return r
    # Complete pack, name unclear: only worth a person's time if it would otherwise qualify.
    r2 = _best(file_infos, accounts, window, application, cfg, force=cand)
    r2.pop("_candidate", None)
    if r2["outcome"] != "qualifies":
        return r
    business = application.get("business_name") or "the business"
    who = _join(owner_lines(cand["holder_names"])[:2]) or "the printed owner"
    r2.update(
        outcome="needs_review", deliver_full_pack=False, applicant_message=IN_PROGRESS,
        reason=(f"The statements are complete and meet both minimums, but the account owner ({who}) does not clearly "
                f"match {business}. A person needs to confirm it is the same business."),
    )
    r2["review"] = {"held": True, "kind": "ownership", "reason": r2["reason"]}
    r2["account"]["selected"] = False
    r2["report_markdown"] = render_report(r2, business)
    return r2


def _decide(file_infos: list[dict], accounts: list[dict], window: dict, application: dict, cfg, force=None) -> dict:
    gaps_tolerated: list[str] = []
    gap_requests: list[str] = []
    notes: list[str] = []
    required: list[str] = []      # phrases that follow "Please upload ..."
    extra_sentences: list[str] = []
    optional: list[str] = []
    technical: list[str] = []
    business = application.get("business_name") or "your business"

    unread = [f for f in file_infos if f["status"] in ("password", "unreadable")]
    images = [f for f in file_infos if f["status"] in ("image", "unsupported")]
    for f in file_infos:
        if f["status"] == "reader_error":
            technical.append(f"{f['filename']}: {f.get('error', 'reader error')}")
    if images:
        notes.append(f"{len(images)} non-PDF file(s) were not used: " + ", ".join(f["filename"] for f in images))
    if unread:
        notes.append(f"{len(unread)} file(s) could not be opened and were not used: " + ", ".join(f["filename"] for f in unread))

    for a in accounts:
        analyze_account(a, window)
    in_window = [a for a in accounts if a["in_window"]]
    confirm_names = getattr(cfg, "name_mismatch_policy", "accept") == "confirm"
    if force is not None and force in in_window:
        matched = [force]                              # an explicit choice (judgement, or the review path) is the only candidate
    else:
        matched = [a for a in in_window if a["match"]["matched"] and not (confirm_names and a["match"].get("inexact"))]
    use_primary = getattr(cfg, "account_selection", "primary") == "primary"

    def rank(a):
        # Complete required months first: never ask for statements on a "primary" account when another
        # account of the business already has everything. The primary label breaks ties (Spartan).
        return (a["score"][0], a["score"][1], bool(a.get("primary")) and use_primary) + tuple(a["score"][2:])

    selected = max(matched, key=rank) if matched else None
    shown = selected or (max(in_window, key=rank) if in_window else None)
    if selected is not None and len(matched) > 1:
        more_complete = any(a["score"][1] < selected["score"][1] for a in matched if a is not selected)
        why = ("it is the account with the most required months supplied" if more_complete
               else "the bank labels it as the primary account" if (use_primary and selected.get("primary"))
               else "it has the most complete coverage, then the highest deposits")
        notes.append(f"{len(matched)} accounts belong to the business; the account ending {selected['last4'] or '????'} "
                     f"was reviewed because {why}. Others ending: "
                     + ", ".join(a["last4"] or "????" for a in matched if a is not selected) + ".")
    for a in accounts:
        notes.extend(a.get("notes", []))
    if selected is not None and selected["match"].get("inexact"):
        notes.append(f"Name check: the application says \"{business}\" and the bank prints "
                     f"\"{(owner_lines(selected['holder_names']) or ['?'])[0]}\" ({selected['match']['score']}/100). Treated as the same business.")

    req_labels = [month_label(ym) for ym in window["required"]]
    outcome, reason, failed = None, "", []
    averages = None

    def file_fix_sentences():
        s = []
        for f in unread:
            if f["status"] == "password":
                s.append(f"Please re-upload {f['filename']} without password protection.")
            else:
                s.append(f"{f['filename']} could not be opened — please download it from your bank again and re-upload it.")
        if images and cfg.require_pdf:
            s.append("Photos and screenshots can't be accepted — please send the PDF statements downloaded from your online banking.")
        return s

    if technical:
        outcome = "needs_review"
        reason = "A technical problem prevented a complete read of the files. This is not a finding about the applicant."
    elif selected is None:
        outcome = "needs_documents"
        if in_window:
            other = shown
            who = _join(owner_lines(other["holder_names"])[:2]) or "a different account holder"
            tail = f" (account ending {other['last4']})" if other["last4"] else ""
            if other["match"].get("inexact"):
                extra_sentences.append(
                    f"Your application says {business}, but the bank statements are in the name {who}{tail}. "
                    f"Please confirm the correct business name so we can finish your review.")
                reason = (f"The bank prints {who}; the application says {business}. Close but not identical "
                          f"({other['match']['score']}/100), and the policy is to confirm before qualifying.")
            else:
                extra_sentences.append(
                    f"The statements we received are for {who}{tail}, but your application is for {business}. "
                    f"Please upload the bank statements for {business}'s business account for {_join(req_labels)}, "
                    f"or let us know if the business name on your application needs to be corrected.")
                reason = f"Wrong-account documents: the statements belong to {who}, which is not supported as {business}."
        else:
            required.extend(req_labels)
            reason = "No bank statement covering the review window could be read from the uploaded files."
        extra_sentences.extend(file_fix_sentences())
    else:
        months = selected["months"]
        req = [m for m in months if m["role"] == "required"]
        opt = next(m for m in months if m["role"] == "optional")

        # ---- coverage
        limit = getattr(cfg, "max_missing_days", 0)
        for m in req:
            name = month_label(m["ym"])
            if m["coverage"] == "missing":
                required.append(name)
            elif m["coverage"] == "partial":
                ask = f"the {name} statement covering " + _join([_range_phrase(a, b) for a, b in m["gaps"]])
                if limit > 0 and m["missing_days"] <= limit:
                    # Short gap: take the month as supplied and do not send the merchant back for it.
                    gaps_tolerated.append(_join([_range_phrase(a, b) for a, b in m["gaps"]]))
                    gap_requests.append(ask)
                else:
                    required.append(ask)
        if opt["coverage"] == "partial":
            optional.append(f"the full {month_label(opt['ym'])} statement (still missing "
                            + _join([_range_phrase(a, b) for a, b in opt["gaps"]]) + ")")

        if required:
            outcome = "needs_documents"
            reason = "Required coverage is not complete for the selected account."
            extra_sentences.extend(file_fix_sentences())
        else:
            used = req + ([opt] if opt["coverage"] == "complete" else [])
            used.sort(key=lambda m: m["ym"])
            for m in months:
                m["in_average"] = m in used

            # ---- data that could not be verified
            miss_by_file = {f["filename"]: missing_printed_pages(f.get("extraction") or {}) for f in file_infos}
            unreadable_by_file = {
                f["filename"]: [p.get("page") for p in (f.get("extraction") or {}).get("pages") or []
                                if p.get("content_type") == "unreadable"
                                or (p.get("fully_readable") is False and p.get("content_type") in ("bank_statement", "transaction_history"))]
                for f in file_infos}
            dep_unknown = [m for m in used if m["deposits"] is None]
            n = len(used)
            neg_min = sum(m["negative_days_seen"] for m in used) / n
            neg_max = sum(m["negative_days_seen"] + m["unknown_balance_days"] for m in used) / n
            # For the record: what the average would be if every day of an accepted gap had been negative.
            neg_worst = sum(m["negative_days_seen"] + m["unknown_balance_days"] + m.get("missing_days", 0) for m in used) / n
            neg_pass = neg_max <= cfg.max_avg_negative_days
            neg_fail = neg_min > cfg.max_avg_negative_days
            neg_unknown = [m for m in used if m["negative_days"] is None] if not (neg_pass or neg_fail) else []

            dep_total = None if dep_unknown else sum(m["deposits"] for m in used)
            dep_avg = None if dep_total is None else dep_total / n
            dep_fail = dep_avg is not None and dep_avg < cfg.min_avg_deposits

            averages = {
                "months_used": [m["label"] for m in used],
                "total_deposits": None if dep_total is None else round(dep_total, 2),
                "avg_monthly_deposits": dep_avg,
                "min_avg_monthly_deposits": cfg.min_avg_deposits,
                "avg_negative_days_min": neg_min,
                "avg_negative_days_max": neg_max,
                "max_avg_negative_days": cfg.max_avg_negative_days,
                "avg_negative_days_if_gap_days_negative": neg_worst,
            }

            if dep_fail or (neg_fail and not dep_unknown):
                outcome = "financial_dnq"
                if dep_fail:
                    failed.append(f"Average monthly gross deposits {_money(dep_avg)} is below the {_money(cfg.min_avg_deposits)} minimum.")
                if neg_fail:
                    failed.append(f"Average negative end-of-day days {neg_min:.2f} per month exceeds the maximum of {cfg.max_avg_negative_days:g}.")
                reason = " ".join(failed)
            elif not dep_unknown and neg_pass:
                outcome = "qualifies"
                reason = (f"Coverage, ownership and both minimums are verified: average deposits {_money(dep_avg)} "
                          f"(minimum {_money(cfg.min_avg_deposits)}), average negative days "
                          f"{neg_max:.2f} (maximum {cfg.max_avg_negative_days:g}).")
                if gaps_tolerated:
                    reason += (f" {_join(gaps_tolerated)} {'is' if len(gaps_tolerated) == 1 else 'are'} not on any statement; "
                               f"the month{'s were' if len(gaps_tolerated) > 1 else ' was'} taken as supplied (short gaps are accepted). "
                               f"If every one of those days had been negative the average would be {neg_worst:.2f}.")
                    notes.append("Short gap accepted without asking the merchant: " + _join(gaps_tolerated) + ".")
            else:
                # Work out, month by month, whether the applicant can fix it or it is our problem.
                for m in {id(x): x for x in dep_unknown + neg_unknown}.values():
                    name = month_label(m["ym"])
                    files = [s["file"] for s in m["sources"]]
                    # A missing-page finding belongs to the statement whose pages it sits in, not to every month that file touches.
                    missing = [(src, g) for src in m["sources"] if not src["complete"] for g in miss_by_file.get(src["file"], [])
                               if not src["pages"] or set(src["pages"]) & set(g["file_pages"])]
                    if missing:
                        src, g = missing[0]
                        ask = (f"the complete {_statement_name(src)} ({_page_list(g['missing'])} of {g['total']} "
                               f"{'is' if len(g['missing']) == 1 else 'are'} missing from {src['file']})")
                        if ask not in required:
                            required.append(ask)
                    elif m["incomplete_reading"] and any(unreadable_by_file.get(fn) for fn in files):
                        # Only ask the merchant for a clearer copy when a page really could not be read.
                        bad = [fn for fn in files if unreadable_by_file.get(fn)]
                        required.append(f"a clearer copy of the {name} statement ({_join(bad)} has pages that can't be read)")
                    elif m["incomplete_reading"]:
                        technical.append(f"{name}: every page was read, but the figures could not be verified")
                    elif m["unreconciled"]:
                        technical.append(f"{name}: recorded transactions do not reconcile to the printed balances")
                    elif m["negative_days"] is None and m["deposits"] is not None:
                        required.append(f"the official {name} bank statement showing daily or ending balances "
                                        f"({_join(files)} doesn't show account balances)")
                    else:
                        technical.append(f"{name}: figures could not be verified")
                if technical:
                    required.clear()
                    outcome = "needs_review"
                    reason = "The review could not be completed: " + "; ".join(technical) + ". This is not a finding about the applicant."
                else:
                    outcome = "needs_documents"
                    reason = "Some supplied statements cannot be verified as uploaded."
                    extra_sentences.extend(file_fix_sentences())

            if gaps_tolerated and outcome == "financial_dnq" and dep_fail and not neg_fail:
                # Deposits on the supplied days fall short, and the missing days could hold the difference:
                # asking is better than declining a merchant who might qualify.
                outcome = "needs_documents"
                reason = (f"Deposits on the supplied days average {_money(dep_avg)}, under the {_money(cfg.min_avg_deposits)} minimum, "
                          f"but {_join(gaps_tolerated)} {'is' if len(gaps_tolerated) == 1 else 'are'} missing and could change that.")
                required.extend(gap_requests)
                failed = []
                gaps_tolerated = []

            # A decline never stands while a supplied file is still unopened.
            if outcome == "financial_dnq" and (unread or (images and cfg.require_pdf)):
                outcome = "needs_documents"
                reason = ("The readable statements fall short (" + " ".join(failed) + ") but some uploaded files "
                          "could not be used, so the pack is not final.")
                failed = []
                extra_sentences.extend(file_fix_sentences())

    for a in accounts:
        for m in a.get("months", []):
            m.setdefault("in_average", False)

    # ---------------------------------------------------------------- applicant message
    if outcome == "qualifies":
        msg = ("Thanks! Your bank statements are complete and we have everything we need for review. "
               "A funding specialist will be in touch with next steps.")
    elif outcome == "financial_dnq":
        why = []
        if any("deposits" in f for f in failed):
            why.append(f"average monthly deposits of at least {_money(cfg.min_avg_deposits).replace('.00', '')}")
        if any("negative" in f for f in failed):
            why.append(f"no more than {cfg.max_avg_negative_days:g} negative-balance days per month on average")
        msg = ("Thanks for sending your bank statements. We reviewed them and they don't meet our current requirement of "
               + _join(why) + ", so we're not able to move forward right now.")
    elif outcome == "needs_documents":
        parts = []
        if required:
            bare = all(r in req_labels for r in required)
            if bare:
                parts.append(f"Please upload your {_join(required)} bank statement{'s' if len(required) > 1 else ''}.")
            else:
                parts.append(f"Please upload {_join(required)}.")
        parts.extend(extra_sentences)
        if optional:
            parts.append("Optional: " + _join(optional) + ".")
        msg = " ".join(parts)
    else:
        msg = "Thanks — we received your bank statements and our review is still in progress. No action is needed from you right now."
    upload_url = application.get("upload_url") or cfg.upload_url
    if outcome == "needs_documents" and upload_url:
        msg += f" Upload here: {upload_url}"

    result = {
        "outcome": outcome,
        "reason": reason,
        "applicant_message": msg,
        "deliver_full_pack": outcome == "qualifies",
        "required_corrections": required + extra_sentences,
        "optional_corrections": optional,
        "failed_requirements": failed,
        "technical_problems": technical,
        "qualified_with_gaps": gaps_tolerated if outcome == "qualifies" else [],
        "window": {
            "original_submission_date": window["submitted"].isoformat(),
            "months": [month_label_long(ym) for ym in window["months"]],
            "required": [month_label_long(ym) for ym in window["required"]],
            "optional": month_label_long(window["optional"]),
        },
        "account": None if shown is None else {
            "selected": selected is not None,
            "bank": shown["bank_name"], "holder_names": shown["holder_names"], "last4": shown["last4"],
            "ownership": shown["match"],
            "product": shown.get("product_label"),
            "labelled_primary": bool(shown.get("primary")),
        },
        "months": [] if shown is None else [_month_out(m) for m in shown["months"]],
        "averages": averages,
        "other_accounts": [
            {"bank": a["bank_name"], "holder_names": a["holder_names"], "last4": a["last4"],
             "ownership_matched": a["match"]["matched"], "in_window": a["in_window"],
             "labelled_primary": bool(a.get("primary")),
             "months": [_month_out(m) for m in a.get("months", [])]}
            for a in accounts if a is not shown
        ],
        "files": [{"filename": f["filename"], "status": f["status"], "pages": f.get("pages")} for f in file_infos],
        "internal_notes": notes + [f"duplicate copy ignored: {d}" for a in accounts for d in a.get("duplicates", [])],
    }
    held = outcome == "needs_review"
    result["review"] = {
        "held": held,
        "kind": ("technical" if any(f["status"] == "reader_error" for f in file_infos) else "unverified") if held else None,
        "reason": reason if held else "",
    }
    clean = not technical and not unread and not (images and cfg.require_pdf)
    hold = getattr(cfg, "hold_unclear_names", False)
    result["_candidate"] = shown if (hold and selected is None and shown is not None and clean and _unclear(shown, cfg)) else None
    result["report_markdown"] = render_report(result, business)
    return result


def _month_out(m: dict) -> dict:
    return {
        "month": m["month"], "label": m["label"], "role": m["role"], "coverage": m["coverage"],
        "covered_ranges": m["covered_ranges"],
        "gaps": [(a.isoformat(), b.isoformat()) for a, b in m["gaps"]],
        "tolerated_boundary_days": m["tolerated_boundary_days"],
        "balance_carried_days": m.get("balance_carried_days", []),
        "gross_deposits": m["deposits"], "deposits_basis": m["deposits_basis"],
        "negative_days": m["negative_days"], "negative_days_seen": m["negative_days_seen"],
        "negative_days_in_covered_period": m.get("negative_days_in_covered_period"),
        "unknown_balance_days": m["unknown_balance_days"],
        "in_average": m.get("in_average", False),
        "sources": m["sources"],
    }


_TITLES = {
    "qualifies": "QUALIFIES",
    "financial_dnq": "FINANCIAL DNQ",
    "needs_documents": "NEEDS DOCUMENTS / CORRECTIONS",
    "needs_review": "HELD FOR REVIEW",
}


def render_report(r: dict, business: str) -> str:
    L = [f"## {_TITLES[r['outcome']]} — {business}", "", r["reason"], ""]
    w = r["window"]
    L.append(f"**Window** (submitted {w['original_submission_date']} ET): required {_join(w['required'])}; optional {w['optional']}.")
    a = r["account"]
    if a:
        tag = "" if a["selected"] else (" (needs confirmation)" if r["outcome"] == "needs_review" else " (not accepted)")
        L.append(f"**Account{tag}:** {a['bank'] or 'bank not printed'}, "
                 f"{_join(a['holder_names']) or 'owner not printed'}, ending {a['last4'] or '????'} — "
                 f"ownership {'supported' if a['ownership']['matched'] else 'NOT supported'}: {a['ownership']['how']}")
    if r["months"]:
        L += ["", "| Month | Role | Coverage | Gross deposits | Negative days | In average | Source |", "|---|---|---|---|---|---|---|"]
        for m in r["months"]:
            cov = m["coverage"]
            if cov == "partial":
                cov = "PARTIAL — missing " + ", ".join(f"{a}→{b}" for a, b in m["gaps"])
            dep = "—" if m["coverage"] == "missing" else (
                "UNKNOWN" if m["gross_deposits"] is None else f"{_money(m['gross_deposits'])} ({m['deposits_basis']})")
            if m["coverage"] == "partial" and m["gross_deposits"] is not None:
                dep += " PARTIAL"
            if m["coverage"] == "missing":
                neg = "—"
            elif m["coverage"] == "partial" and m.get("negative_days_in_covered_period") is not None:
                neg = f"{m['negative_days_in_covered_period']} in the covered days (full month unknown)"
            elif m["negative_days"] is None:
                neg = f"UNKNOWN (≥{m['negative_days_seen']}, {m['unknown_balance_days']} days without a supported balance)"
            else:
                neg = str(m["negative_days"])
            src = "; ".join(f"{s['file']} p.{_pages(s['pages'])}" for s in m["sources"]) or "—"
            L.append(f"| {m['label']} | {m['role']} | {cov} | {dep} | {neg} | {'yes' if m['in_average'] else 'no'} | {src} |")
    av = r["averages"]
    if av:
        L += ["", f"**Months used:** {_join(av['months_used'])}"]
        if av["avg_monthly_deposits"] is not None:
            L.append(f"**Average monthly gross deposits:** {_money(av['total_deposits'])} ÷ {len(av['months_used'])} = "
                     f"{_money(av['avg_monthly_deposits'])} (minimum {_money(av['min_avg_monthly_deposits'])})")
        else:
            L.append("**Average monthly gross deposits:** UNKNOWN")
        if av["avg_negative_days_min"] == av["avg_negative_days_max"]:
            L.append(f"**Average negative days:** {av['avg_negative_days_max']:.2f} (maximum {av['max_avg_negative_days']:g}; exactly the maximum passes)")
        else:
            L.append(f"**Average negative days:** between {av['avg_negative_days_min']:.2f} and {av['avg_negative_days_max']:.2f} "
                     f"(maximum {av['max_avg_negative_days']:g})")
    if r["required_corrections"]:
        L += ["", "**Required corrections**"] + [f"- {c}" for c in r["required_corrections"]]
    if r["optional_corrections"]:
        L += ["", "**Optional**"] + [f"- {c}" for c in r["optional_corrections"]]
    if r["technical_problems"]:
        L += ["", "**Technical problems**"] + [f"- {c}" for c in r["technical_problems"]]
    if r["internal_notes"]:
        L += ["", "**Notes**"] + [f"- {c}" for c in r["internal_notes"]]
    L += ["", "**Applicant message**", "", f"> {r['applicant_message']}", "",
          f"Full pack may be delivered: **{'yes' if r['deliver_full_pack'] else 'no'}**"]
    return "\n".join(L)


def _pages(p: list[int]) -> str:
    if not p:
        return "?"
    return f"{p[0]}" if len(p) == 1 else f"{p[0]}–{p[-1]}"
