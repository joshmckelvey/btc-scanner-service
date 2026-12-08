"""Synthetic complete scanner entrypoints. No network, originals, OCR or providers."""
import datetime as dt
from dataclasses import replace

import pytest
from scanner import extract, llm, service, vision
from test_native_cover_summary import NAME, fixture, change, positioned

TODAY = dt.date(2024, 8, 8)


def setup(monkeypatch, groups, limited=False):
    files, lookup, calls = [], {}, []
    for i, pages in enumerate(groups):
        name = f"invented-cover-{i}.pdf"
        for page in pages:
            page.file = name
        lookup[name] = pages
        files.append((name, b"%PDF-" + str(i).encode()))
    def reader(name, data, budget, ocr):
        return lookup[name], [f"{name}: reader timeout (test budget)"] if limited else []
    def forbidden(*args, **kwargs):
        calls.append(True)
        raise AssertionError("Terminal cover format must never call optional reader")
    monkeypatch.setattr(extract, "read_pdf_pages", reader)
    monkeypatch.setattr(llm, "enabled", lambda: True)
    monkeypatch.setattr(vision, "enabled", lambda: True)
    monkeypatch.setattr(llm, "extract", forbidden)
    monkeypatch.setattr(vision, "read_files", forbidden)
    monkeypatch.setattr(service, "OCR", forbidden)
    return files, calls


def scan(monkeypatch, groups, limited=False):
    files, calls = setup(monkeypatch, groups, limited)
    result = service.run_scan(files, business_name=NAME, today=TODAY, test=True)
    assert calls == []
    return result


def test_four_full_files_verify_once_per_source_not_product_as_bank(monkeypatch):
    result = scan(monkeypatch, [fixture(month=m) for m in (4, 5, 6, 7)])
    assert result["status"] == "PASS" and result["next_screen"] == "pass"
    assert len(result["months"]) == 4
    assert result["avg_monthly_deposits"] == 10000
    assert result["negative_days_total"] == 0 and result["negative_days_complete"]
    assert all(r["bank"] == "samplebank.example" and r["native_periods_complete"] for r in result["months"])
    assert all(r["financial_reconciled"] and r["activity_verified"] for r in result["months"])


def test_true_printed_cycle_does_not_invent_last_calendar_date_or_bridge_account(monkeypatch):
    july = fixture(month=7, last=30)
    august_other = fixture(month=8, start=dt.date(2024, 7, 31), account="XXXXXX6666")
    files, calls = setup(monkeypatch, [fixture(month=5), fixture(month=6), july, august_other])
    result = service.run_scan(files, business_name=NAME, today=dt.date(2024, 9, 8), test=True)
    assert calls == [] and result["status"] == "PASS"
    row = next(r for r in result["months"] if r["month"] == "2024-07")
    assert row["period_end"] == "2024-07-30"
    assert row["negative_days_complete"] and row["negative_days"] == 0
    assert row["account_last4"] != next(r for r in result["months"] if r["month"] == "2024-08")["account_last4"]


@pytest.mark.parametrize("damage", ["missing_page", "duplicate_page", "page_order", "credit_count", "daily_cent", "second_account", "malformed_month", "oldest_damage", "ocr"])
def test_damaged_supplied_file_is_terminal_review_not_ai_or_oldest_waiver(monkeypatch, damage):
    bad = fixture(month=4 if damage == "oldest_damage" else 7)
    if damage in ("missing_page", "oldest_damage"):
        del bad[1]
    elif damage == "duplicate_page":
        bad.append(bad[-1])
    elif damage == "page_order":
        bad[1], bad[2] = bad[2], bad[1]
    elif damage == "credit_count":
        change(bad, "3 Credit(s)", "4 Credit(s)")
    elif damage == "daily_cent":
        change(bad, "07/02/2024 $600.00", "07/02/2024 $600.01")
    elif damage == "second_account":
        change(bad, "EVERYDAY BUSINESS - XXXXXX9173", "OTHER BUSINESS - XXXXXX9999", page=3)
    elif damage == "malformed_month":
        for p in bad:
            p.text = p.layout = p.layout.replace("Statement Ending 07/31/2024", "Statement Ending 99/99/9999")
    elif damage == "ocr":
        bad[1].ocr = True
    others = [fixture(month=m) for m in (4, 5, 6, 7) if m != (4 if damage == "oldest_damage" else 7)]
    result = scan(monkeypatch, others + [bad])
    assert result["status"] == "REVIEW" and result["next_screen"] == "review"
    assert result["native_reader_incomplete"]
    rows = [r for r in result["months"] if r["source_file"] == "invented-cover-3.pdf"]
    assert rows and all(not r["native_periods_complete"] for r in rows)


def test_resource_truncation_cannot_emit_full_native_proof(monkeypatch):
    result = scan(monkeypatch, [fixture(month=m) for m in (4, 5, 6, 7)], limited=True)
    assert result["status"] == "REVIEW" and result["native_reader_incomplete"]
    assert all(not r["native_periods_complete"] and not r["negative_days_complete"] for r in result["months"])


def test_single_valid_statement_is_missing_months_not_manual_review(monkeypatch):
    result = scan(monkeypatch, [fixture(month=7)])
    assert result["next_screen"] == "missing_months"
    assert result["months_missing"] == ["2024-04", "2024-05", "2024-06"]
    assert result["months"][0]["native_periods_complete"]


@pytest.mark.parametrize("kind", ["negative", "low_revenue"])
def test_genuine_business_rule_failures_are_not_hidden_as_review(monkeypatch, kind):
    groups = [fixture(month=m, **({"negative": True} if kind == "negative" else {"credit": 400000})) for m in (4, 5, 6, 7)]
    result = scan(monkeypatch, groups)
    assert result["status"] == "FAIL"
    assert result["outcome"] == ("DNQ_NEG_DAYS" if kind == "negative" else "DNQ_LOW_REV")
