"""Fail-closed reader for a cover / disclosures / counted Account Summary layout.

Call read_cover_summary_file with ALL physical PageText pages from ONE file. None
means unrelated; any list (including an unreadable review sentinel) is terminal
native evidence and MUST NOT fall through to generic, OCR or provider readers.
This module performs no I/O and uses no applicant, account or month allowlists.

The bank is the explicit institution website domain, never the account product.
Money and proofs use integer cents. Service charges must be explicitly posted;
cent/count proofs determine whether they are already included in printed debits.
Printed-cycle activity and target-calendar diagnostics are separate facts.
Negative-day coverage uses the exact printed cycle; no inter-file/account bridge
or extension of the printed boundaries is attempted.
"""
from __future__ import annotations

import calendar
import datetime as dt
import re
from collections import Counter, defaultdict
from decimal import Decimal

from .rules import MonthResult, name_match

DATE = r"\d{2}/\d{2}/\d{4}"
NUMBER = r"(?:\d{1,3}(?:,\d{3})*|\d+)\.\d{2}"
MONEY = rf"(?:-?\${NUMBER}|\(\${NUMBER}\)|\${NUMBER}-)"
ACCOUNT = r"[Xx*\d]+"
HEADER = re.compile(rf"Statement\s+Ending\s+({DATE})", re.I)
PAGE = re.compile(r"\bPage\s+(\d+)\s+of\s+(\d+)\b", re.I)
FOOTER = re.compile(r"^\s*([a-f0-9]{16,64})\s+(\d{8})\s+Checking\s+Account\s+Statements\s*$", re.I)
WEBSITE = re.compile(r"Visit\s+Our\s+Website\s+((?:https?://)?(?:www\.)?[a-z0-9.-]+/?)(?=\s|$)", re.I)
PRODUCT = re.compile(rf"^\s*(.+?)\s+-\s+({ACCOUNT})(?:\s+\(continued\))?\s*$", re.I)
SECTIONS = ("Deposits", "Electronic Credits", "Other Credits", "Electronic Debits",
            "Other Debits", "Checks Cleared", "Daily Balances", "Service Charge Summary")
CREDITS = set(SECTIONS[:3])
DEBITS = set(SECTIONS[3:6])
PAIR = re.compile(rf"({DATE})\s+({MONEY})(?=\s|$)")
CHECK = re.compile(rf"(\d+)(\*)?\s+({DATE})\s+({MONEY})(?=\s|$)")
CAPTION = re.compile(rf"#(\d+)\s+({MONEY})(?=\s|$)")


def _flat(text):
    return " ".join(text.split())


def _date(text):
    return dt.datetime.strptime(text, "%m/%d/%Y").date()


def _cents(text):
    if not re.fullmatch(MONEY, text):
        raise ValueError("malformed signed money")
    sign = -1 if text.startswith(("-", "(")) or text.endswith("-") else 1
    return sign * int(Decimal(re.sub(r"[^\d.]", "", text)) * 100)


def _section(line):
    title = re.sub(r" \(continued\)$", "", _flat(line), flags=re.I)
    return next((s for s in SECTIONS if s.casefold() == title.casefold()), None)


def _recognized(texts):
    # A damaged/missing cover must not turn supplied native evidence into an
    # absent-month waiver. The counted summary plus product/account is also a
    # structural signature, including when its first date/header is damaged.
    return any((re.search(r"Summary\s+of\s+Accounts", t, re.I)
                and re.search(r"Visit\s+Our\s+Website", t, re.I))
               or (re.search(r"^\s*Account\s+Summary\s*$", t, re.M | re.I)
                   and re.search(r"Credit\(s\)\s+This\s+Period|Debit\(s\)\s+This\s+Period", t, re.I)
                   and not re.search(r"Summary\s+of\s+Accounts", t, re.I)
                   and any(FOOTER.fullmatch(line) for line in t.splitlines())
                   and any(PRODUCT.fullmatch(line) for line in t.splitlines()))
               for t in texts)


def _cover(text, data):
    sites = list(WEBSITE.finditer(text))
    if len(sites) != 1:
        raise ValueError("missing/duplicate institution website")
    domain = re.sub(r"^https?://", "", sites[0][1], flags=re.I).rstrip("/").casefold()
    domain = re.sub(r"^www\.", "", domain)
    if not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)+", domain):
        raise ValueError("invalid institution website domain")
    data["bank"] = domain
    lines = text.splitlines()
    site_lines = [(i, WEBSITE.search(line)) for i, line in enumerate(lines) if WEBSITE.search(line)]
    i, site = site_lines[0]
    # In this cover format the left mailing title shares the website row. The
    # independent right-hand customer heading and all continuation titles bind
    # it; transaction counterparties and promotional text never enter the title.
    holder = _flat(lines[i][:site.start()])
    heads = [_flat(line[:PAGE.search(line).start()]) for line in lines if PAGE.search(line)]
    if not holder or heads != [holder]:
        raise ValueError("cover mailing title/customer heading mismatch")
    data["holder"] = holder
    markers = list(re.finditer(r"^\s*Summary\s+of\s+Accounts\s*$", text, re.M | re.I))
    if len(markers) != 1:
        raise ValueError("missing/duplicate cover account overview")
    table = [line for line in text[markers[0].end():].splitlines() if line.strip() and not FOOTER.fullmatch(line)]
    if len(table) != 2 or _flat(table[0]).casefold() != "account type account number ending balance":
        raise ValueError("unknown/additional/multiple account overview rows")
    overview = re.fullmatch(rf"\s*(.+?)\s{{2,}}({ACCOUNT})\s+({MONEY})\s*", table[1])
    if not overview:
        raise ValueError("malformed actual account overview")
    data.update(product=_flat(overview[1]), account=overview[2], overview_closing=_cents(overview[3]))
    if len(re.sub(r"\D", "", data["account"])) < 4:
        raise ValueError("insufficient account identity")
    accounts = re.findall(rf"Account\s+Number:\s*({ACCOUNT})(?=\s|$)", text, re.I)
    if accounts != [data["account"]]:
        raise ValueError("cover account/header mismatch")


def _pages(pages, texts, data):
    issues = data["issues"]
    if [p.page for p in pages] != list(range(1, len(pages) + 1)):
        issues.append("incomplete/duplicate/out-of-order physical pages")
    if len({p.file for p in pages}) != 1:
        issues.append("multiple physical source files")
    signature = None
    for index, (page, text) in enumerate(zip(pages, texts), 1):
        if page.ocr or not page.layout:
            issues.append("native positioned page unavailable/OCR")
        if PAGE.findall(text) != [(str(index), str(len(pages)))]:
            issues.append("printed/physical page sequence or count mismatch")
        if HEADER.findall(text) != [data["end"].strftime("%m/%d/%Y")]:
            issues.append("missing/duplicate/conflicting page ending date")
        footers = [FOOTER.fullmatch(line) for line in text.splitlines() if FOOTER.fullmatch(line)]
        if len(footers) != 1:
            issues.append("missing/duplicate native statement footer")
        else:
            stamp = (footers[0][1].casefold(), footers[0][2])
            if signature is None:
                signature = stamp
            if stamp != signature or stamp[1] != data["end"].strftime("%Y%m%d"):
                issues.append("statement footer identity/date mismatch")
            nonempty = [line for line in text.splitlines() if line.strip()]
            if not FOOTER.fullmatch(nonempty[-1]):
                issues.append("unexpected content after statement footer")
        if index > 1:
            heads = [line for line in text.splitlines() if HEADER.search(line)]
            expected = rf"\s*{re.escape(data['holder'])}\s+{re.escape(data['account'])}\s+Statement\s+Ending\s+{DATE}\s+Page\s+\d+\s+of\s+\d+\s*"
            if len(heads) != 1 or not re.fullmatch(expected, _flat(heads[0]), re.I):
                issues.append("continuation page holder/account/header mismatch")


def _body(text):
    return [line for line in text.splitlines() if line.strip()
            and not HEADER.search(line) and not FOOTER.fullmatch(line)]


def _summary(lines, data):
    if not lines or _flat(lines[0]).casefold() != "account summary":
        raise ValueError("first financial page missing Account Summary")
    stop = next((i for i, line in enumerate(lines[1:], 1) if _section(line)), len(lines))
    table = [_flat(line) for line in lines[1:stop]]
    patterns = [
        ("begin", rf"({DATE}) Beginning Balance ({MONEY})"),
        ("credits", rf"(\d+) Credit\(s\) This Period ({MONEY})"),
        ("debits", rf"(\d+) Debit\(s\) This Period ({MONEY})"),
        ("close", rf"({DATE}) Ending Balance ({MONEY})"),
    ]
    if len(table) not in (5, 6) or table[0].casefold() != "date description amount":
        raise ValueError("unknown/missing/duplicate account summary rows")
    hits = {}
    for (key, pattern), line in zip(patterns, table[1:5]):
        hit = re.fullmatch(pattern, line, re.I)
        if not hit:
            raise ValueError("malformed/reordered account summary " + key)
        hits[key] = hit
    data.update(start=_date(hits["begin"][1]), opening=_cents(hits["begin"][2]),
                closing=_cents(hits["close"][2]), credits=_cents(hits["credits"][2]),
                debits=_cents(hits["debits"][2]), credit_count=int(hits["credits"][1]),
                debit_count=int(hits["debits"][1]), service_charges=0)
    if len(table) == 6:
        fee = re.fullmatch(rf"Service Charges ({MONEY})", table[5], re.I)
        if not fee:
            raise ValueError("unsupported additional summary row")
        data["service_charges"] = _cents(fee[1])
    if _date(hits["close"][1]) != data["end"] or not 20 <= (data["end"] - data["start"]).days + 1 <= 35:
        raise ValueError("summary dates differ from printed ending/valid cycle")
    if data["overview_closing"] != data["closing"]:
        raise ValueError("cover and exact account summary closing cents differ")
    if min(data["credits"], data["debits"], data["service_charges"]) < 0:
        raise ValueError("unsupported negative gross flow/service charge")
    for kind in ("credit", "debit"):
        if not data[kind + "_count"] and data[kind + "s"]:
            raise ValueError("zero summary count with nonzero flow")
    return lines[stop:]


def _ledger(texts, data):
    issues, sections, printed, check_numbers = data["issues"], defaultdict(list), {}, {}
    subtotals, service_details, service_totals, captions = defaultdict(list), [], [], []
    seen, active, rank, header, last_dates = [], None, -1, None, {}
    service_done, financial_started, annex_started = False, False, False
    for index, text in enumerate(texts[1:], 2):
        body = _body(text)
        if index == 2:
            if body:
                issues.append("unexpected native content on disclosure page")
            continue
        headings = [(i, PRODUCT.fullmatch(line)) for i, line in enumerate(body) if PRODUCT.fullmatch(line)]
        if not headings:
            # Only after the complete financial/service pages may native image
            # captions be enclosures. Captions are duplicate evidence, not flow.
            if not service_done:
                issues.append("unclassified native page before ledger/service completion")
                continue
            annex_started = True
            for line in body:
                s = _flat(line)
                hits = list(CAPTION.finditer(line))
                if hits and not CAPTION.sub("", line).strip():
                    captions.extend((hit[1], _cents(hit[2])) for hit in hits)
                elif not (re.fullmatch(r"\d+", s) or s.casefold() == "this page intentionally left blank"):
                    issues.append("unclassified/financial content in image enclosure")
            continue
        if annex_started or len(headings) != 1 or headings[0][0] != 0:
            issues.append("duplicate/misplaced/reordered account product page")
        pos, product = headings[0]
        if _flat(product[1]) != data["product"] or product[2] != data["account"]:
            issues.append("financial page product/account differs from cover")
        body = body[pos + 1:]
        # Positioned native extraction can place this product continuation word
        # on its own line; it is not an orphan section continuation.
        if body and _flat(body[0]).casefold() == "(continued)":
            body = body[1:]
        if not financial_started:
            if index != 3:
                issues.append("financial summary not on first post-disclosure page")
            body = _summary(body, data)
            financial_started = True
        elif any(re.search(r"^\s*Account\s+Summary\s*$", line, re.I) for line in body):
            issues.append("additional/multiple account summary")
        header = None
        active = None  # every continued table must repeat its explicit title
        for line in body:
            s = _flat(line)
            if re.match(r"^(?:Account Summary|Summary of Accounts|Account (?:Number|Type)|Customer Number)\b", s, re.I):
                issues.append("additional/hidden account identity or summary")
                continue
            if s.casefold() == "* indicates skipped check number" and seen and seen[-1] == "Checks Cleared":
                continue
            section = _section(line)
            if section:
                continued = bool(re.search(r"\(continued\)$", s, re.I))
                if continued:
                    if not seen or seen[-1] != section or section not in seen:
                        issues.append("orphan/conflicting section continuation")
                elif section in seen or SECTIONS.index(section) <= rank:
                    issues.append("duplicate/reordered financial section")
                else:
                    seen.append(section)
                    rank = SECTIONS.index(section)
                active, header = section, None
                continue
            if s.casefold() == "overdraft and returned item fees":
                if "Daily Balances" not in seen:
                    issues.append("fee disclosure before daily ledger corroboration")
                active, header = "ancillary", None
                continue
            if active == "ancillary":
                # This area is a disclosure, not another ledger. Still reject
                # hidden dates, account headings, or unclassified money rows.
                if re.search(DATE, s) or re.search(r"Account\s+Summary|Account\s+Number", s, re.I):
                    issues.append("unexpected financial content in fee disclosure")
                if "$" in s and not re.fullmatch(rf"Total (?:Overdraft|Returned Item) Fees {MONEY} {MONEY}", s, re.I):
                    issues.append("unclassified money in fee disclosure")
                continue
            if not active:
                issues.append("unclassified native financial content")
                continue
            if active in (CREDITS | DEBITS) - {"Checks Cleared"}:
                if s.casefold() == "date description amount":
                    if header is not None:
                        issues.append("duplicate positioned transaction header")
                    header = (re.search(r"\bDate\b", line, re.I).end(), re.search(r"\bAmount\b", line, re.I).end())
                    continue
                subtotal = re.fullmatch(rf"(\d+) item\(s\) totaling ({MONEY})", s, re.I)
                if subtotal:
                    subtotals[active].append((int(subtotal[1]), _cents(subtotal[2])))
                    continue
                dated = re.match(rf"^\s*({DATE})\s+", line)
                if dated and header and dated.start(1) <= header[0] + 2:
                    hit = re.fullmatch(rf"\s*({DATE})\s+(.+?)\s+({MONEY})\s*", line)
                    if not hit or abs(len(line.rstrip()) - header[1]) > 3:
                        issues.append("malformed/out-of-column transaction amount")
                        continue
                    date, description, amount = _date(hit[1]), _flat(hit[2]), _cents(hit[3])
                    if amount < 0 or not data["start"] <= date <= data["end"]:
                        issues.append("negative transaction/outside-cycle posting date")
                    if active in last_dates and date < last_dates[active]:
                        issues.append("nonchronological section posting order")
                    last_dates[active] = date
                    if subtotals[active]:
                        issues.append("transaction follows terminal section subtotal")
                    sections[active].append((date, amount, description))
                elif (dated and (not header or dated.start(1) <= header[0] + 2)) or "$" in s:
                    issues.append("missing column header/undated or malformed money row")
                # Nonnumeric wrapped descriptions (including purchase dates
                # inside the description column) do not create extra postings.
                continue
            if active == "Checks Cleared":
                if re.fullmatch(r"(?:Check Nbr Date Amount)(?: Check Nbr Date Amount)*", s, re.I):
                    header = True
                    continue
                if s.casefold() == "* indicates skipped check number":
                    continue
                hits = list(CHECK.finditer(line))
                if not header or not hits or CHECK.sub("", line).strip():
                    issues.append("malformed/partially consumed cleared-check row")
                    continue
                for hit in hits:
                    serial, date, amount = hit[1], _date(hit[3]), _cents(hit[4])
                    if serial in check_numbers:
                        issues.append("duplicate cleared-check number")
                    check_numbers[serial] = amount
                    if amount < 0 or not data["start"] <= date <= data["end"]:
                        issues.append("negative check/outside-cycle check date")
                    sections[active].append((date, amount, serial))
                continue
            if active == "Daily Balances":
                if re.fullmatch(r"(?:Date Amount)(?: Date Amount)*", s, re.I):
                    header = True
                    continue
                hits = list(PAIR.finditer(line))
                if not header or not hits or PAIR.sub("", line).strip():
                    issues.append("malformed/partially consumed daily balance row")
                    continue
                for hit in hits:
                    date, amount = _date(hit[1]), _cents(hit[2])
                    if date in printed:
                        issues.append("duplicate printed daily balance date")
                    printed[date] = amount
                continue
            if active == "Service Charge Summary":
                if s.casefold() == "description amount":
                    if header:
                        issues.append("duplicate service summary column header")
                    header = re.search(r"\bAmount\b", line, re.I).end()
                    continue
                hit = re.fullmatch(rf"(.+?) ({MONEY})", s)
                if not header or not hit or abs(len(line.rstrip()) - header) > 3 or service_done:
                    issues.append("malformed/additional service charge summary row")
                    continue
                amount = _cents(hit[2])
                if hit[1].casefold() == "total service charge":
                    service_totals.append(amount)
                    service_done = True
                else:
                    service_details.append(amount)
    if not financial_started:
        raise ValueError("missing actual financial summary/ledger")
    for section, rows in sections.items():
        if subtotals[section] and subtotals[section] != [(len(rows), sum(t[1] for t in rows))]:
            issues.append("section item count/cent subtotal mismatch: " + section)
    if service_totals != [data["service_charges"]] or sum(service_details) != data["service_charges"]:
        issues.append("service charge details/total/account summary cent mismatch")
    credit_rows = [t for section in CREDITS for t in sections[section]]
    debit_rows = [t for section in DEBITS for t in sections[section]]
    fee_rows = [t for section in DEBITS - {"Checks Cleared"} for t in sections[section]
                if re.fullmatch(r"SERVICE CHARGES?", t[2], re.I)]
    fee = data["service_charges"]
    base = data["opening"] + data["credits"] - data["debits"]
    included = base == data["closing"]
    separate = fee > 0 and base - fee == data["closing"]
    if not included and not separate:
        issues.append("opening + credits - debits - applicable service charges != closing")
    if fee and sum(t[1] for t in fee_rows) != fee:
        issues.append("service charges lack exact explicit dated ledger postings")
    counted_debits = [t for t in debit_rows if t not in fee_rows] if separate else debit_rows
    if (len(credit_rows), sum(t[1] for t in credit_rows)) != (data["credit_count"], data["credits"]):
        issues.append("complete credit transaction count/cents differ from summary")
    if (len(counted_debits), sum(t[1] for t in counted_debits)) != (data["debit_count"], data["debits"]):
        issues.append("complete debit transaction count/cents differ from summary")
    net = defaultdict(int)
    for date, amount, _ in credit_rows:
        net[date] += amount
    for date, amount, _ in debit_rows:
        net[date] -= amount
    run, balances = data["opening"], {}
    for offset in range((data["end"] - data["start"]).days + 1):
        date = data["start"] + dt.timedelta(days=offset)
        run += net.get(date, 0)
        balances[date] = run
    if run != data["closing"]:
        issues.append("complete posting ledger closing differs to the cent")
    if not printed or not set(net).issubset(printed):
        issues.append("posting dates missing printed daily EOD corroboration")
    if any(balances.get(date) != amount for date, amount in printed.items()):
        issues.append("printed daily balance/date differs from complete ledger")
    available_credits = Counter(t[1] for t in credit_rows)
    imaged_checks = set()
    for serial, amount in captions:
        if int(serial) == 0:
            available_credits[amount] -= 1
            if available_credits[amount] < 0:
                issues.append("deposit image caption has no matching credit ledger item")
        elif serial in imaged_checks or check_numbers.get(serial) != amount:
            issues.append("check image caption duplicate/unmatched serial or cents")
        else:
            imaged_checks.add(serial)
    data.update(tx_count=len(credit_rows) + len(debit_rows), printed=printed, balances=balances,
                service_charge_treatment="separate dated postings" if separate else "included in debits" if fee else "zero net charge")


def read_cover_summary_file(pages, names):
    """Return terminal MonthResults for this structure; unrelated files return None.

    Financially corrupt or missing native pages get native_terminal_conflict=True
    even if their month/gross amount is unreadable. Valid 20-to-35-day cycles
    preserve financial_reconciled/activity_verified and calculate negative days
    across the exact actual cycle. native_cover_evidence exposes cent/count and
    target-calendar diagnostics; it is not an approval override.
    """
    if not pages:
        return None
    texts = [p.layout or p.text for p in pages]
    if not _recognized(texts):
        return None
    data = dict(issues=[], bank="", holder="", account="", product="")
    # Recover only a unique observed ending date for the review sentinel. Never
    # synthesize a month from filenames, applicants, a transaction, or today's date.
    ends = set()
    for text in texts:
        for value in HEADER.findall(text):
            try:
                ends.add(_date(value))
            except ValueError:
                data["issues"].append("invalid printed ending date")
    if len(ends) == 1:
        data["end"] = next(iter(ends))
    else:
        data["issues"].append("missing/multiple native statement cycles")
    try:
        _cover(texts[0], data)
        if "end" not in data:
            raise ValueError("no unique printed ending date")
        _pages(pages, texts, data)
        _ledger(texts, data)
    except (ValueError, KeyError, IndexError, ArithmeticError) as exc:
        data["issues"].append(str(exc) or "malformed recognized cover summary")
    issues = list(dict.fromkeys(data["issues"]))
    financial = not issues
    end, start = data.get("end"), data.get("start")
    month = end.strftime("%Y-%m") if end else ""
    calendar_start = end.replace(day=1) if end else None
    calendar_end = end.replace(day=calendar.monthrange(end.year, end.month)[1]) if end else None
    # The exact inclusive printed cycle governs negative-day coverage. Calendar
    # coverage remains diagnostic only; never extrapolate or bridge files.
    complete = bool(financial)
    covered = {date: amount for date, amount in data.get("balances", {}).items()
               if calendar_start and calendar_start <= date <= calendar_end} if financial else {}
    negative = sum(amount < 0 for amount in data.get("balances", {}).values()) if complete else None
    notes = []
    if financial:
        notes = ["native cover-summary all physical/printed pages and exact account identity verified",
                 "complete credit/debit counts and signed opening/closing reconcile to the cent",
                 "every printed daily balance matches complete posting ledger; verified nonposting dates carried only within printed cycle",
                 "service charges: " + data["service_charge_treatment"],
                 f"verified {data['tx_count']} postings; {len(data['printed'])} printed EOD balances; "
                 f"{len(data['balances'])} actual-cycle days reconstructed",
                 "negative-day count covers the exact inclusive printed cycle; target-calendar coverage is diagnostic only"]
    notes += ["review conflict: native cover-summary " + issue for issue in issues]
    row = MonthResult(month=month, gross_deposits=data["credits"] / 100 if "credits" in data else None,
        deposit_count=data.get("credit_count"), negative_days=negative, negative_days_complete=complete,
        confidence=.99 if financial else .75, bank=data["bank"], last4=re.sub(r"\D", "", data["account"])[-4:],
        holder_text_match=name_match(names, data["holder"]) if names else "no",
        account_type="business" if re.search(r"\b(?:business|commercial)\b", data["product"], re.I) else "unclear",
        notes=notes, period_start=start.isoformat() if start else "", period_end=end.isoformat() if end else "",
        source_file=pages[0].file, financial_reconciled=financial, activity_verified=financial,
        beginning_balance=data["opening"] / 100 if "opening" in data else None,
        ending_balance=data["closing"] / 100 if "closing" in data else None)
    row.native_terminal_conflict = bool(issues)
    row.negative_days_verified_minimum = None
    row.native_cover_evidence = {
        "physical_pages": len(pages), "product": data["product"],
        "credit_count": data.get("credit_count"), "credit_cents": data.get("credits"),
        "debit_count": data.get("debit_count"), "debit_cents": data.get("debits"),
        "service_charge_cents": data.get("service_charges"),
        "service_charge_treatment": data.get("service_charge_treatment"),
        "posting_count": data.get("tx_count"), "printed_daily_count": len(data.get("printed", {})),
        "calendar_coverage_policy": "diagnostic only; exact printed cycle governs negative days; no bridging",
        "covered_calendar_days": len(covered),
        "uncovered_calendar_dates": [(calendar_start + dt.timedelta(days=i)).isoformat()
                                     for i in range((calendar_end - calendar_start).days + 1)
                                     if calendar_start + dt.timedelta(days=i) not in covered] if calendar_start else [],
        "verified_actual_cycle_negative_days": sum(a < 0 for a in data.get("balances", {}).values()) if financial else None,
    }
    return [row]
