"""Synthetic native checking statements; original evidence is private and opt-in."""
import calendar
import datetime as dt
import hashlib
import json
import os
from dataclasses import asdict
from pathlib import Path
import socket

import pytest

from scanner.extract import PageText, _reader_strong, positioned_text
from scanner.native_chase import read_account_summary_file
from scanner.rules import decide


def row(*cells):
    text = ""
    for edge, value in cells:
        assert edge - len(value) > len(text)
        text += " " * (edge - len(value) - len(text)) + value
    return text


def amount(value, dollar=False):
    return ("-" if value < 0 else "") + ("$" if dollar else "") + f"{abs(value)/100:,.2f}"


def fixture(month=4, year=2031, bank="North Lantern Bank, N.A.", holder="Cobalt Tools LLC",
            account="000003927460", total=3, opening=-10000):
    """Five sections, wrapped description date, repeated serial, paid-date column.

    A genuine complete cycle begins on the prior month's last day. A description
    date on a check deliberately differs from its PAID date.
    """
    end = dt.date(year, month, calendar.monthrange(year, month)[1])
    start = end.replace(day=1) - dt.timedelta(days=1)
    period = f"{start:%B %d, %Y} through {end:%B %d, %Y}"
    d = lambda day: f"{month:02}/{day:02}"
    close = opening + 1000000 - 20000 - 5000 - 10000 - 1000
    def header(page):
        text = row((170, period)) + "\n" if page != 1 else row((55, bank), (170, period)) + "\n"
        text += row((170, account)) + "\n" + row((155, "Account Number:")) + "\n"
        if page == 1:
            text += (row((55, "P O Box 73")) + "\n" + row((55, "EXAMPLE CITY NY 10000")) + "\n"
                     + row((55, holder), (185, "International Calls: 1-800-555-0199")) + "\n"
                     + row((55, "17 Fiction Avenue")) + "\n" + row((55, "SAMPLE CITY NY 10001")) + "\n")
        return text
    first = (header(1) + "CHECKING SUMMARY Universal Business Checking\nINSTANCES AMOUNT\n"
             + f"Beginning Balance {amount(opening, True)}\n"
             + "Deposits and Additions 1 10,000.00\nChecks Paid 2 -200.00\n"
             + "ATM & Debit Card Withdrawals 1 -50.00\nElectronic Withdrawals 1 -100.00\nFees 1 -10.00\n"
             + f"Ending Balance 6 {amount(close, True)}\n"
             + "DEPOSITS AND ADDITIONS\n" + row((20, "DATE"), (60, "DESCRIPTION"), (190, "AMOUNT")) + "\n"
             + row((20, d(3)), (80, "Payment from Unrelated Customer LLC"), (190, "$10,000.00")) + "\n"
             + "                                  02/17 DATE IN WRAPPED DESCRIPTION\n"
             + row((60, "Total Deposits and Additions"), (190, "$10,000.00")) + "\n")
    second = (header(2) + "CHECKS PAID\n" + row((20, "CHECK NO."), (70, "DESCRIPTION"), (145, "PAID"), (190, "AMOUNT")) + "\n"
              + row((20, "301 ^"), (70, d(1)), (145, d(2)), (190, "$120.00")) + "\n"
              + row((20, "301 * ^"), (145, d(4)), (190, "80.00")) + "\n"
              + row((60, "Total Checks Paid"), (190, "$200.00")) + "\n"
              + "ATM & DEBIT CARD WITHDRAWALS\n" + row((20, "DATE"), (60, "DESCRIPTION"), (190, "AMOUNT")) + "\n"
              + row((20, d(4)), (80, "Card 9999 Purchase 02/01"), (190, "$50.00")) + "\n"
              + row((65, "Total ATM & Debit Card Withdrawals"), (190, "$50.00")) + "\n")
    third = (header(3) + "ELECTRONIC WITHDRAWALS\n" + row((20, "DATE"), (60, "DESCRIPTION"), (190, "AMOUNT")) + "\n"
             + row((20, d(4)), (110, "Transfer to Business Complete Checking 111111112222"), (190, "$100.00")) + "\n"
             + row((60, "Total Electronic Withdrawals"), (190, "$100.00")) + "\n"
             + "FEES\n" + row((20, "DATE"), (60, "DESCRIPTION"), (190, "AMOUNT")) + "\n"
             + row((20, d(4)), (80, "Service fee"), (190, "$10.00")) + "\n"
             + row((60, "Total Fees"), (190, "$10.00")) + "\n"
             + "DAILY ENDING BALANCE\nDATE AMOUNT DATE AMOUNT DATE AMOUNT\n"
             + f"{d(2)} {amount(opening-12000, True)}  {d(3)} {amount(opening-12000+1000000)}  {d(4)} {amount(close)}\n")
    pages = [first, second, third]
    # Unbounded enclosure count: all supplied physical pages must be consumed.
    for page in range(4, total + 1):
        pages.append(header(page) + "CHECK IMAGES\nCounterparty Name LLC Account Number: 777777777777\n")
    return [PageText("synthetic.pdf", i, text + f"Page {i} of {total}\n", layout=text + f"Page {i} of {total}\n")
            for i, text in enumerate(pages, 1)]


def read(pages, names=None):
    return read_account_summary_file(pages, names if names is not None else ["Cobalt Tools LLC"])


def mutate(pages, before, after, page=0):
    p = pages[page]
    assert before in p.layout
    text = p.layout.replace(before, after, 1)
    pages[page] = PageText(p.file, p.page, text, layout=text)
    return pages


def assert_closed(pages):
    records = read(pages)
    assert records is not None and records
    assert not any(_reader_strong(r) for r in records)
    assert all(r.financial_reconciled is False and not r.negative_days_complete and r.negative_days is None for r in records)
    assert all(any(s.startswith("review conflict:") for s in r.notes) for r in records)
    # Valid companion months cannot convert recognized malformed evidence to PASS.
    other = [read(fixture(month=m))[0] for m in (1, 2, 3)]
    decision = decide(records + other, dt.date(2031, 5, 7), ["Cobalt Tools LLC"])
    assert decision.status != "PASS"
    return records


def test_structural_full_ledger_identity_cycle_and_paid_column():
    r = read(fixture())[0]
    assert _reader_strong(r) and r.financial_reconciled and r.activity_verified
    assert (r.month, r.gross_deposits, r.deposit_count) == ("2031-04", 10000, 1)
    assert r.negative_days == 3  # prior month day, April 1, April 2
    assert r.period_start == "2031-03-31" and r.period_end == "2031-04-30"
    assert r.last4 == "7460" and r.bank == "North Lantern Bank, N.A."
    assert r.account_type == "business" and r.holder_text_match == "yes"
    assert (r.beginning_balance, r.ending_balance) == (-100, 9540)
    assert any("6 ledger items; all 3 printed EOD" in s for s in r.notes)


@pytest.mark.parametrize("year,month,bank,holder,account", [
    (2029, 2, "Prairie Violet Credit Union", "Juniper Arts Inc", "XX88234019"),
    (2032, 1, "Orbit Commerce Bank", "Saffron Repairs LLC", "000000123567"),
    (2040, 9, "Fable River Bank, N.A.", "Silver Loom Company", "******339955"),
])
def test_no_bank_name_account_or_month_allowlists(year, month, bank, holder, account):
    r = read(fixture(month, year, bank, holder, account), [holder])[0]
    assert _reader_strong(r) and r.holder_text_match == "yes"
    assert r.bank == bank and r.last4 == account[-4:]
    assert r.month == f"{year:04}-{month:02}"


@pytest.mark.parametrize("before,after,page", [
    ("Deposits and Additions 1", "Deposits and Additions 2", 0),
    ("10,000.00", "10,000.01", 0),
    ("Ending Balance 6", "Ending Balance 7", 0),
    ("$9,540.00", "$9,540.01", 0),
    ("Checks Paid 2 -200.00", "Checks Paid 2 200.00", 0),
    ("Fees 1 -10.00", "Fees 1 -10.00\nOther Debit 1 -0.01", 0),
    ("Checks Paid 2 -200.00", "Checks Paid 2 -200.00\nChecks Paid 2 -200.00", 0),
    ("$10,000.00", "$10,000.000", 0),
    ("$120.00", "$120.01", 1),
    ("$120.00", "$120.000", 1),
    ("04/02", "04/99", 1),
    ("04/02", "05/02", 1),
    ("04/02", "     ", 1),
    ("Total Checks Paid", "Total Missing Checks", 1),
    ("DAILY ENDING BALANCE", "MISSING DAILY ENDING TABLE", 2),
    ("-$220.00", "-$220.01", 2),
    ("04/02 -$220.00", "04/02 -$220.00  04/02 -$220.00", 2),
    ("04/02 -$220.00", "04/99 -$220.00", 2),
    ("Page 2 of 3", "Page 2 of 4", 1),
    ("Page 2 of 3", "Page 1 of 3", 1),
    ("Page 2 of 3", "Page 2 of 3\nPage 2 of 3", 1),
    ("000003927460", "000003927461", 1),
    ("Account Number:", "Account Number:\nAccount Number:", 1),
    ("March 31, 2031", "March 30, 2031", 1),
    ("March 31, 2031", "March 99, 2031", 0),
    ("INSTANCES AMOUNT", "COUNT BAD COLUMNS", 0),
    ("Beginning Balance -$100.00", "Beginning Balance -$100.000", 0),
    ("Ending Balance 6 $9,540.00", "", 0),
    ("Ending Balance 6 $9,540.00", "Ending Balance 6 $9,540.00\nEnding Balance 6 $9,540.00", 0),
    ("Ending Balance 6 $9,540.00", "Ending Balance 6 $9,540.00\nOther Debit 1 -0.01", 0),
    ("CHECKING SUMMARY Universal Business Checking", "MISSING SUMMARY", 0),
    ("CHECKING SUMMARY", "CHECKING SUMMARY\nCHECKING SUMMARY", 0),
])
def test_corruption_fail_closed(before, after, page):
    assert_closed(mutate(fixture(), before, after, page))


@pytest.mark.parametrize("missing", [0, 1, 2])
def test_missing_any_page_cannot_fall_through(missing):
    pages = fixture()
    del pages[missing]
    assert_closed(pages)


def test_duplicate_physical_page_and_account_headers_fail_closed():
    pages = fixture()
    assert_closed(pages[:2] + [pages[1]] + pages[2:])
    pages = fixture()
    p = pages[1]
    # Same dated panel with two possible accounts is not first-number-wins.
    p.layout = p.layout.replace("Account Number:", "Account Number:\n" + row((170, "000009999999")))
    p.text = p.layout
    assert_closed(pages)


def test_ledger_missing_or_duplicate_rows_fail_closed():
    for duplicate in (False, True):
        pages = fixture()
        p = pages[1]
        lines = p.layout.splitlines()
        index = next(i for i, line in enumerate(lines) if "301 ^" in line)
        if duplicate:
            lines.insert(index, lines[index])
        else:
            del lines[index]
        p.layout = p.text = "\n".join(lines)
        assert_closed(pages)


def test_daily_sparse_table_without_full_ledger_is_never_proof():
    pages = fixture()
    p = pages[0]
    p.layout = p.text = "\n".join(line for line in p.layout.splitlines() if "Payment from" not in line)
    assert_closed(pages)


def test_no_partial_page_cap_and_image_account_is_not_identity():
    pages = fixture(total=91)
    r = read(pages)[0]
    assert _reader_strong(r) and r.last4 == "7460"
    assert_closed(pages[:-1])
    # Missing nonposting-page headers also invalidate complete-file proof.
    pages[-1].layout = pages[-1].text = "CHECK IMAGES Counterparty Name LLC Account Number: 777777777777"
    assert_closed(pages)


def test_holder_never_from_counterparty_or_bank_marketing():
    pages = fixture()
    assert read(pages, ["Unrelated Customer LLC"])[0].holder_text_match == "no"
    assert read(pages, ["Counterparty Name LLC"])[0].holder_text_match == "no"
    assert read(pages, ["North Lantern Bank"])[0].holder_text_match == "no"
    r = read(mutate(fixture(), "Cobalt Tools LLC", "Other Actual Holder LLC"))[0]
    assert _reader_strong(r) and r.holder_text_match == "no"
    r = read(mutate(fixture(), "Universal Business Checking", "Universal Checking"))[0]
    assert r.account_type == "unclear"  # counterparty Business Checking is inert


def test_ocr_or_missing_positioned_text_is_not_strong():
    pages = fixture()
    pages[1].ocr = True
    assert_closed(pages)
    pages = fixture()
    pages[1].layout = ""
    assert_closed(pages)


def test_multiple_complete_statement_cycles_and_global_bad_file():
    pages = []
    for month in (1, 2, 3, 4):
        pages.extend(fixture(month=month))
    for i, p in enumerate(pages, 1):
        p.page = i
    records = read(pages)
    assert len(records) == 4 and all(_reader_strong(r) for r in records)
    assert decide(records, dt.date(2031, 5, 7), ["Cobalt Tools LLC"]).status == "PASS"
    assert_closed(mutate(pages, "Deposits and Additions 1", "Deposits and Additions 2"))


def test_unrelated_formats_return_none():
    assert read([]) is None
    for text in ("Unrelated statement", "Account Summary Credits Debits", "Invoice Number: 42"):
        assert read([PageText("other.pdf", 1, text, layout=text)]) is None


def test_private_original_opt_in_offline(monkeypatch):
    """Manifest, holder, source paths, hash and expected facts all stay external."""
    manifest = os.environ.get("BTC_CHASE_PRIVATE_MANIFEST")
    if not manifest:
        pytest.skip("private original fixture is outside repo and explicitly opt-in")
    proof = json.loads(Path(manifest).read_text())
    source = Path(proof["path"])
    data = source.read_bytes()
    assert hashlib.sha256(data).hexdigest() == proof["sha256"]
    def forbidden(*args, **kwargs):
        pytest.fail("native original proof must not use network, OCR or providers")
    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)
    import pymupdf
    with pymupdf.open(stream=data, filetype="pdf") as document:
        pages = [PageText(source.name, i + 1, p.get_text("text", sort=True), layout=positioned_text(p))
                 for i, p in enumerate(document)]
        assert len(pages) == proof["expected"]["page_count"]
    records = read(pages, [proof["holder"]])
    assert len(records) == 1
    r = records[0]
    for key, expected in proof["expected"]["month_result"].items():
        assert getattr(r, key) == expected, key
    assert _reader_strong(r)
    from scanner.native_chase import _account, _identity, _ledger, _period, _summary
    parsed = {"issues": []}
    parsed["start"], parsed["end"] = _period(pages[0].layout)
    parsed["account"], panel = _account(pages[0].layout)
    parsed["bank"], parsed["holder"] = _identity(pages[0].layout, panel)
    _summary(pages[0].layout, parsed)
    _ledger(pages, parsed)
    assert not parsed["issues"]
    assert {key: [len(rows), sum(v for _, v in rows)] for key, rows in parsed["rows"].items()} == proof["expected"]["sections"]
    assert len(parsed["printed"]) == proof["expected"]["printed_daily_count"]
    assert sum(v < 0 for d, v in parsed["daily"].items() if d.month == parsed["end"].month) == proof["expected"]["calendar_negative_days"]
    decision = decide(records, dt.date.fromisoformat(proof["acceptance_date"]), [proof["holder"]])
    assert decision.outcome == "MISSING_ITEMS" and decision.status == "REVIEW"
    assert decision.detail["required_months"] == proof["expected"]["required_months"]
    assert decision.detail["months_found"] == [r.month]
    # Service translates MISSING_ITEMS to MISSING_MONTHS. This test deliberately
    # calls neither service nor provider nor network; root integration is owned
    # by the parent task. Missing historical evidence must never become PASS.
    for missing in (0, 7, 15):
        damaged = read([p for i, p in enumerate(pages) if i != missing], [proof["holder"]])
        assert damaged is not None and not any(_reader_strong(row) for row in damaged)
    assert hashlib.sha256(source.read_bytes()).hexdigest() == proof["sha256"]
    output = proof.get("output")
    if output:
        Path(output).write_text(json.dumps({"source_sha256": proof["sha256"], "page_count": len(pages),
            "month_result": asdict(r), "sections": proof["expected"]["sections"],
            "printed_daily_count": len(parsed["printed"]), "cycle_daily": {str(d): v for d, v in parsed["daily"].items()},
            "decision": asdict(decision), "expected_service_outcome": "MISSING_MONTHS",
            "scope": "offline native read plus unchanged rules; no service invocation"}, indent=2) + "\n")


@pytest.mark.parametrize('heading', ['CHECKING SUMMARY', 'DEPOSITS AND ADDITIONS', 'DAILY ENDING BALANCE'])
def test_generic_summary_without_counted_or_positioned_structure_is_unrelated(heading):
    text = ('Different Business Bank\nGeneric Business Checking\nAccount Number: 000003927460\n'
            'March 31, 2031 through April 30, 2031\n' + heading + '\n'
            'Beginning Balance $100.00\nDeposits and Additions $10,000.00\n'
            'Ending Balance $10,100.00\nTRANSACTION DETAIL\n04/03 Deposit 10,000.00\n')
    assert read_account_summary_file([PageText('generic.pdf', 1, text, layout=text)], ['Cobalt Tools LLC']) is None
