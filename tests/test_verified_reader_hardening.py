"""Reader-only regressions: fictional originals, real verifier, stub provider.

The three positive families intentionally fail on live svc2.6.0. Negative
controls must remain fail-closed after a reader fix. No runtime is patched,
except the external transport is forbidden and timeout duration is bounded.
"""
from __future__ import annotations

import copy
import importlib.util
from pathlib import Path
import threading
import time

import pymupdf
import pytest

from scanner import budget, verified_backup as reader
from scanner.verified_evidence import verify_source


_HELPERS_SPEC = importlib.util.spec_from_file_location(
    "_verified_reader_hardening_helpers",
    Path(__file__).with_name("test_verified_backup.py"),
)
helpers = importlib.util.module_from_spec(_HELPERS_SPEC)
_HELPERS_SPEC.loader.exec_module(helpers)

NAME = "fictional-reader.pdf"
HOLDER = ["Example LLC"]


@pytest.fixture(autouse=True)
def isolated_provider(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("real external transport forbidden")

    monkeypatch.setattr(reader.urllib.request, "urlopen", forbidden)
    for key in (
        "VISION_BUDGET_S", "VISION_TIMEOUT_S", "VISION_GROUP_PAGES",
        "VISION_MAX_CALLS", "VISION_MAX_TOKENS", "VISION_PRICE_IN",
        "VISION_PRICE_OUT", "VERIFIED_BACKUP_ENABLED",
    ):
        monkeypatch.delenv(key, raising=False)


def physical_source(count=1, fourth_header=None):
    """Close the daily table explicitly before later repeated header dates."""
    with pymupdf.open() as doc:
        for number in range(1, count + 1):
            page = doc.new_page()
            text = fourth_header if number == 4 and fourth_header else helpers.HEADER
            if number == 1:
                text += "\n" + helpers.SUMMARY + "\n" + helpers.DAILY
            text += "\nImportant information\nFictional source; regression testing only."
            page.insert_text((40, 40), text, fontsize=9)
        original = doc.tobytes()
        texts = {number: page.get_text("text", sort=True)
                 for number, page in enumerate(doc, 1)}
    return original, texts


def provider(mutate=None, seen=None):
    def call(parts):
        pages = helpers.pages_in(parts)
        if seen is not None:
            seen.append(pages)
        data = helpers.response(pages)
        if mutate is not None:
            mutate(data, pages)
        return data, 1, 1
    return call


def assert_approved(rows, notes, usage, pages, calls):
    assert len(rows) == 1, (notes, usage)
    assert rows[0].ai_verified and rows[0].financial_reconciled, (notes, usage)
    assert rows[0].negative_days_complete and not rows[0].incomplete
    assert rows[0].gross_deposits == 10000 and rows[0].last4 == "1234"
    assert not usage["partial"] and usage["reason_codes"] == [], (notes, usage)
    assert usage["pages_read"] == usage["pages_verified"] == pages
    assert usage["calls"] == calls and usage["files_verified"] == 1


def assert_review(rows, usage):
    assert not any(row.ai_verified for row in rows)
    assert not any(row.financial_reconciled for row in rows)
    assert not any(row.negative_days_complete for row in rows)
    assert usage["partial"] and usage["pages_verified"] == 0
    assert usage["files_verified"] == 0


def test_canonical_physical_source_passes_real_verifier():
    original, _ = physical_source(4)
    rows, notes, usage = reader.read_files([(NAME, original)], HOLDER, call=provider())
    assert_approved(rows, notes, usage, pages=4, calls=2)


@pytest.mark.parametrize('omit_last_balance', [False, True])
def test_summary_only_first_group_waits_for_later_balance_table(omit_last_balance):
    with pymupdf.open() as doc:
        for number in range(1, 5):
            page = doc.new_page()
            text = helpers.HEADER
            if number == 1:
                text += '\n' + helpers.SUMMARY
            if number == 4:
                text += '\n' + helpers.DAILY
            text += '\nImportant information\nFictional continuation page.'
            page.insert_text((40, 40), text, fontsize=9)
        original = doc.tobytes()
    seen = []
    def call(parts):
        pages = helpers.pages_in(parts)
        seen.append(pages)
        data = helpers.response(pages)
        fragment = data['statements'][0]
        if pages == [1, 2, 3]:
            fragment['daily_balances'] = []
            fragment['balance_evidence'] = None
        else:
            complete = helpers.statement([1])
            fragment['daily_balances'] = complete['daily_balances']
            if omit_last_balance:
                fragment['daily_balances'].pop()
            for row in fragment['daily_balances']:
                row['source_page'] = 4
            fragment['balance_evidence'] = complete['balance_evidence']
            fragment['balance_evidence']['source_pages'] = [4]
            fragment['balance_evidence']['table_heading_quote']['page'] = 4
        return data, 1, 1
    rows, notes, usage = reader.read_files([(NAME, original)], HOLDER, call=call)
    assert seen == [[1, 2, 3], [4]]
    if omit_last_balance:
        assert_review(rows, usage)
        assert any(note.endswith(':daily_rows_omitted_or_unprinted') for note in notes)
    else:
        assert_approved(rows, notes, usage, pages=4, calls=2)


def test_summary_without_later_daily_or_counted_ledger_never_certifies():
    with pymupdf.open() as doc:
        page = doc.new_page()
        page.insert_text((40, 40), helpers.HEADER + '\n' + helpers.SUMMARY, fontsize=9)
        original = doc.tobytes()
    def mutate(data, pages):
        data['statements'][0]['daily_balances'] = []
        data['statements'][0]['balance_evidence'] = None
    rows, _, usage = reader.read_files([(NAME, original)], HOLDER, call=provider(mutate))
    assert_review(rows, usage)
    assert 'source_not_verified' in usage['reason_codes']


@pytest.mark.parametrize("optional_fields", [
    {"transaction_evidence": None},
    {"transaction_rows": [], "transaction_evidence": None},
    {"transaction_rows": None, "transaction_evidence": None},
], ids=["evidence-null", "empty-rows-evidence-null", "both-null"])
def test_unused_optional_transaction_nulls_do_not_reject_complete_daily_proof(optional_fields):
    original, texts = physical_source()
    canonical = helpers.response([1])
    canonical["statements"][0].update(copy.deepcopy(optional_fields))
    # Establish that the unchanged real verifier already accepts this complete
    # daily proof. The reader's optional-JSON gate is the failing boundary.
    direct, direct_notes = verify_source(canonical, texts, HOLDER, NAME, 1)
    assert len(direct) == 1 and not direct_notes

    def mutate(data, pages):
        data["statements"][0].update(copy.deepcopy(optional_fields))

    rows, notes, usage = reader.read_files([(NAME, original)], HOLDER, call=provider(mutate))
    assert_approved(rows, notes, usage, pages=1, calls=1)


@pytest.mark.parametrize("quote_key,first_text,repeated_text", [
    ("account_quote", "Account number ****1234", "Account number: ****1234"),
    ("period_quote", "Statement period July 1, 2026 through July 31, 2026",
     "Statement period Jul 1, 2026 through Jul 31, 2026"),
], ids=["account-label-punctuation", "printed-period-month-abbreviation"])
def test_repeated_valid_header_quotation_difference_is_not_identity_conflict(
    quote_key, first_text, repeated_text,
):
    original, texts = physical_source(
        4, fourth_header=helpers.HEADER.replace(first_text, repeated_text),
    )
    # Both physically different header excerpts independently prove the same
    # structured identity. This is not an alias or fuzzy-identity test.
    for quote_page in (1, 4):
        complete = helpers.response([1, 2, 3, 4])
        for key in reader.HEADER_QUOTES:
            complete["statements"][0][key]["page"] = quote_page
        if quote_page == 4:
            complete["statements"][0][quote_key]["text"] = repeated_text
        direct, direct_notes = verify_source(complete, texts, HOLDER, NAME, 4)
        assert len(direct) == 1 and not direct_notes, direct_notes

    seen = []
    def mutate(data, pages):
        if pages == [4]:
            fragment = data["statements"][0]
            for key in reader.HEADER_QUOTES:
                fragment[key]["page"] = 4
            fragment[quote_key]["text"] = repeated_text

    rows, notes, usage = reader.read_files([(NAME, original)], HOLDER,
                                           call=provider(mutate, seen))
    assert seen == [[1, 2, 3], [4]]
    assert_approved(rows, notes, usage, pages=4, calls=2)


@pytest.mark.parametrize("supplied_pages", [[], [4]], ids=["empty-ocr-map", "only-last-page-ocr"])
def test_sparse_parent_ocr_keeps_readable_native_physical_pages(supplied_pages):
    original, texts = physical_source(4)
    supplied = {page: texts[page] for page in supplied_pages}
    rows, notes, usage = reader.read_files(
        [(NAME, original)], HOLDER, page_texts={NAME: supplied}, call=provider(),
    )
    # Missing override keys are not missing physical pages: every native page
    # was just independently extracted from the original PDF by _prepare.
    assert_approved(rows, notes, usage, pages=4, calls=2)


def test_explicit_unreadable_parent_page_stays_fail_closed():
    original, texts = physical_source(4)
    texts[4] = "[UNREADABLE]"
    rows, _, usage = reader.read_files(
        [(NAME, original)], HOLDER, page_texts={NAME: texts}, call=provider(),
    )
    assert_review(rows, usage)
    assert "source_not_verified" in usage["reason_codes"]


def test_scan_without_independent_text_stays_fail_closed():
    rows, _, usage = reader.read_files(
        [(NAME, helpers.pdf(1, blank=True))], HOLDER, call=provider(),
    )
    assert_review(rows, usage)
    assert "source_text_missing" in usage["reason_codes"]


@pytest.mark.parametrize("field,old_text,new_text", [
    ("bank", "Synthetic Bank", "Different Fictional Bank"),
    ("account_names", "Example LLC", "Different Fictional LLC"),
], ids=["different-bank", "different-holder"])
def test_actual_repeated_header_identity_conflict_stays_fail_closed(field, old_text, new_text):
    original, _ = physical_source(4, fourth_header=helpers.HEADER.replace(old_text, new_text))
    def mutate(data, pages):
        if pages == [4]:
            fragment = data["statements"][0]
            for key in reader.HEADER_QUOTES:
                fragment[key]["page"] = 4
            fragment[field] = [new_text] if field == "account_names" else new_text
            quote_key = "holder_quote" if field == "account_names" else "bank_quote"
            fragment[quote_key]["text"] = new_text

    rows, _, usage = reader.read_files([(NAME, original)], HOLDER, call=provider(mutate))
    assert_review(rows, usage)
    assert "identity_conflict" in usage["reason_codes"]


def test_matching_model_identity_cannot_hide_contradictory_late_header_quote():
    original, _ = physical_source(
        4, fourth_header=helpers.HEADER.replace("Synthetic Bank", "Different Fictional Bank"),
    )
    def mutate(data, pages):
        if pages == [4]:
            fragment = data["statements"][0]
            for key in reader.HEADER_QUOTES:
                fragment[key]["page"] = 4
            # Structured bank still claims Synthetic Bank. Its actual fourth
            # page quote disproves that claim; keeping only the first quote
            # would otherwise hide the contradiction from the pure verifier.
            fragment["bank_quote"]["text"] = "Different Fictional Bank"

    rows, _, usage = reader.read_files([(NAME, original)], HOLDER, call=provider(mutate))
    assert_review(rows, usage)
    assert "identity_conflict" in usage["reason_codes"]


def test_matching_model_product_cannot_hide_contradictory_late_product_quote():
    original, _ = physical_source(
        4, fourth_header=helpers.HEADER.replace("Business Checking", "Personal Checking"),
    )
    def mutate(data, pages):
        if pages == [4]:
            fragment = data["statements"][0]
            for key in reader.HEADER_QUOTES:
                fragment[key]["page"] = 4
            fragment["product_quote"]["text"] = "Personal Checking"
    rows, _, usage = reader.read_files([(NAME, original)], HOLDER, call=provider(mutate))
    assert_review(rows, usage)
    assert "identity_conflict" in usage["reason_codes"]


def test_nonempty_unquoted_optional_ledger_stays_fail_closed():
    original, _ = physical_source()
    def mutate(data, pages):
        data["statements"][0].update(
            transaction_rows=[{"date": "2026-07-02", "amount": 10, "direction": "credit",
                               "source_page": 1, "quote": "07/02/2026 Credit 10.00"}],
            transaction_evidence=None,
        )

    rows, _, usage = reader.read_files([(NAME, original)], HOLDER, call=provider(mutate))
    assert_review(rows, usage)
    assert "transaction_evidence_incomplete" in usage["reason_codes"]


def test_omitted_second_physical_account_stays_fail_closed():
    original, _ = physical_source(4, fourth_header=helpers.HEADER.replace("****1234", "****9876"))
    def mutate(data, pages):
        if pages == [4]:
            data["statements"] = []  # Provider read claim cannot hide the second account.

    rows, notes, usage = reader.read_files([(NAME, original)], HOLDER, call=provider(mutate))
    assert_review(rows, usage)
    assert "source_not_verified" in usage["reason_codes"]
    assert "undeclared_source_account" in notes


def test_omitted_unreadable_physical_file_demotes_good_subset():
    original, _ = physical_source()
    seen = []
    rows, _, usage = reader.read_files(
        [(NAME, original), ("fictional-unreadable.pdf", b"not a PDF")],
        HOLDER, call=provider(seen=seen),
    )
    assert len(rows) == 1 and seen == [[1]]
    assert_review(rows, usage)
    assert "file_unreadable" in usage["reason_codes"]


def test_later_partial_group_does_not_approve_previous_good_proof():
    original, _ = physical_source(4)
    def mutate(data, pages):
        if pages == [4]:
            data["partial"] = True

    rows, _, usage = reader.read_files([(NAME, original)], HOLDER, call=provider(mutate))
    assert_review(rows, usage)
    assert "partial_response" in usage["reason_codes"] and usage["calls"] == 2


def test_timed_out_live_callback_never_starts_second_group_or_file(monkeypatch):
    monkeypatch.setenv("VISION_TIMEOUT_S", "1")
    original, _ = physical_source(4)
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    seen = []
    active = peak = 0

    def blocking(parts):
        nonlocal active, peak
        seen.append(helpers.pages_in(parts))
        active += 1
        peak = max(peak, active)
        entered.set()
        try:
            release.wait(2)
            return helpers.response(helpers.pages_in(parts)), 1, 1
        finally:
            active -= 1
            finished.set()

    started = time.monotonic()
    try:
        with budget.request_budget(seconds=.25):
            rows, _, usage = reader.read_files(
                [(NAME, original), ("fictional-second.pdf", original)], HOLDER, call=blocking,
            )
        assert entered.is_set() and time.monotonic() - started < .9
        assert seen == [[1, 2, 3]] and peak == 1 and active == 1
        assert_review(rows, usage)
        assert usage["calls"] == 1 and usage["budget_exhausted"]
        assert "request_timeout" in usage["reason_codes"]
    finally:
        release.set()
        assert finished.wait(2), "fictional callback must finish before next test"
