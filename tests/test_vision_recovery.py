"""Vision recovery tests: generated in-memory PDFs and mocked calls only."""
import copy
import datetime as dt
import json
import re
import threading
import time
import urllib.error
from collections import Counter
from unittest.mock import patch

import pymupdf
import pytest

from scanner import budget, vision


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def blocked(*args, **kwargs):
        raise AssertionError("real network forbidden in synthetic tests")
    monkeypatch.setattr(vision.urllib.request, "urlopen", blocked)
    for name in ("VISION_BUDGET_S", "VISION_TIMEOUT_S", "VISION_PARALLEL", "VISION_GROUP_PAGES", "VISION_MAX_CALLS", "VISION_MAX_TOKENS"):
        monkeypatch.delenv(name, raising=False)


def pdf(pages):
    with pymupdf.open() as doc:
        for number in range(1, pages + 1):
            page = doc.new_page()
            page.insert_text((40, 60), "SYNTHETIC BANK -- Business Checking -- Example LLC")
            page.insert_text((40, 80), "Statement period July 1, 2026 through July 31, 2026")
            page.insert_text((40, 100), f"Synthetic statement page {number}; never an applicant document.")
        return doc.tobytes()


def pages_in(parts):
    return [int(number) for part in parts if part["type"] == "text"
            for number in re.findall(r"--- actual source page (\d+)", part["text"])]


def row(kind, amount, page=1, label=None):
    return {"kind": kind, "label": label or kind, "amount": amount, "source_page": page}


def statement(pages, deposits=10000, balance_days=None, last4="1234"):
    p = pages[0]
    if balance_days is None:
        balance_days = range(1, 32)
    return {"period_start": "2026-07-01", "period_end": "2026-07-31", "bank": "Synthetic Bank",
            "account_names": ["Example LLC"], "account_type": "business", "last4": last4,
            "source_pages": pages,
            "summary_rows": [row("beginning_balance", 100, p), row("ending_balance", 200, p),
                             row("total_deposits", deposits, p), row("total_withdrawals", deposits - 100, p)],
            "daily_balances": [{"date": f"2026-07-{day:02d}", "balance": 200, "source_page": p} for day in balance_days],
            "balance_evidence": {"basis": "printed_daily", "all_rows_extracted": True, "source_pages": [p],
                                 "coverage_start": "2026-07-01", "coverage_end": "2026-07-31", "carry_forward_text": None}}


def response(pages, **kwargs):
    return {"pages_read": pages, "partial": False, "statements": [statement(pages, **kwargs)]}


def to_month(data):
    return vision._to_months(data, ["Example LLC"], "synthetic.pdf")[0]


def test_small_groups_keep_context_dedupe_period_summary_and_usage(monkeypatch):
    requests = []
    def fake(parts):
        pages = pages_in(parts)
        requests.append((pages, parts[0]["text"]))
        return response(pages), 10, 5
    monkeypatch.setattr(vision, "_call", fake)  # no default-binding network gotcha
    months, notes, usage = vision.read_files([("synthetic.pdf", pdf(8))], ["Example LLC"])
    assert [r[0] for r in requests] == [[1, 2, 3], [4, 5, 6], [7, 8]]
    assert all("identity only" in context for _, context in requests)
    assert len(months) == 1 and months[0].gross_deposits == 10000
    assert months[0].financial_reconciled is True
    assert months[0].negative_days == 0 and months[0].negative_days_complete
    assert months[0].source_file == "synthetic.pdf" and months[0].period_start == "2026-07-01"
    assert usage["calls"] == 3 and usage["input_tokens"] == 30 and usage["output_tokens"] == 15
    assert not usage["partial"] and usage["files"][0]["missing_pages"] == []
    assert set(("model", "cost_usd", "raw", "files")) <= set(usage)
    assert all("model_json" in r and "file" in r for r in usage["raw"])
    assert not notes


@pytest.mark.parametrize("error", [TimeoutError(), urllib.error.HTTPError("https://redacted", 429, "", {}, None),
                                   urllib.error.HTTPError("https://redacted", 503, "", {}, None),
                                   urllib.error.URLError(TimeoutError())])
def test_only_transient_failed_group_retried_once(error):
    calls = Counter()
    def fake(parts):
        pages = tuple(pages_in(parts))
        calls[pages] += 1
        if pages == (4, 5, 6) and calls[pages] == 1:
            raise error
        return response(list(pages)), 10, 5
    months, _, usage = vision.read_files([("synthetic.pdf", pdf(9))], [], call=fake)
    assert calls == {(1, 2, 3): 1, (4, 5, 6): 2, (7, 8, 9): 1}
    assert usage["calls"] == 4 and not usage["partial"]
    assert len(months) == 1 and months[0].financial_reconciled


@pytest.mark.parametrize("error", [ValueError("secret should not appear"), urllib.error.HTTPError("https://secret", 400, "secret", {}, None)])
def test_permanent_error_not_retried_and_success_is_retained(error):
    calls = Counter()
    def fake(parts):
        pages = tuple(pages_in(parts))
        calls[pages] += 1
        if pages == (4, 5, 6):
            raise error
        return response(list(pages)), 10, 5
    months, notes, usage = vision.read_files([("synthetic.pdf", pdf(6))], [], call=fake)
    assert calls == {(1, 2, 3): 1, (4, 5, 6): 1}
    assert months[0].gross_deposits == 10000 and months[0].financial_reconciled is False
    assert months[0].confidence < 0.9 and not months[0].negative_days_complete
    assert usage["partial"] and usage["files"][0]["missing_pages"] == [4, 5, 6]
    assert "secret" not in str(notes)


def test_timeout_twice_does_not_restart_pack():
    calls = Counter()
    def fake(parts):
        pages = tuple(pages_in(parts))
        calls[pages] += 1
        if pages == (4, 5, 6):
            raise TimeoutError()
        return response(list(pages)), 1, 1
    months, _, usage = vision.read_files([("synthetic.pdf", pdf(9))], [], call=fake)
    assert calls == {(1, 2, 3): 1, (4, 5, 6): 2, (7, 8, 9): 1}
    assert len(months) == 1 and months[0].gross_deposits == 10000
    assert not months[0].negative_days_complete and usage["partial"]


def test_daily_balance_fragments_merge_by_exact_date_not_claimed_count():
    first = response([1, 2, 3], balance_days=range(1, 17))
    second = response([4, 5, 6], balance_days=range(16, 32))
    for data in (first, second):
        data["statements"][0]["negative_balance_days"] = 0
        for item in data["statements"][0]["daily_balances"]:
            if item["date"] in ("2026-07-03", "2026-07-04", "2026-07-16"):
                item["balance"] = -20
    merged = vision._merge_groups([([1, 2, 3], first), ([4, 5, 6], second)], False)
    month = vision._to_months({"statements": merged}, [], "synthetic.pdf")[0]
    assert month.negative_days == 3 and month.negative_days_complete
    assert month.gross_deposits == 10000


def test_sparse_or_missing_daily_evidence_is_unknown_not_zero():
    month = to_month(response([1], balance_days=[1, 31]))
    assert month.negative_days == 0 and not month.negative_days_complete
    data = response([1], balance_days=[])
    data["statements"][0]["negative_balance_days"] = 0
    data["statements"][0]["negative_basis"] = "printed_daily"
    month = to_month(data)
    assert month.negative_days is None and not month.negative_days_complete


@pytest.mark.parametrize("claim", [True, False, -1, 32, 0.5, float("nan"), float("inf"), "0"])
def test_invalid_negative_day_integer_is_never_complete(claim):
    data = response([1])
    data["statements"][0]["negative_balance_days"] = claim
    month = to_month(data)
    assert not month.negative_days_complete and month.financial_reconciled is False
    assert "invalid claimed negative-day count" in month.notes


@pytest.mark.parametrize("amount", [True, False, float("nan"), float("inf"), -float("inf"), "10000", -100, 10 ** 500])
def test_invalid_financial_values_rejected(amount):
    data = response([1])
    data["statements"][0]["summary_rows"][2]["amount"] = amount
    month = to_month(data)
    assert month.gross_deposits is None and not month.financial_reconciled
    assert month.confidence == 0 and not month.negative_days_complete


def test_unkeyed_transaction_arrays_cannot_create_or_double_partial_total():
    def fake(parts):
        pages = pages_in(parts)
        data = response(pages, balance_days=[])
        s = data["statements"][0]
        s["summary_rows"] = []
        s["credit_amounts"], s["debit_amounts"] = [8000, 2000], [9900]
        s["beginning_balance"], s["ending_balance"] = 100, 200
        return data, 1, 1
    months, _, _ = vision.read_files([("synthetic.pdf", pdf(6))], [], call=fake)
    assert len(months) == 1 and months[0].gross_deposits is None
    assert months[0].negative_days is None and not months[0].negative_days_complete


def test_printed_summary_components_deduped_and_arithmetic_in_code():
    data = response([1])
    rows = data["statements"][0]["summary_rows"]
    rows.pop(2)
    rows += [row("deposit_component", 8000, label="Electronic credits"),
             row("deposit_component", 2000, label="Other deposits"),
             row("deposit_component", 8000, label="Electronic credits")]
    month = to_month(data)
    assert month.gross_deposits == 10000 and month.financial_reconciled
    assert month.negative_days_complete


def test_overall_total_not_added_to_components_or_transaction_subtotal():
    data = response([1])
    data["statements"][0]["summary_rows"] += [row("deposit_component", 10000, label="Electronic credits")]
    assert to_month(data).gross_deposits == 10000


def test_conflicting_page_totals_are_not_summed_into_month_total():
    merged = vision._merge_groups([([1], response([1], deposits=5000)), ([2], response([2], deposits=6000))], False)
    month = vision._to_months({"statements": merged}, [], "synthetic.pdf")[0]
    assert month.gross_deposits in (None, 5000)
    assert month.gross_deposits != 11000 and not month.financial_reconciled
    assert not month.negative_days_complete


def test_accounts_same_period_are_not_combined():
    data = response([1])
    data["statements"].append(statement([1], deposits=5000, last4="5678"))
    months = vision._to_months(data, [], "synthetic.pdf")
    assert len(months) == 2 and sorted(m.gross_deposits for m in months) == [5000, 10000]


@pytest.mark.parametrize("mutation", ["partial", "missing_page", "missing_provenance", "wrong_source_page", "no_balance_evidence", "incomplete_table", "wrong_end_balance"])
def test_incomplete_or_untrustworthy_evidence_never_verified(mutation):
    data = response([1, 2])
    s = data["statements"][0]
    if mutation == "partial":
        data["partial"] = True
    elif mutation == "missing_page":
        data["pages_read"] = [1]
    elif mutation == "missing_provenance":
        del s["source_pages"]
    elif mutation == "wrong_source_page":
        s["daily_balances"][0]["source_page"] = 3
    elif mutation == "no_balance_evidence":
        del s["balance_evidence"]
    elif mutation == "incomplete_table":
        s["balance_evidence"]["all_rows_extracted"] = False
    elif mutation == "wrong_end_balance":
        s["daily_balances"][-1]["balance"] = 201
    merged = vision._merge_groups([([1, 2], data)], False)
    month = vision._to_months({"statements": merged}, [], "synthetic.pdf")[0]
    assert not month.negative_days_complete


def test_legacy_claimed_integer_is_not_evidence():
    data = {"statements": [{"period_start": "2026-07-01", "period_end": "2026-07-31",
                           "beginning_balance": 100, "ending_balance": 200,
                           "printed_total_deposits": 10000, "printed_total_withdrawals": 9900,
                           "negative_balance_days": 0, "negative_basis": "printed_daily"}]}
    month = to_month(data)
    assert month.gross_deposits == 10000 and month.confidence < 0.9
    assert month.financial_reconciled is False and month.negative_days is None
    assert not month.negative_days_complete


def test_over_40_pages_explicitly_partial_not_promoted(monkeypatch):
    monkeypatch.setenv("VISION_MAX_CALLS", "48")
    def fake(parts):
        return response(pages_in(parts)), 1, 1
    months, notes, usage = vision.read_files([("synthetic.pdf", pdf(45))], [], call=fake)
    assert usage["files"][0]["pages_total"] == 45
    assert len(usage["files"][0]["pages_prepared"]) == 40 and usage["partial"]
    assert len(months) == 1 and not months[0].financial_reconciled and not months[0].negative_days_complete
    assert any("40/45" in n and "incomplete" in n for n in notes)


def test_call_cap_marks_unread_groups_partial(monkeypatch):
    monkeypatch.setenv("VISION_MAX_CALLS", "2")
    def fake(parts):
        return response(pages_in(parts)), 1, 1
    months, _, usage = vision.read_files([("synthetic.pdf", pdf(9))], [], call=fake)
    assert usage["calls"] == 2 and usage["partial"] and usage["budget_exhausted"]
    assert usage["files"][0]["missing_pages"] == [7, 8, 9]
    assert not months[0].negative_days_complete and not months[0].financial_reconciled


def test_request_deadline_inherited_in_worker_and_no_retry_after_exhaustion(monkeypatch):
    calls = []
    def fake(parts):
        calls.append(budget.remaining())
        time.sleep(0.035)
        raise TimeoutError()
    with budget.request_budget(seconds=0.025):
        _, _, usage = vision.read_files([("synthetic.pdf", pdf(6))], [], call=fake)
    time.sleep(0.04)  # allow bounded synthetic worker to finish, no leaked work
    assert len(calls) <= 1 and all(0 < value <= 0.025 for value in calls)
    assert usage["partial"] and usage["budget_exhausted"]


def test_already_exhausted_parent_budget_does_not_call_reader():
    def fake(parts):
        raise AssertionError("must not call after native OCR used the budget")
    with budget.request_budget(seconds=0):
        months, notes, usage = vision.read_files([("synthetic.pdf", pdf(2))], [], call=fake)
    assert not months and usage["calls"] == 0 and usage["partial"]


def test_config_caps_nonfinite_and_extreme_values():
    with patch.dict("os.environ", {"VISION_PARALLEL": "999", "VISION_TIMEOUT_S": "55", "VISION_BUDGET_S": "999"}):
        assert vision._bounded_env("VISION_PARALLEL", 1, 1, 4) == 4
        assert vision._bounded_env("VISION_TIMEOUT_S", 25, 1, 40) == 40
        assert vision._bounded_env("VISION_BUDGET_S", 100, 1, 120) == 120
    with patch.dict("os.environ", {"VISION_PARALLEL": "nan"}):
        assert vision._bounded_env("VISION_PARALLEL", 1, 1, 4) == 1


def test_bounded_configured_concurrency(monkeypatch):
    monkeypatch.setenv("VISION_PARALLEL", "2")
    lock = threading.Lock()
    active = peak = 0
    def fake(parts):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        time.sleep(0.01)
        with lock:
            active -= 1
        return response(pages_in(parts)), 1, 1
    _, _, usage = vision.read_files([("synthetic.pdf", pdf(12))], [], call=fake)
    assert peak == 1 and usage["calls"] == 4


def test_call_timeout_cap_and_model_config_with_mock_urlopen(monkeypatch):
    monkeypatch.setenv("VISION_API_KEY", "synthetic-test-key")
    monkeypatch.setenv("VISION_TIMEOUT_S", "55")
    monkeypatch.setenv("VISION_MODEL", "externally-configured-model")
    seen = {}
    class FakeResponse:
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False
        def read(self):
            return json.dumps({"choices": [{"message": {"content": json.dumps(response([1]))}, "finish_reason": "stop"}],
                               "usage": {"prompt_tokens": 12, "completion_tokens": 6}}).encode()
    def fake_urlopen(req, timeout):
        seen["timeout"] = timeout
        seen["model"] = json.loads(req.data)["model"]
        return FakeResponse()
    monkeypatch.setattr(vision.urllib.request, "urlopen", fake_urlopen)
    with budget.request_budget(seconds=0.5):
        data, inputs, outputs = vision._call([])
    assert 0 < seen["timeout"] <= 0.5 and seen["model"] == "externally-configured-model"
    assert inputs == 12 and outputs == 6 and data["partial"] is False


def test_prompt_business_identity_not_transaction_payee_and_no_huge_payload():
    assert "Do NOT list every transaction" in vision.PROMPT
    assert "account-holder/DBA block" in vision.PROMPT
    assert "Ignore transaction counterparties" in vision.PROMPT
    assert "A business payee does not make a personal account business" in vision.PROMPT
    assert "credit_amounts" not in vision.PROMPT


def test_negative_day_confidence_requires_reconciliation():
    data = response([1])
    data["statements"][0]["summary_rows"][3]["amount"] = 9000
    month = to_month(data)
    assert month.negative_days == 0 and not month.negative_days_complete
    assert month.confidence == 0.6 and not month.financial_reconciled


def test_duplicate_daily_balance_conflict_requires_review():
    data = response([1])
    data["statements"][0]["daily_balances"].append({"date": "2026-07-02", "balance": -100, "source_page": 1})
    month = to_month(data)
    assert month.negative_days is None and not month.negative_days_complete
    assert not month.financial_reconciled


def test_no_unprinted_zero_total():
    data = response([1])
    data["statements"][0]["summary_rows"] = [row("beginning_balance", 100), row("ending_balance", 100)]
    month = to_month(data)
    assert month.gross_deposits is None and not month.financial_reconciled


@pytest.mark.parametrize("malformed", [None, 1, "bad", {}, [None], [{"date": "2026-07-01"}]])
def test_malformed_balance_evidence_pages_never_crash_or_verify(malformed):
    data = response([1])
    data["statements"][0]["balance_evidence"]["source_pages"] = malformed
    month = to_month(data)
    assert not month.negative_days_complete


def test_empty_or_invalid_model_statement_shape_marks_file_partial():
    def fake(parts):
        return {"pages_read": pages_in(parts), "partial": False, "statements": "invalid"}, 1, 1
    months, _, usage = vision.read_files([("synthetic.pdf", pdf(1))], [], call=fake)
    assert not months and usage["partial"] and usage["files"][0]["missing_pages"] == [1]


def test_sparse_balances_require_printed_carry_forward_text_and_end_tie():
    data = response([1], balance_days=[1, 4, 7, 31])
    s = data["statements"][0]
    s["daily_balances"][1]["balance"] = -20
    s["balance_evidence"]["carry_forward_text"] = "Balances remain unchanged on dates not listed."
    month = to_month(data)
    assert month.negative_days == 3 and month.negative_days_complete
    s["balance_evidence"]["carry_forward_text"] = "Daily balances table"
    month = to_month(data)
    assert month.negative_days == 1 and not month.negative_days_complete


def test_scan_header_image_is_identity_context_not_extra_actual_page(monkeypatch):
    def fake_source(name, data, notes, remaining, deadline):
        return vision._Source(name, 4, [vision._Page(n, [
            {"type": "text", "text": f"--- actual source page {n} (image) ---"},
            {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,SYNTHETIC"}}]) for n in range(1, 5)])
    requests = []
    def fake(parts):
        requests.append(parts)
        return response(pages_in(parts)), 1, 1
    monkeypatch.setattr(vision, "_pages_for_pdf", fake_source)
    vision.read_files([("synthetic.pdf", b"%PDF-synthetic")], [], call=fake)
    assert pages_in(requests[1]) == [4]
    assert len([p for p in requests[1] if p["type"] == "image_url"]) == 2
    assert any("IDENTITY ONLY" in p.get("text", "") for p in requests[1])


def test_output_length_finish_reason_must_mark_partial(monkeypatch):
    monkeypatch.setenv("VISION_API_KEY", "synthetic-test-key")
    class FakeResponse:
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False
        def read(self):
            return json.dumps({"choices": [{"message": {"content": json.dumps(response([1]))}, "finish_reason": "length"}], "usage": {}}).encode()
    monkeypatch.setattr(vision.urllib.request, "urlopen", lambda *args, **kwargs: FakeResponse())
    data, _, _ = vision._call([])
    assert data["partial"] is True
    assert not to_month(data).negative_days_complete


def test_same_last4_different_banks_do_not_combine():
    data = response([1])
    other = statement([1], deposits=5000)
    other["bank"] = "Second Synthetic Bank"
    data["statements"].append(other)
    months = vision._to_months(data, [], "synthetic.pdf")
    assert len(months) == 2 and sorted(m.gross_deposits for m in months) == [5000, 10000]


def test_header_missing_account_identity_cannot_be_financially_verified():
    data = response([1])
    data["statements"][0]["last4"] = ""
    data["statements"][0]["account_names"] = []
    month = to_month(data)
    assert not month.financial_reconciled and not month.negative_days_complete


def test_three_14_to_18_page_files_are_small_groups_not_one_giant_call():
    calls = []
    def fake(parts):
        pages = pages_in(parts)
        calls.append(pages)
        return response(pages), 1, 1
    months, _, usage = vision.read_files([(f"synthetic-{n}.pdf", pdf(n)) for n in (14, 16, 18)], [], call=fake)
    assert len(months) == 3 and all(m.gross_deposits == 10000 for m in months)
    assert len(calls) == 17 and all(1 <= len(pages) <= 3 for pages in calls)
    assert usage["calls"] == 17 and not usage["partial"]
    assert [meta["pages_total"] for meta in usage["files"]] == [14, 16, 18]
