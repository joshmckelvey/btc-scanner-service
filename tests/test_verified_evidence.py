"""Pure, fictional text-only tests: no providers, databases, or applicant files."""
import copy
import datetime as dt
import socket
import urllib.request

import pytest

from scanner.rules import decide, resolve_months
from scanner.verified_evidence import verify_source


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def blocked(*args, **kwargs):
        raise AssertionError("network forbidden in fictional verifier tests")
    monkeypatch.setattr(socket, "create_connection", blocked)
    monkeypatch.setattr(urllib.request, "urlopen", blocked)


def quote(page, text):
    return {"page": page, "text": text}


def money(value):
    return (f"(${abs(value):,.2f})" if value < 0 else f"${value:,.2f}")


def fixture(start="2026-07-01", end="2026-07-31", last4="1234", *, daily_page=1,
            summary_page=1, total_pages=1, beginning=100, credits=10000, debits=9900,
            balances=None, product="Business Checking", holder="Fictional Example LLC"):
    start_date, end_date = dt.date.fromisoformat(start), dt.date.fromisoformat(end)
    ending = round(beginning + credits - debits, 2)
    pages = {p: f"Fictional disclosure text for physical sheet {p}.\n" for p in range(1, total_pages + 1)}
    header = ["Fictional Bank", f"Account Product: {product}", f"Account Holder: {holder}",
              f"Account Number: ****{last4}", f"Statement Period {start_date:%B %d, %Y} through {end_date:%B %d, %Y}"]
    pages[1] = "\n".join(header) + "\n"
    if summary_page != 1:
        pages[summary_page] += f"Account Number: ****{last4}\n"
    pages[summary_page] += "Account Summary\n"
    summary_rows = []
    for kind, label, value in [("beginning_balance", "Beginning balance", beginning),
                               ("total_deposits", "Total deposits", credits),
                               ("total_withdrawals", "Total withdrawals", debits),
                               ("ending_balance", "Ending balance", ending)]:
        line = f"{label} {money(value)}"
        pages[summary_page] += line + "\n"
        summary_rows.append({"kind": kind, "label": label, "amount": value,
                             "source_page": summary_page, "quote": line})
    pages[daily_page] += "Daily Ending Balances\nDate Balance\n"
    if balances is None:
        balances = {start_date + dt.timedelta(days=i): ending for i in range((end_date-start_date).days+1)}
    daily = []
    for day, value in sorted(balances.items()):
        line = f"{day:%m/%d} {money(value)}"
        pages[daily_page] += line + "\n"
        daily.append({"date": day.isoformat(), "balance": value, "source_page": daily_page, "quote": line})
    statement = {"period_start": start, "period_end": end, "bank": "Fictional Bank",
                 "bank_quote": quote(1, header[0]), "account_product": product,
                 "product_quote": quote(1, header[1]), "account_names": [holder],
                 "holder_quote": quote(1, header[2]), "last4": last4,
                 "account_quote": quote(1, header[3]), "period_quote": quote(1, header[4]),
                 "source_pages": list(pages), "summary_rows": summary_rows, "daily_balances": daily,
                 "balance_evidence": {"basis": "printed_daily", "all_rows_extracted": True,
                                      "source_pages": [daily_page], "coverage_start": start,
                                      "coverage_end": end, "carry_forward_text": None,
                                      "carry_forward_page": None}}
    return {"pages_read": list(pages), "partial": False, "statements": [statement]}, pages


def verify(data, pages, names=None, total_pages=None):
    return verify_source(data, pages, names if names is not None else ["Fictional Example LLC"],
                         "fictional-only.pdf", len(pages) if total_pages is None else total_pages)


def rejected(data, pages, expected=None, **kwargs):
    rows, reasons = verify(data, pages, **kwargs)
    assert rows == []
    assert reasons
    assert all("Fictional" not in r and "pdf" not in r and "http" not in r for r in reasons)
    if expected:
        assert any(expected in reason for reason in reasons), reasons


def test_valid_ordinary_exact_quotes_and_all_required_flags():
    data, pages = fixture()
    data["statements"][0].update(confidence=0, negative_days=31, account_type="personal")
    rows, reasons = verify(data, pages)
    assert not reasons and len(rows) == 1
    row = rows[0]
    assert row.month == "2026-07" and row.gross_deposits == 10000
    assert row.negative_days == 0 and row.negative_days_complete
    assert row.confidence >= .9 and row.financial_reconciled and row.activity_verified
    assert row.native_periods_complete is False and not row.incomplete
    assert row.bank == "Fictional Bank" and row.last4 == "1234"
    assert row.holder_text_match == "yes" and row.account_type == "business"
    assert row.period_start == "2026-07-01" and row.period_end == "2026-07-31"
    assert row.source_file == "fictional-only.pdf"
    assert row.notes[0] == "read by verified AI backup"
    assert "10000 + 1000000 - 990000 = 20000" in " ; ".join(row.notes)


def test_page_three_summary_does_not_assume_first_page_totals():
    data, pages = fixture(summary_page=3, daily_page=4, total_pages=4)
    rows, reasons = verify(data, pages)
    assert not reasons and rows[0].financial_reconciled


@pytest.mark.parametrize("mutation,expected", [
    (lambda d, p: p.pop(2), "physical_pages_missing"),
    (lambda d, p: d["pages_read"].remove(2), "pages_read_incomplete"),
    (lambda d, p: d["pages_read"].append(1), "pages_read_incomplete"),
    (lambda d, p: d.update(partial=True), "source_partial"),
    (lambda d, p: p.update({2: "  "}), "blank_or_unsupported"),
    (lambda d, p: p.update({2: "[TEXT CLIPPED: INCOMPLETE]"}), "clipped_or_unsupported"),
    (lambda d, p: p.update({0: "unsupported"}), "physical_pages_missing"),
])
def test_source_page_completeness(mutation, expected):
    data, pages = fixture(total_pages=3, daily_page=3)
    mutation(data, pages)
    rejected(data, pages, expected, total_pages=3)


@pytest.mark.parametrize("key,bad,expected", [
    ("bank", "Invented Bank", "bank_not_in_quote"),
    ("last4", "9876", "undeclared_source_account"),
    ("account_names", ["Invented Company LLC"], "holder_not_in_quote"),
    ("account_product", "Invented Business Product", "product_not_in_quote"),
    ("period_start", "2026-07-02", None),
    ("period_end", "2026-07-30", None),
])
def test_hallucinated_identity_or_period(key, bad, expected):
    data, pages = fixture()
    data["statements"][0][key] = bad
    rejected(data, pages, expected)


def test_quote_from_wrong_physical_page_cannot_authenticate():
    data, pages = fixture(total_pages=2)
    data["statements"][0]["bank_quote"]["page"] = 2
    rejected(data, pages, "quote_not_found")


def test_hallucinated_quote_and_amount_rejected_independently():
    data, pages = fixture()
    data["statements"][0]["summary_rows"][1]["amount"] = 10001
    rejected(data, pages, "summary_amount_not_in_quote")
    data["statements"][0]["summary_rows"][1]["quote"] = "Total deposits $10,001.00"
    rejected(data, pages, "quote_not_found")


def test_summary_cannot_take_unrelated_amount_from_broad_quote():
    data, pages = fixture()
    row = data["statements"][0]["summary_rows"][0]
    row["quote"] += "\n" + data["statements"][0]["summary_rows"][1]["quote"]
    rejected(data, pages, "summary_amount_not_in_quote")


def test_daily_cannot_take_transaction_amount_or_broad_page_quote():
    data, pages = fixture()
    pages[1] = pages[1].replace("Daily Ending Balances", "Transaction Details")
    rejected(data, pages, "missing_printed_daily_table")
    data, pages = fixture()
    data["statements"][0]["daily_balances"][0]["quote"] = pages[1]
    rejected(data, pages, "row_quote_too_broad")


def test_claimed_complete_daily_rows_cannot_omit_actual_source_row():
    data, pages = fixture()
    data["statements"][0]["daily_balances"].pop(5)
    rejected(data, pages, "daily_rows_omitted_or_unprinted")


def test_sparse_without_carry_forward_cannot_certify_even_no_negatives():
    data, pages = fixture(balances={dt.date(2026, 7, 1): 200, dt.date(2026, 7, 31): 200})
    data["statements"][0]["negative_balance_days"] = 0
    rejected(data, pages, "daily_dates_incomplete_without_carry_forward")


def test_explicit_printed_carry_forward_reconstructs_negative_days():
    balances = {dt.date(2026, 7, 3): -2, dt.date(2026, 7, 6): 200}
    data, pages = fixture(balances=balances)
    convention = "Balances remain unchanged on dates not listed."
    pages[1] += convention + "\n"
    data["statements"][0]["balance_evidence"].update(carry_forward_text=convention, carry_forward_page=1)
    rows, reasons = verify(data, pages)
    assert not reasons and rows[0].negative_days == 3


@pytest.mark.parametrize("convention", ["Balances might remain unchanged.", "Daily balances table.",
                                           "Balances remain unchanged on dates not listed. This is not the convention."])
def test_no_loose_carry_forward_regex(convention):
    data, pages = fixture(balances={dt.date(2026, 7, 31): 200})
    pages[1] += convention + "\n"
    data["statements"][0]["balance_evidence"].update(carry_forward_text=convention, carry_forward_page=1)
    rejected(data, pages, "invalid_carry_forward_convention")


def test_carry_forward_quote_must_exist_on_its_same_physical_table_page():
    data, pages = fixture(total_pages=2, balances={dt.date(2026, 7, 31): 200})
    convention = "Balances remain unchanged on dates not listed."
    pages[2] += convention + "\n"
    data["statements"][0]["balance_evidence"].update(carry_forward_text=convention, carry_forward_page=1)
    rejected(data, pages, "quote_not_found")


def test_signed_negative_balances_and_fee_cents_not_rounded_away():
    balances = {dt.date(2026, 7, day): (-.01 if day < 4 else 199.99) for day in range(1, 32)}
    data, pages = fixture(credits=10000, debits=9900.01, balances=balances)
    rows, reasons = verify(data, pages)
    assert not reasons and rows[0].negative_days == 3 and rows[0].ending_balance == 199.99
    # A one-cent summary error is not tolerated.
    data["statements"][0]["summary_rows"][3]["amount"] = 200
    pages[1] = pages[1].replace("Ending balance $199.99", "Ending balance $200.00")
    data["statements"][0]["summary_rows"][3]["quote"] = "Ending balance $200.00"
    rejected(data, pages, "summary_does_not_reconcile")


@pytest.mark.parametrize("printed", ["-$0.01", "$-0.01", "$0.01-", "($0.01)"])
def test_all_printed_negative_sign_forms_remain_negative(printed):
    balances = {dt.date(2026, 7, day): (-.01 if day == 2 else 200) for day in range(1, 32)}
    data, pages = fixture(balances=balances)
    pages[1] = pages[1].replace("07/02 ($0.01)", f"07/02 {printed}")
    data["statements"][0]["daily_balances"][1]["quote"] = f"07/02 {printed}"
    rows, reasons = verify(data, pages)
    assert not reasons and rows[0].negative_days == 1


@pytest.mark.parametrize("value", [True, False, float("nan"), float("inf"), -.01, 1.001, "10000"])
def test_invalid_numeric_deposits(value):
    data, pages = fixture()
    data["statements"][0]["summary_rows"][1]["amount"] = value
    rejected(data, pages)


@pytest.mark.parametrize("target", ["pages_read", "source_pages", "quote_page", "all_rows"])
def test_bool_is_never_physical_page_or_completeness(target):
    data, pages = fixture()
    statement = data["statements"][0]
    if target == "pages_read":
        data["pages_read"] = [True]
    elif target == "source_pages":
        statement["source_pages"] = [True]
    elif target == "quote_page":
        statement["bank_quote"]["page"] = True
    else:
        statement["balance_evidence"]["all_rows_extracted"] = 1
    rejected(data, pages)


def test_hidden_conflicting_original_summary_is_not_ignored():
    data, pages = fixture()
    pages[1] = pages[1].replace("Total deposits $10,000.00", "Total deposits $10,000.00\nTotal deposits $11,000.00")
    rejected(data, pages, "summary_conflict")


def test_duplicate_daily_dates_in_source_or_model_are_rejected():
    data, pages = fixture()
    data["statements"][0]["daily_balances"].append(copy.deepcopy(data["statements"][0]["daily_balances"][0]))
    rejected(data, pages, "duplicate_daily_date")
    data, pages = fixture()
    pages[1] += "07/02 ($20.00)\n"
    rejected(data, pages, "duplicate_daily_date")


def test_bank_domain_is_identity_not_account_product():
    data, pages = fixture(product="Business Advantage Checking")
    pages[1] = pages[1].replace("Fictional Bank\n", "www.fictionalbank.example\n", 1)
    data["statements"][0]["bank_quote"] = quote(1, "www.fictionalbank.example")
    rows, reasons = verify(data, pages)
    assert not reasons and rows[0].bank == "Fictional Bank"
    data["statements"][0]["bank"] = "Business Advantage Checking"
    rejected(data, pages, "bank_not_in_quote")


@pytest.mark.parametrize("product,holder,kind", [
    ("Everyday Checking", "Fictional Example LLC", "business"),
    ("Everyday Checking", "Fictional Example Inc", "business"),
    ("Commercial Checking", "Fictional Alex Sample", "business"),
    ("Personal Checking", "Fictional Alex Sample", "personal"),
    ("Everyday Checking", "Fictional Alex Sample", "unclear"),
])
def test_account_kind_comes_only_from_genuine_product_or_holder(product, holder, kind):
    data, pages = fixture(product=product, holder=holder)
    rows, reasons = verify(data, pages)
    assert not reasons and rows[0].account_type == kind


def test_business_payee_does_not_reclassify_personal_holder():
    data, pages = fixture(product="Personal Checking", holder="Fictional Alex Sample")
    pages[1] += "Transaction Details\n07/10 Paid to Fictional Example LLC $100.00\n"
    rows, reasons = verify(data, pages)
    assert not reasons and rows[0].account_type == "personal" and rows[0].holder_text_match == "no"
    data["statements"][0]["account_names"] = ["Fictional Example LLC"]
    data["statements"][0]["holder_quote"] = quote(1, "07/10 Paid to Fictional Example LLC $100.00")
    rejected(data, pages, "identity_not_account_header")


def test_whitespace_normalization_does_not_change_values():
    data, pages = fixture()
    pages[1] = pages[1].replace("Account Holder: Fictional Example LLC", "Account Holder:  Fictional\tExample  LLC")
    rows, reasons = verify(data, pages)
    assert not reasons and rows[0].holder_text_match == "yes"


def test_noncalendar_twenty_to_thirty_five_day_printed_cycle():
    data, pages = fixture(start="2026-06-18", end="2026-07-17")
    rows, reasons = verify(data, pages)
    assert not reasons and rows[0].period_start == "2026-06-18"
    assert rows[0].month == "2026-07"


@pytest.mark.parametrize("start,end", [("2026-07-01", "2026-07-19"), ("2026-06-01", "2026-07-06")])
def test_incomplete_or_overlong_cycles_not_certified(start, end):
    data, pages = fixture(start=start, end=end)
    rejected(data, pages, "incomplete_or_invalid_printed_cycle")


def test_oldest_absent_policy_remains_in_existing_rules_not_verifier():
    rows = []
    for month, days in [(7, 31), (8, 31), (9, 30)]:
        data, pages = fixture(start=f"2026-{month:02d}-01", end=f"2026-{month:02d}-{days}")
        current, reasons = verify(data, pages)
        assert not reasons
        rows.extend(current)
    decision = decide(rows, dt.date(2026, 10, 10), ["Fictional Example LLC"])
    assert decision.outcome == "PASS" and decision.detail["months_missing"] == ["2026-06"]
    assert decide(rows[:1] + rows[2:], dt.date(2026, 10, 10), ["Fictional Example LLC"]).outcome == "MISSING_ITEMS"


def combine(first, second, same_page=False):
    data, pages = first
    other, other_pages = second
    data = copy.deepcopy(data)
    pages = dict(pages)
    statement = copy.deepcopy(other["statements"][0])
    if same_page:
        pages[1] += "\n" + other_pages[1]
    else:
        pages[2] = other_pages[1]
        statement["source_pages"] = [2]
        for key in ("bank_quote", "product_quote", "holder_quote", "account_quote", "period_quote"):
            statement[key]["page"] = 2
        for key in ("summary_rows", "daily_balances"):
            for row in statement[key]:
                row["source_page"] = 2
        statement["balance_evidence"]["source_pages"] = [2]
        data["pages_read"] = [1, 2]
    data["statements"].append(statement)
    return data, pages


@pytest.mark.parametrize("same_page", [False, True])
def test_multiple_conflicting_real_accounts_retained_not_summed_or_ranked(same_page):
    data, pages = combine(fixture(), fixture(last4="5678", credits=20000, debits=19900), same_page)
    rows, reasons = verify(data, pages)
    assert not reasons and len(rows) == 2
    assert [(r.last4, r.gross_deposits) for r in rows] == [("1234", 10000), ("5678", 20000)]
    assert resolve_months(rows) == ({}, ["2026-07"])


def test_one_invalid_combined_member_makes_whole_source_uncertifiable():
    data, pages = combine(fixture(), fixture(last4="5678"))
    data["statements"][1]["daily_balances"].pop()
    rejected(data, pages, "statement_2:")


def test_same_account_overlapping_or_duplicate_period_is_ambiguous():
    data, pages = combine(fixture(), fixture())
    rejected(data, pages, "ambiguous_overlapping_account_periods")


def test_missing_printed_page_even_all_physical_pages_were_read():
    data, pages = fixture(total_pages=2)
    pages[1] += "Page 1 of 3\n"
    pages[2] += "Page 3 of 3\n"
    rejected(data, pages, "printed_pages_incomplete")


def test_printed_pagination_can_restart_for_separate_statements():
    one, one_pages = fixture()
    two, two_pages = fixture(start="2026-08-01", end="2026-08-31")
    one_pages[1] += "Page 1 of 1\n"
    two_pages[1] += "Page 1 of 1\n"
    rows, reasons = verify(*combine((one, one_pages), (two, two_pages)))
    assert not reasons and len(rows) == 2


def ledger_fixture():
    data, pages = fixture(beginning=100, credits=10000, debits=10010,
                          balances={dt.date(2026, 7, 31): 90})
    statement = data["statements"][0]
    pages[1] = pages[1].split("Daily Ending Balances")[0]
    statement.pop("balance_evidence")
    statement["daily_balances"] = []
    pages[1] += "Credit count: 2\nDebit count: 2\nDeposits and additions\n"
    lines = [("2026-07-02", 6000, "credit", "07/02 Fictional sales $6,000.00", "Deposits and additions"),
             ("2026-07-05", 4000, "credit", "07/05 Fictional sales $4,000.00", "Deposits and additions"),
             ("2026-07-01", -110, "debit", "07/01 Fictional expense -$110.00", "Withdrawals and debits"),
             ("2026-07-06", 9900, "debit", "07/06 Fictional expense $9,900.00", "Withdrawals and debits")]
    pages[1] += "\n".join(line[3] for line in lines[:2]) + "\nWithdrawals and debits\n"
    pages[1] += "\n".join(line[3] for line in lines[2:]) + "\n"
    statement["transaction_rows"] = [{"date": day, "amount": amount, "direction": side,
                                      "source_page": 1, "quote": line,
                                      "direction_quote": quote(1, heading)}
                                     for day, amount, side, line, heading in lines]
    statement["transaction_evidence"] = {"all_rows_extracted": True, "source_pages": [1],
                                          "credit_count": 2, "debit_count": 2,
                                          "credit_count_quote": quote(1, "Credit count: 2"),
                                          "debit_count_quote": quote(1, "Debit count: 2")}
    return data, pages


def test_full_ledger_printed_counts_cents_and_directions_reconstruct_eod():
    data, pages = ledger_fixture()
    rows, reasons = verify(data, pages)
    assert not reasons and rows[0].negative_days == 1
    assert rows[0].financial_reconciled and rows[0].negative_days_complete
    assert any("printed-count transaction" in note for note in rows[0].notes)


@pytest.mark.parametrize("mutate,expected", [
    (lambda s, p: s["transaction_rows"].pop(), "transaction_rows_omitted"),
    (lambda s, p: s["transaction_rows"].append(copy.deepcopy(s["transaction_rows"][0])), "transaction_not_unique_printed_row"),
    (lambda s, p: s["transaction_rows"][0].update(amount=6001), "transaction_not_unique_printed_row"),
    (lambda s, p: s["transaction_rows"][0].update(direction="debit"), "transaction_not_unique_printed_row"),
    (lambda s, p: s["transaction_evidence"].update(credit_count=3), "transaction_count_not_in_quote"),
    (lambda s, p: s["transaction_evidence"].update(credit_count=True), "invalid_printed_transaction_count"),
    (lambda s, p: s["transaction_evidence"].update(all_rows_extracted=1), "incomplete_transaction_extraction"),
    (lambda s, p: s["transaction_evidence"].pop("credit_count_quote"), "invalid_quote"),
    (lambda s, p: s["transaction_rows"][0].update(direction_quote=quote(1, "Withdrawals and debits")), "transaction_direction_not_in_quote"),
])
def test_ledger_requires_independent_unique_complete_rows_and_counts(mutate, expected):
    data, pages = ledger_fixture()
    mutate(data["statements"][0], pages)
    rejected(data, pages, expected)


def test_ledger_count_and_sum_are_independently_required():
    data, pages = ledger_fixture()
    pages[1] = pages[1].replace("$6,000.00", "$5,999.99")
    row = data["statements"][0]["transaction_rows"][0]
    row.update(amount=5999.99, quote=row["quote"].replace("$6,000.00", "$5,999.99"))
    rejected(data, pages, "transaction_sum_mismatch")


def test_ledger_direction_cannot_be_claimed_from_unrelated_heading():
    data, pages = ledger_fixture()
    pages[1] = pages[1].replace("Deposits and additions\n", "Transactions\n")
    data["statements"][0]["transaction_rows"][0].pop("direction_quote")
    data["statements"][0]["transaction_rows"][1].pop("direction_quote")
    rejected(data, pages, "transaction_not_unique_printed_row")


def test_sparse_table_can_be_independently_recovered_by_counted_ledger():
    data, pages = ledger_fixture()
    sparse = {"date": "2026-07-31", "balance": 90, "source_page": 1, "quote": "07/31 $90.00"}
    pages[1] += "Daily Ending Balances\n07/31 $90.00\n"
    statement = data["statements"][0]
    statement["daily_balances"] = [sparse]
    statement["balance_evidence"] = {"basis": "printed_daily", "all_rows_extracted": True,
                                      "source_pages": [1], "coverage_start": "2026-07-01",
                                      "coverage_end": "2026-07-31", "carry_forward_text": None,
                                      "carry_forward_page": None}
    rows, reasons = verify(data, pages)
    assert not reasons and rows[0].negative_days == 1
    pages[1] = pages[1].replace("07/31 $90.00", "07/31 $91.00")
    statement["daily_balances"][0].update(balance=91, quote="07/31 $91.00")
    rejected(data, pages, "ledger_printed_daily_conflict")


def test_complete_printed_daily_proof_does_not_depend_on_ai_ledger_claims():
    data, pages = fixture()
    data["statements"][0]["transaction_evidence"] = {"all_rows_extracted": True}
    rows, reasons = verify(data, pages)
    assert not reasons and rows[0].negative_days == 0


def test_original_account_cannot_be_hidden_by_omitting_statement():
    data, pages = combine(fixture(), fixture(last4="5678"))
    data["statements"].pop()
    rejected(data, pages, "undeclared_source_account")


def test_original_daily_table_page_cannot_be_hidden_by_source_pages():
    data, pages = fixture(total_pages=2)
    data["statements"][0]["source_pages"] = [1]
    pages[2] += "Daily Ending Balances\n07/02 ($1.00)\n"
    rejected(data, pages, "statement_source_page_omitted")


def test_one_account_cannot_use_the_other_accounts_business_holder():
    data, pages = combine(fixture(), fixture(last4="5678", holder="Fictional Alex Sample",
                                            product="Personal Checking"), same_page=True)
    statement = data["statements"][1]
    statement["holder_quote"] = copy.deepcopy(data["statements"][0]["holder_quote"])
    statement["account_names"] = ["Fictional Example LLC"]
    rejected(data, pages, "identity_account_mismatch")


def test_conflicting_original_count_cannot_be_ignored_by_model():
    data, pages = ledger_fixture()
    pages[1] = pages[1].replace("Credit count: 2", "Credit count: 2\nCredit count: 3")
    rejected(data, pages, "printed_transaction_count_conflict")


def test_identical_actual_transactions_have_distinct_source_occurrences():
    data, pages = ledger_fixture()
    statement = data["statements"][0]
    pages[1] = pages[1].replace("07/02 Fictional sales $6,000.00", "07/02 Fictional sales $5,000.00")
    pages[1] = pages[1].replace("07/05 Fictional sales $4,000.00", "07/02 Fictional sales $5,000.00")
    for row in statement["transaction_rows"][:2]:
        row.update(date="2026-07-02", amount=5000, quote="07/02 Fictional sales $5,000.00")
    rows, reasons = verify(data, pages)
    assert not reasons and rows[0].negative_days == 1
    pages[1] = pages[1].replace("07/02 Fictional sales $5,000.00\n", "", 1)
    rejected(data, pages, "transaction_not_unique_printed_row")


def test_ledger_counterparty_word_is_not_inline_direction():
    data, pages = ledger_fixture()
    pages[1] = pages[1].replace("Deposits and additions\n", "Transactions\n")
    pages[1] = pages[1].replace("Fictional sales", "Fictional Credit Union payment")
    for row in data["statements"][0]["transaction_rows"][:2]:
        row["quote"] = row["quote"].replace("Fictional sales", "Fictional Credit Union payment")
        row.pop("direction_quote")
    rejected(data, pages, "transaction_not_unique_printed_row")


def test_two_unrelated_dated_rows_are_not_a_printed_statement_period():
    data, pages = fixture()
    bogus = "07/01 $100.00 07/31 $200.00"
    pages[1] += "Transaction Details\n" + bogus + "\n"
    data["statements"][0]["period_quote"] = quote(1, bogus)
    rejected(data, pages, "period_not_printed_range")


def test_actual_account_title_substring_in_payment_line_is_not_a_holder():
    data, pages = fixture(product="Personal Checking", holder="Fictional Alex Sample")
    pages[1] += "Transaction Details\n07/10 Paid to Account Holder: Fictional Example LLC $100.00\n"
    statement = data["statements"][0]
    statement["account_names"] = ["Fictional Example LLC"]
    statement["holder_quote"] = quote(1, "Account Holder: Fictional Example LLC")
    rejected(data, pages, "identity_not_account_header")


def test_complete_component_summary_with_nonoverlapping_fees():
    data, pages = fixture()
    statement = data["statements"][0]
    pages[1] = pages[1].replace("Total withdrawals $9,900.00", "Electronic debits $9,890.00\nService fees $10.00")
    statement["summary_rows"] = [row for row in statement["summary_rows"] if row["kind"] != "total_withdrawals"]
    statement["summary_rows"] += [
        {"kind": "withdrawal_component", "label": "Electronic debits", "amount": 9890,
         "source_page": 1, "quote": "Electronic debits $9,890.00"},
        {"kind": "withdrawal_component", "label": "Service fees", "amount": 10,
         "source_page": 1, "quote": "Service fees $10.00"},
    ]
    rows, reasons = verify(data, pages)
    assert not reasons and rows[0].financial_reconciled


def test_broad_withdrawals_cannot_overlap_additional_component():
    data, pages = fixture()
    statement = data["statements"][0]
    pages[1] = pages[1].replace("Total withdrawals $9,900.00", "Withdrawals $9,890.00\nService fees $10.00")
    statement["summary_rows"] = [row for row in statement["summary_rows"] if row["kind"] != "total_withdrawals"]
    statement["summary_rows"] += [
        {"kind": "withdrawal_component", "label": "Withdrawals", "amount": 9890,
         "source_page": 1, "quote": "Withdrawals $9,890.00"},
        {"kind": "withdrawal_component", "label": "Service fees", "amount": 10,
         "source_page": 1, "quote": "Service fees $10.00"},
    ]
    rejected(data, pages, "ambiguous_summary_overlap")


def test_invalid_source_shapes_return_sanitized_codes_not_exceptions():
    for data, pages, total in [(None, {}, 0), ({}, {}, 0), ({}, {True: "secret"}, 1),
                                ({}, {1: None}, 1), ({"partial": False, "pages_read": [1], "statements": [None]}, {1: "secret"}, 1)]:
        rows, reasons = verify_source(data, pages, ["fictional"], "fictional-only.pdf", total)
        assert rows == [] and reasons and all("secret" not in item for item in reasons)
