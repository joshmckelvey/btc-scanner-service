"""Fictional fixtures only. Optional private PDFs are external, read-only, opt-in."""
import calendar
import datetime as dt
import hashlib
import os
from pathlib import Path
import socket
from types import SimpleNamespace

import pytest

from scanner.native_cover_summary import read_cover_summary_file
from scanner.rules import decide


NAME = "Juniper Workshop LLC"
ACCOUNT = "XXXXXX9173"
PRODUCT = "EVERYDAY BUSINESS"
STAMP = "abc123def4567890abc123def4567890"


def positioned(*cells):
    line = ""
    for edge, text in cells:
        line += " " * max(1, edge - len(text) - len(line)) + text
    return line


def dollars(cents):
    return ("-" if cents < 0 else "") + "$" + f"{abs(cents)/100:,.2f}"


def header(end, page, total, account=ACCOUNT, name=NAME):
    if page == 1:
        return (f"{'Statement Ending ' + end:>98}\n"
                f"{' ':50}{name}  Page 1 of {total}\n"
                f"{'Account Number: ' + account:>95}\n"
                "PO Box 100\nFiction City ZZ 12345\n"
                f"{name}             Visit Our Website www.samplebank.example\n"
                "42 Fiction Lane\nFiction City ZZ 12345\n")
    return f"{name}  {account}  Statement Ending {end}  Page {page} of {total}\n"


def footer(end):
    return f"{STAMP} {dt.datetime.strptime(end, '%m/%d/%Y').strftime('%Y%m%d')} Checking Account Statements\n"


def pages_from(texts):
    return [SimpleNamespace(file="fiction.pdf", page=i+1, text=t, layout=t, ocr=False)
            for i, t in enumerate(texts)]


def fixture(month=4, year=2024, opening=100000, last=None, start=None,
            account=ACCOUNT, negative=False, fee_mode="included", images=True,
            credit=1000000):
    last = last or calendar.monthrange(year, month)[1]
    end_date = dt.date(year, month, last)
    start_date = start or dt.date(year, month, 1)
    end = end_date.strftime("%m/%d/%Y")
    date = lambda day: dt.date(year, month, day).strftime("%m/%d/%Y")
    opening = 10000 if negative else opening
    fee = 800 if fee_mode != "zero" else 0
    # Includes every supported flow section, wrapped transaction dates, compact
    # checks in serial rather than posting-date order, and service charge pages.
    categories = {
        "Deposits": [(date(20), credit - 30000, "DEPOSIT")],
        "Electronic Credits": [(date(20), 20000, "MOBILE DEPOSIT")],
        "Other Credits": [(date(20), 10000, "RETURN")],
        "Electronic Debits": [(date(2), 10000, "PAYMENT")],
        "Other Debits": [(date(2), 10000, "TRANSFER")],
        "Checks Cleared": [(date(2), 20000, "101"), (date(3), 20000, "102")],
    }
    if fee:
        categories["Other Debits"].append((end, fee, "SERVICE CHARGE"))
    debits = 60000 + (fee if fee_mode == "included" else 0)
    debit_count = 4 + int(fee_mode == "included")
    closing = opening + credit - 60000 - fee
    overview = ("Summary of Accounts\nAccount Type  Account Number  Ending Balance\n"
                f"{PRODUCT}  {account}  {dollars(closing)}\n")
    financial = (f"{PRODUCT} - {account}\nAccount Summary\nDate Description Amount\n"
                 f"{start_date.strftime('%m/%d/%Y')} Beginning Balance {dollars(opening)}\n"
                 f"3 Credit(s) This Period {dollars(credit)}\n"
                 f"{debit_count} Debit(s) This Period {dollars(debits)}\n"
                 f"{end} Ending Balance {dollars(closing)}\n")
    if fee:
        financial += f"Service Charges {dollars(fee)}\n"
    table_header = positioned((12, "Date"), (50, "Description"), (100, "Amount")) + "\n"
    for section, rows in categories.items():
        financial += section + "\n"
        if section == "Checks Cleared":
            financial += "Check Nbr Date Amount  Check Nbr Date Amount\n"
            financial += f"102* {date(3)} $200.00  101 {date(2)} $200.00\n"
            financial += "* Indicates skipped check number\n"
        else:
            financial += table_header
            for day, amount, desc in rows:
                financial += positioned((12, day), (50, desc), (100, dollars(amount))) + "\n"
                if desc == "PAYMENT":
                    financial += "                 01/01/2010 DATE IN WRAPPED PURCHASE DESCRIPTION\n"
                    financial += "                 reference 123456\n"
    net = {}
    for section, rows in categories.items():
        for day, amount, _ in rows:
            net[day] = net.get(day, 0) + (amount if section.endswith("Credits") or section == "Deposits" else -amount)
    run = opening
    daily = []
    for day in sorted(net):
        run += net[day]
        daily.append(f"{day} {dollars(run)}")
    financial += "Daily Balances\nDate Amount Date Amount Date Amount\n" + "  ".join(daily) + "\n"
    # Fee disclosure is intentionally not a second ledger.
    financial += ("Overdraft and Returned Item Fees\nTotal for this period Total year-to-date\n"
                  "Total Overdraft Fees $0.00 $0.00\nTotal Returned Item Fees $0.00 $0.00\n"
                  "PLEASE CONTACT CUSTOMER SUPPORT FOR OTHER PRODUCTS.\n")
    service = (f"{PRODUCT} - {account} (continued)\nService Charge Summary\n" +
               positioned((50, "Description"), (100, "Amount")) + "\n")
    service += positioned((50, "TOTAL CHARGE FOR SERVICE CHARGE:"), (100, "$8.00")) + "\n"
    if not fee:
        service += positioned((50, "TOTAL CREDIT BACK FOR E-STATEMENT CREDIT"), (100, "-$8.00")) + "\n"
    service += positioned((50, "Total Service Charge"), (100, dollars(fee))) + "\n"
    total = 6 if images else 4
    texts = [header(end, 1, total, account) + overview + footer(end),
             header(end, 2, total, account) + footer(end),
             header(end, 3, total, account) + financial + footer(end),
             header(end, 4, total, account) + service + footer(end)]
    if images:
        texts += [header(end, 5, total, account) + "0000000000000199\n" +
                  f"#0000 {dollars(credit - 30000)}  #101 $200.00  #102 $200.00\n" + footer(end),
                  header(end, 6, total, account) + "THIS PAGE INTENTIONALLY LEFT BLANK\n" + footer(end)]
    return pages_from(texts)


def read(pages, names=None):
    return read_cover_summary_file(pages, [NAME] if names is None else names)


def change(pages, before, after, page=2):
    p = pages[page]
    assert before in p.layout
    p.layout = p.layout.replace(before, after, 1)
    p.text = p.layout
    return pages


def row_for(month, **kwargs):
    return read(fixture(month=month, **kwargs))[0]


def test_complete_counted_cover_pages_and_all_flow_types():
    row = read(fixture())[0]
    assert row.financial_reconciled is True and row.activity_verified
    assert not row.native_terminal_conflict
    assert (row.gross_deposits, row.deposit_count, row.beginning_balance, row.ending_balance) == (10000, 3, 1000, 10392)
    assert (row.bank, row.last4, row.holder_text_match, row.account_type) == ("samplebank.example", "9173", "yes", "business")
    assert row.period_start == "2024-04-01" and row.period_end == "2024-04-30"
    assert row.negative_days_complete and row.negative_days == 0
    assert row.native_cover_evidence["posting_count"] == 8
    assert row.native_cover_evidence["covered_calendar_days"] == 30
    assert row.native_cover_evidence["service_charge_treatment"] == "included in debits"


@pytest.mark.parametrize("fee_mode", ["included", "separate", "zero"])
def test_fee_accounting_proven_from_counts_cents_and_dated_rows(fee_mode):
    row = read(fixture(fee_mode=fee_mode))[0]
    assert row.financial_reconciled is True and row.negative_days_complete
    assert row.ending_balance == (10400 if fee_mode == "zero" else 10392)
    assert row.native_cover_evidence["service_charge_treatment"] == {
        "included": "included in debits", "separate": "separate dated postings", "zero": "zero net charge"}[fee_mode]


def test_negative_calendar_nonposting_weekends_and_zero_not_negative():
    row = read(fixture(negative=True))[0]
    assert row.financial_reconciled and row.negative_days_complete
    assert row.negative_days == 18  # April 2 through April 19, inclusive.
    zero = read(fixture(opening=60000, fee_mode="zero"))[0]
    assert zero.negative_days_complete and zero.negative_days == 0


def test_partial_calendar_is_financially_readable_but_not_fabricated_complete():
    row = read(fixture(month=7, last=30, negative=True))[0]
    assert row.financial_reconciled is True and row.activity_verified
    assert row.negative_days == 18 and row.negative_days_complete
    assert not row.native_terminal_conflict
    assert row.native_cover_evidence["uncovered_calendar_dates"] == ["2024-07-31"]
    assert row.period_end == "2024-07-30"


def test_late_opening_does_not_fill_first_calendar_date():
    row = read(fixture(start=dt.date(2024,4,2)))[0]
    assert row.financial_reconciled and row.negative_days_complete
    assert row.native_cover_evidence["uncovered_calendar_dates"] == ["2024-04-01"]


def test_prior_month_posting_is_not_reset_at_calendar_month_start():
    pages = fixture(start=dt.date(2024,3,31), negative=True)
    # Move one complete debit to the actual prior-month cycle day, preserving
    # cents/counts and independently updating all affected EOD dates.
    pages = change(pages, positioned((12,"04/02/2024"),(50,"PAYMENT"),(100,"$100.00")),
                   positioned((12,"03/31/2024"),(50,"PAYMENT"),(100,"$100.00")))
    pages = change(pages, "04/02/2024 -$300.00", "03/31/2024 $0.00  04/02/2024 -$300.00")
    row = read(pages)[0]
    assert row.financial_reconciled and row.negative_days_complete and row.negative_days == 18


@pytest.mark.parametrize("before,after,page", [
    ("3 Credit(s)", "4 Credit(s)", 2),
    ("5 Debit(s)", "4 Debit(s)", 2),
    ("$10,000.00", "$10,000.01", 2),
    ("04/30/2024 Ending Balance $10,392.00", "04/30/2024 Ending Balance $10,391.99", 2),
    ("Service Charges $8.00", "Service Charges $9.00", 2),
    ("04/02/2024 $600.00", "04/02/2024 $600.01", 2),
    ("04/02/2024 $600.00", "", 2),
    ("04/02/2024 $600.00", "04/02/2024 $600.00  04/02/2024 $600.00", 2),
    ("04/02/2024 $600.00", "04/31/2024 $600.00", 2),
    ("04/02/2024 $600.00", "05/02/2024 $600.00", 2),
    ("#101 $200.00", "#101 $200.01", 4),
    ("#101 $200.00", "#101 $200.00  #101 $200.00", 4),
    ("#0000 $9,700.00", "#0000 $9,700.01", 4),
    ("Page 2 of 6", "Page 2 of 5", 1),
    ("Page 2 of 6", "Page 3 of 6", 1),
    ("Statement Ending 04/30/2024", "Statement Ending 04/29/2024", 3),
    (ACCOUNT + "  Statement", "XXXXXX8899  Statement", 1),
    (PRODUCT + " - " + ACCOUNT, PRODUCT + " - XXXXXX8899", 3),
    (PRODUCT + " - " + ACCOUNT, "OTHER BUSINESS - " + ACCOUNT, 3),
    (NAME + "  " + ACCOUNT, "Different Workshop LLC  " + ACCOUNT, 1),
    (STAMP + " 20240430", STAMP + " 20240429", 4),
    (STAMP, "f" * 32, 3),
    ("EVERYDAY BUSINESS  XXXXXX9173  $10,392.00", "EVERYDAY BUSINESS  XXXXXX9173  $10,392.00\nOTHER BUSINESS  XXXXXX2222  $5.00", 0),
    ("Visit Our Website www.samplebank.example", "Visit Our Website invalid", 0),
    ("Account Number: " + ACCOUNT, "Account Number: XXXXXX8899", 0),
    ("Service Charges $8.00", "Service Charges $8.00\nAdditional Fee $1.00", 2),
    ("102* 04/03/2024 $200.00", "101* 04/03/2024 $200.00", 2),
    ("04/02/2024 $600.00", "04/02/2024 $600.000", 2),
    ("THIS PAGE INTENTIONALLY LEFT BLANK", "Other account - XXXXXX9999\nAccount Summary\n1 Credit(s) This Period $5.00", 5),
    ("Total Service Charge", "Wrong Service Charge Total", 3),
])
def test_corrupted_evidence_is_terminal_not_pass_or_optional_oldest(before, after, page):
    row = read(change(fixture(), before, after, page))[0]
    assert row.financial_reconciled is False
    assert row.native_terminal_conflict and not row.negative_days_complete
    # April is optional oldest; a recognized corrupt supplied April must still
    # force REVIEW instead of being discarded behind three readable months.
    decision = decide([row] + [row_for(m) for m in (5, 6, 7)], dt.date(2024,8,8), [NAME])
    assert decision.outcome == "REVIEW"


@pytest.mark.parametrize("section", ["Deposits", "Electronic Credits", "Other Credits", "Electronic Debits", "Other Debits", "Checks Cleared", "Daily Balances"])
def test_missing_section_does_not_silently_skip_financial_content(section):
    row = read(change(fixture(), section + "\n", "Unsupported Table\n"))[0]
    assert row.native_terminal_conflict and not row.financial_reconciled


def test_missing_extra_out_of_order_physical_pages_and_ocr_fail_closed():
    for bad in [fixture()[:-1], fixture()[1:], fixture()[:2] + fixture()[3:]]:
        rows = read(bad)
        assert rows is not None and rows[0].native_terminal_conflict
    pages = fixture()
    pages[1], pages[2] = pages[2], pages[1]
    assert read(pages)[0].native_terminal_conflict
    pages = fixture()
    pages.append(pages[-1])
    assert read(pages)[0].native_terminal_conflict
    for attribute, value in [("ocr", True), ("layout", ""), ("file", "other.pdf")]:
        pages = fixture()
        setattr(pages[1], attribute, value)
        assert read(pages)[0].native_terminal_conflict


def test_reordered_sections_and_postings_fail_closed():
    pages = fixture()
    text = pages[2].layout
    a, b, c = [text.index(s + "\n") for s in ("Deposits", "Electronic Credits", "Other Credits")]
    pages[2].text = pages[2].layout = text[:a] + text[b:c] + text[a:b] + text[c:]
    assert read(pages)[0].native_terminal_conflict
    pages = fixture()
    # Add a second real credit, maintaining positioned columns but deliberately
    # reversing dates. It must fail even before totals expose the extra item.
    replacement = positioned((12,"04/21/2024"),(50,"DEPOSIT"),(100,"$4,700.00")) + "\n" + positioned((12,"04/20/2024"),(50,"DEPOSIT"),(100,"$5,000.00"))
    pages = change(pages, positioned((12,"04/20/2024"),(50,"DEPOSIT"),(100,"$9,700.00")), replacement)
    row = read(pages)[0]
    assert row.native_terminal_conflict and any("nonchronological" in n for n in row.notes)


def test_extra_or_undated_or_mispositioned_posting_cannot_be_ignored():
    for replacement in [
        positioned((12,"04/02/2024"),(50,"PAYMENT"),(100,"$100.000")),
        positioned((50,"PAYMENT"),(100,"$100.00")),
        positioned((12,"04/02/2024"),(50,"PAYMENT"),(104,"$100.00")),
        positioned((12,"04/02/2024"),(50,"PAYMENT"),(100,"$100.00")) + "\n" + positioned((12,"04/02/2024"),(50,"EXTRA"),(100,"$0.01")),
    ]:
        row = read(change(fixture(), positioned((12,"04/02/2024"),(50,"PAYMENT"),(100,"$100.00")), replacement))[0]
        assert row.native_terminal_conflict and not row.financial_reconciled


def test_section_subtotal_when_printed_is_required_to_match_items_and_cents():
    pages = fixture()
    before = "Electronic Credits\n"
    row = read(change(pages, before, "1 item(s) totaling $9,700.00\n" + before))[0]
    assert row.financial_reconciled
    row = read(change(fixture(), before, "2 item(s) totaling $9,700.00\n" + before))[0]
    assert row.native_terminal_conflict


def test_unrelated_document_and_empty_input_are_not_claimed():
    assert read([]) is None
    assert read(pages_from(["Unrelated page with transactions 1 2 3"])) is None


def test_existing_page_one_account_summary_format_is_not_claimed():
    text = ("Statement Ending 04/30/2024\nPage 1 of 1\nOnline Access www.samplebank.example\n"
            "Summary of Accounts\nAccount Type Account Number Ending Balance\n"
            "EVERYDAY BUSINESS - XXXXXX9173\nAccount Summary\n"
            "3 Credit(s) This Period $10,000.00\n" + footer("04/30/2024"))
    assert read(pages_from([text])) is None


@pytest.mark.parametrize("hidden", ["Account Number: XXXXXX1111", "Summary of Accounts", "Account Summary"])
def test_wrapped_description_cannot_hide_second_account_or_summary(hidden):
    row = read(change(fixture(), "reference 123456", hidden))[0]
    assert row.native_terminal_conflict and not row.financial_reconciled


def test_extra_printed_nonposting_day_must_match_complete_ledger():
    row = read(change(fixture(), "04/02/2024 $600.00", "04/01/2024 $1,000.00  04/02/2024 $600.00"))[0]
    assert row.financial_reconciled and row.negative_days_complete
    row = read(change(fixture(), "04/02/2024 $600.00", "04/01/2024 $1,000.01  04/02/2024 $600.00"))[0]
    assert row.native_terminal_conflict


def test_service_charge_must_have_explicit_posting_not_invented_at_cycle_end():
    pages = fixture(fee_mode="separate")
    dated_fee = positioned((12,"04/30/2024"),(50,"SERVICE CHARGE"),(100,"$8.00")) + "\n"
    row = read(change(pages, dated_fee, ""))[0]
    assert row.native_terminal_conflict and not row.financial_reconciled


def test_missing_cover_dates_and_malformed_all_dates_leave_terminal_sentinel():
    pages = fixture()
    for p in pages:
        p.text = p.layout = p.layout.replace("Statement Ending 04/30/2024", "Statement Ending 99/99/9999")
    row = read(pages)[0]
    assert row.month == "" and row.native_terminal_conflict
    assert decide([row] + [row_for(m) for m in (5,6,7)], dt.date(2024,8,8), [NAME]).outcome == "REVIEW"
    pages = change(fixture(), "3 Credit(s) This Period $10,000.00", "Unreadable credit summary")
    row = read(pages)[0]
    assert row.month == "2024-04" and row.gross_deposits is None and row.native_terminal_conflict


def test_holder_match_only_reads_bound_customer_title_not_credit_counterparty():
    row = read(fixture(), ["Mobile Deposit LLC"])[0]
    assert row.holder_text_match == "no"
    before = positioned((12,"04/20/2024"),(50,"MOBILE DEPOSIT"),(100,"$200.00"))
    after = positioned((12,"04/20/2024"),(50,"Other Applicant LLC"),(100,"$200.00"))
    row = read(change(fixture(), before, after), ["Other Applicant LLC"])[0]
    assert row.financial_reconciled and row.holder_text_match == "no"


def test_multiple_accounts_or_cycles_in_one_file_never_cherry_picked():
    for second in [fixture(account="XXXXXX6666"), fixture(month=5)]:
        joined = fixture() + second
        for i, p in enumerate(joined, 1):
            p.page = i
        rows = read(joined)
        assert rows is not None and rows[0].native_terminal_conflict


def test_different_account_next_month_never_bridges_missing_date():
    partial = row_for(7, last=30)
    next_account = row_for(8, start=dt.date(2024,7,31), account="XXXXXX6666")
    assert partial.financial_reconciled and next_account.financial_reconciled
    assert partial.negative_days_complete and next_account.negative_days_complete
    assert partial.native_cover_evidence["uncovered_calendar_dates"] == ["2024-07-31"]
    assert partial.last4 != next_account.last4
    rows = [row_for(5), row_for(6), partial, next_account]
    assert decide(rows, dt.date(2024,9,8), [NAME]).outcome == "PASS"


def test_review_missing_and_genuine_dnq_remain_distinct():
    complete = [row_for(m) for m in (4,5,6,7)]
    assert decide(complete, dt.date(2024,8,8), [NAME]).outcome == "PASS"
    assert decide(complete[1:], dt.date(2024,8,8), [NAME]).outcome == "PASS"
    assert decide([complete[0],complete[1],complete[3]], dt.date(2024,8,8), [NAME]).outcome == "MISSING_ITEMS"
    partial = complete[:3] + [row_for(7,last=30)]
    assert decide(partial, dt.date(2024,8,8), [NAME]).outcome == "PASS"
    assert decide([row_for(m, negative=True) for m in (4,5,6,7)], dt.date(2024,8,8), [NAME]).outcome == "DNQ_NEG_DAYS"
    assert decide([row_for(m, credit=400000) for m in (4,5,6,7)], dt.date(2024,8,8), [NAME]).outcome == "DNQ_LOW_REV"


def test_missing_actual_cycle_daily_day_fails_closed():
    pages = fixture()
    daily = "04/02/2024 $600.00  04/03/2024 $400.00  04/20/2024 $10,400.00  04/30/2024 $10,392.00"
    assert daily in pages[2].layout
    pages = change(pages, daily, "04/02/2024 $600.00  04/03/2024 $400.00  04/20/2024 $10,400.00")
    row = read(pages)[0]
    assert row.native_terminal_conflict and not row.financial_reconciled


def test_pure_reader_never_connects_or_invokes_providers(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("pure native reader must not invoke network")
    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)
    assert read(fixture())[0].financial_reconciled


def test_opt_in_private_original_regression_without_applicant_constants(monkeypatch):
    root_value = os.environ.get("BTC_COVER_SUMMARY_PRIVATE_DIR")
    if not root_value:
        pytest.skip("external private original fixtures are opt-in")
    import pymupdf
    # This layout generator is pure native text; no read_pdf_pages/OCR callbacks,
    # service, provider, or network operation enters this private regression.
    from scanner.extract import positioned_text
    root = Path(root_value)
    paths = sorted(root.glob("*-original.pdf"))
    assert paths
    def forbidden(*args, **kwargs):
        pytest.fail("private native regression must remain offline")
    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)
    all_rows = []
    for path in paths:
        digest = hashlib.sha256(path.read_bytes()).digest()
        with pymupdf.open(path) as document:
            pages = [SimpleNamespace(file=path.name, page=i+1, text=p.get_text("text"), layout=positioned_text(p), ocr=False)
                     for i,p in enumerate(document)]
        native = read(pages, [])
        assert native is not None and len(native) == 1
        assert native[0].financial_reconciled and native[0].activity_verified
        assert native[0].bank and native[0].bank != native[0].native_cover_evidence["product"]
        layout_path = path.with_suffix(".txt")
        if layout_path.exists():
            layout_pages = pages_from([p for p in layout_path.read_text().split("\f") if p.strip()])
            layout = read(layout_pages, [])[0]
            assert (native[0].gross_deposits, native[0].beginning_balance, native[0].ending_balance,
                    native[0].negative_days, native[0].negative_days_complete) == (
                        layout.gross_deposits, layout.beginning_balance, layout.ending_balance,
                        layout.negative_days, layout.negative_days_complete)
        assert hashlib.sha256(path.read_bytes()).digest() == digest
        all_rows.extend(native)
    assert any(not row.negative_days_complete for row in all_rows)
    assert any(row.negative_days and row.negative_days > 0 for row in all_rows)
    assert decide(all_rows, dt.date(2026,12,8), []).outcome == "REVIEW"
