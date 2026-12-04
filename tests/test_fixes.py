"""Reading, job-store, and memory fixes. No network, no webhooks, no real applications."""
import datetime as dt
import glob
import os
import subprocess
import sys
import time
import urllib.request

import pymupdf
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from scanner.extract import analyze_statement, read_pdf_pages, Statement
from scanner.service import run_scan, OCR
from scanner import vision

ROOT = os.path.join(os.path.dirname(__file__), "..")
TODAY = dt.date(2026, 12, 2)


def _pdf(lines, fontsize=9):
    doc = pymupdf.open()
    pg = doc.new_page()
    y = 56
    for ln in lines:
        if y > 760:
            pg = doc.new_page()
            y = 56
        pg.insert_text((40, y), ln, fontsize=fontsize)
        y += 12
    data = doc.tobytes()
    doc.close()
    return data


def _image_pdf(lines):
    """A scanned page: the only thing in the PDF is a picture of the text."""
    src = pymupdf.open()
    pg = src.new_page()
    y = 72
    for ln in lines:
        pg.insert_text((72, y), ln, fontsize=12)
        y += 18
    out = pymupdf.open()
    pix = src[0].get_pixmap(dpi=150, colorspace=pymupdf.csGRAY, alpha=False)
    try:
        page = out.new_page(width=src[0].rect.width, height=src[0].rect.height)
        page.insert_image(page.rect, pixmap=pix)
    finally:
        pix = None
    data = out.tobytes()
    src.close()
    out.close()
    return data


def _block_urlopen(monkeypatch):
    def boom(*_a, **_k):
        raise AssertionError("test tried to call the network")
    monkeypatch.setattr(urllib.request, "urlopen", boom)


def test_months_come_from_statement_dates_not_filenames():
    files = []
    for p in sorted(glob.glob(os.path.join(ROOT, "fixtures", "pass_chase", "*.pdf"))):
        files.append(("not-a-month-" + os.path.basename(p) + ".bin.pdf", open(p, "rb").read()))
    r = run_scan(files, "names", business_name="BTC Test LLC", today=TODAY)
    assert r["outcome"] == "PASS", r["message"]
    assert r["months_found"] == ["2026-07", "2026-08", "2026-09", "2026-10"]
    for m in r["months"]:
        assert "purchase" not in (m["bank"] or "").lower()
        assert "BANK" in (m["bank"] or "").upper()


def test_gross_deposits_are_not_net_of_expenses():
    """A 'net deposits' line is deposits minus withdrawals. The rule uses gross."""
    months = []
    for mm, name, days in ((7, "July", 31), (8, "August", 31), (9, "September", 30), (10, "October", 31)):
        end = 1000 + 6000 - 1500
        lines = [
            "ACME BANK", "Business Checking", "ACME ROOFING LLC",
            f"{name} 1, 2026 through {name} {days}, 2026",
            "Account Number: 000000482174613",
            "Beginning Balance $1,000.00",
            "Deposits and Additions $6,000.00",
            "Total Withdrawals $1,500.00",
            f"Ending Balance ${end:,.2f}",
            "Net deposits $4,500.00",
            "Total Deposits and Additions $6,000.00",
            f"{mm:02d}/02 CUSTOMER PAYMENT 6,000.00",
            f"{mm:02d}/03 RENT -1,500.00",
            "DAILY ENDING BALANCE",
            f"{mm:02d}/02 {1000 + 6000:,.2f}",
            f"{mm:02d}/03 {end:,.2f}",
        ]
        months.append((f"net-{mm}.pdf", _pdf(lines)))
    r = run_scan(months, "net", business_name="ACME ROOFING LLC", today=TODAY)
    assert r["outcome"] == "PASS", r["message"]
    assert r["avg_monthly_deposits"] == 6000.0
    assert all(m["gross_deposits"] == 6000.0 for m in r["months"])


def test_multi_account_statement_uses_one_gross_per_month():
    multi = [
        "ACME BANK", "Business Checking", "ACME ROOFING LLC",
        "July 1, 2026 through July 31, 2026",
        "Account Number: 1111222233334444",
        "Beginning Balance $2,000.00",
        "Deposits and Additions $12,000.00",
        "Total Withdrawals $3,000.00",
        "Ending Balance $11,000.00",
        "Total Deposits and Additions $12,000.00",
        "DEPOSITS AND ADDITIONS",
        "07/05 CUSTOMER PAYMENT 12,000.00",
        "WITHDRAWALS",
        "07/06 RENT -3,000.00",
        "DAILY ENDING BALANCE",
        "07/05 14,000.00",
        "07/06 11,000.00",
        "Account Number: 5555666677778888",
        "Savings",
        "Beginning Balance $500.00",
        "Deposits and Additions $400.00",
        "Total Withdrawals $0.00",
        "Ending Balance $900.00",
        "Total Deposits $400.00",
        "DEPOSITS",
        "07/10 TRANSFER 400.00",
        "DAILY ENDING BALANCE",
        "07/10 900.00",
    ]
    files = [("pack.pdf", _pdf(multi))]
    for mm, name, days, dep in ((8, "August", 31, 8000), (9, "September", 30, 9000), (10, "October", 31, 7000)):
        end = 1000 + dep - 500
        files.append((f"m{mm}.pdf", _pdf([
            "ACME BANK", "Business Checking", "ACME ROOFING LLC",
            f"{name} 1, 2026 through {name} {days}, 2026",
            "Account Number: 1111222233334444",
            "Beginning Balance $1,000.00",
            f"Deposits and Additions ${dep:,.2f}",
            "Total Withdrawals $500.00",
            f"Ending Balance ${end:,.2f}",
            f"Total Deposits and Additions ${dep:,.2f}",
            f"{mm:02d}/02 CUSTOMER PAYMENT {dep:,.2f}",
            f"{mm:02d}/03 RENT -500.00",
            "DAILY ENDING BALANCE",
            f"{mm:02d}/02 {1000 + dep:,.2f}",
            f"{mm:02d}/03 {end:,.2f}",
        ])))
    r = run_scan(files, "multi", business_name="ACME ROOFING LLC", today=TODAY)
    july = [m for m in r["months"] if m["month"] == "2026-07"]
    assert len(july) == 1
    assert july[0]["gross_deposits"] == 12000.0
    assert july[0]["account_last4"] == "4444"
    assert any("not added" in n for n in july[0]["notes"])
    assert r["avg_monthly_deposits"] == 9000.0
    assert r["outcome"] == "PASS", r["message"]


def test_unverified_negative_days_are_unknown_and_review_not_fail():
    files = []
    for mm, name, days in ((7, "July", 31), (8, "August", 31), (9, "September", 30), (10, "October", 31)):
        # Printed gross ties to the summary, but the lines and daily balances are not there to count.
        files.append((f"u{mm}.pdf", _pdf([
            "ACME BANK", "Business Checking", "ACME ROOFING LLC",
            f"{name} 1, 2026 through {name} {days}, 2026",
            "Account Number: 9999000011112222",
            "Beginning Balance $5,000.00",
            "Deposits and Additions $8,000.00",
            "Total Withdrawals $1,000.00",
            "Ending Balance $12,000.00",
            "Total Deposits and Additions $8,000.00",
            f"{mm:02d}/02 CUSTOMER PAYMENT 100.00",
        ])))
    r = run_scan(files, "unk", business_name="ACME ROOFING LLC", today=TODAY)
    assert r["status"] == "REVIEW"
    assert r["outcome"] == "REVIEW"
    assert r["outcome"] != "DNQ_NEG_DAYS"
    assert r["negative_days_total"] is None
    assert r["negative_days_complete"] is False
    assert all(m["negative_days"] is None for m in r["months"])
    assert r["avg_monthly_deposits"] == 8000.0


def test_direct_negative_days_helper_does_not_invent_zero():
    st = Statement("x", dt.date(2026, 7, 1), dt.date(2026, 7, 31), "no balances here")
    row = analyze_statement(st, [])
    assert row.negative_days is None
    assert row.negative_days_complete is False


@pytest.mark.skipif(OCR is None, reason="tesseract is not installed")
def test_scanned_pdf_is_ocrd_even_when_ai_reader_is_on(monkeypatch):
    _block_urlopen(monkeypatch)
    monkeypatch.setenv("VISION_ENABLED", "1")
    monkeypatch.setenv("VISION_API_KEY", "test-key-not-real")

    def boom(*_a, **_k):
        raise AssertionError("AI reader was called for a scan OCR already reconciled")
    monkeypatch.setattr(vision, "read_files", boom)
    lines = [
        "EXAMPLE BANK", "Business Checking", "ACME ROOFING LLC",
        "July 1, 2026 through July 31, 2026",
        "Account Number: 0000001234",
        "Beginning Balance $1,000.00",
        "Deposits and Additions $12,400.00",
        "Total Withdrawals $1,200.00",
        "Ending Balance $12,200.00",
        "Total Deposits and Additions $12,400.00",
        "07/03 DEPOSIT 12,400.00",
        "07/04 PAYMENT -1,200.00",
        "DAILY ENDING BALANCE",
        "07/03 13,400.00",
        "07/04 12,200.00",
    ]
    blob = _image_pdf(lines)
    # the picture has no text layer
    doc = pymupdf.open(stream=blob, filetype="pdf")
    assert len(doc[0].get_text("text").strip()) < 60
    doc.close()
    r = run_scan([("totally_not_july.pdf", blob)], "scan", business_name="ACME ROOFING LLC", today=TODAY)
    assert r["ocr_available"] is True
    assert not any("OCR is off" in n for n in r["file_notes"])
    july = [m for m in r["months"] if m["month"] == "2026-07"]
    assert len(july) == 1
    assert july[0]["gross_deposits"] == 12400.0
    assert any("read by OCR" in n for n in july[0]["notes"])


def test_image_pdf_says_ocr_is_off_only_when_ocr_is_missing():
    blob = _image_pdf(["this page is a picture"])
    _pages, notes = read_pdf_pages("pic.pdf", blob, [5], ocr_fn=None)
    assert any("OCR is off" in n for n in notes)


def test_ai_reader_keeps_successful_page_groups(monkeypatch):
    _block_urlopen(monkeypatch)
    calls = {"n": 0}

    def fake(parts):
        calls["n"] += 1
        text = "\n".join(p.get("text", "") for p in parts if p.get("type") == "text")
        if "page 5" in text and "page 8" in text:
            raise TimeoutError("timed out")
        july = "JULY-BLOCK" in text
        dep = 8000 if july else 9000
        start = "2026-07-01" if july else "2026-08-01"
        end = "2026-07-31" if july else "2026-08-31"
        ending = 1000 + dep - 500
        return ({"statements": [{
            "period_start": start, "period_end": end, "bank": "Example Bank",
            "account_names": ["ACME ROOFING LLC"], "account_type": "business", "last4": "1234",
            "beginning_balance": 1000, "ending_balance": ending,
            "printed_total_deposits": dep, "printed_total_withdrawals": 500,
            "credit_amounts": [dep], "debit_amounts": [500],
            "daily_ending_balances": [],
        }]}, 12, 12)

    doc = pymupdf.open()
    for i in range(8):
        pg = doc.new_page()
        label = "JULY-BLOCK" if i < 4 else "AUGUST-BLOCK"
        pg.insert_text((72, 72), f"{label} page {i + 1} filler text so this is not a scan " * 3)
    data = doc.tobytes()
    doc.close()
    monkeypatch.setenv("VISION_PAGE_GROUP", "4")
    monkeypatch.setenv("VISION_RETRIES", "2")
    monkeypatch.setenv("VISION_MAX_CALLS", "12")
    months, notes, usage = vision.read_files([("pack.pdf", data)], ["ACME ROOFING LLC"], call=fake)
    # A failed 4-page group is split, so August can come back from both halves. Collapse keeps one row.
    from scanner.extract import collapse_months
    collapsed = collapse_months(months)
    assert sorted(m.month for m in collapsed) == ["2026-07", "2026-08"], ([(m.month, m.gross_deposits) for m in months], notes)
    assert {m.gross_deposits for m in collapsed} == {8000, 9000}
    assert all(m.deposits_reconciled for m in collapsed)
    assert calls["n"] <= 12
    assert usage["calls"] == calls["n"]
    # the timed-out group was split and both halves succeeded, so nothing was thrown away
    assert not any("timed out" in n for n in notes)


def test_ai_reader_timeout_keeps_the_group_that_worked(monkeypatch):
    _block_urlopen(monkeypatch)

    def fake(parts):
        text = "\n".join(p.get("text", "") for p in parts if p.get("type") == "text")
        if "AUGUST-BLOCK" in text:
            raise TimeoutError("timed out")
        return ({"statements": [{
            "period_start": "2026-07-01", "period_end": "2026-07-31", "bank": "Example Bank",
            "account_names": ["ACME ROOFING LLC"], "account_type": "business", "last4": "1234",
            "beginning_balance": 1000, "ending_balance": 8500,
            "printed_total_deposits": 8000, "printed_total_withdrawals": 500,
            "credit_amounts": [8000], "debit_amounts": [500],
        }]}, 5, 5)

    doc = pymupdf.open()
    for i in range(8):
        pg = doc.new_page()
        label = "JULY-BLOCK" if i < 4 else "AUGUST-BLOCK"
        pg.insert_text((72, 72), f"{label} filler " * 8)
    data = doc.tobytes()
    doc.close()
    monkeypatch.setenv("VISION_PAGE_GROUP", "4")
    monkeypatch.setenv("VISION_RETRIES", "1")
    monkeypatch.setenv("VISION_MAX_CALLS", "20")
    months, notes, _usage = vision.read_files([("pack.pdf", data)], ["ACME"], call=fake)
    assert [m.month for m in months] == ["2026-07"]
    assert any("timed out" in n for n in notes)


def test_strong_file_is_not_sent_to_the_ai_reader(monkeypatch):
    _block_urlopen(monkeypatch)
    monkeypatch.setenv("VISION_ENABLED", "1")
    monkeypatch.setenv("VISION_API_KEY", "test-key-not-real")
    seen = []

    def fake(files, names, call=None):
        seen.append([n for n, _b in files])
        return [], ["weak.pdf p1-1: AI reader timed out"], None

    monkeypatch.setattr(vision, "read_files", fake)
    chase = sorted(glob.glob(os.path.join(ROOT, "fixtures", "pass_chase", "stmt_1_07.pdf")))[0]
    junk = _pdf(["Grocery list eggs milk bread " * 4])
    r = run_scan([("whatever.pdf", open(chase, "rb").read()), ("weak.pdf", junk)], "mix",
                 business_name="BTC Test LLC", today=TODAY)
    assert seen == [["weak.pdf"]]
    assert any(m["month"] == "2026-07" and m["gross_deposits"] for m in r["months"])
    assert any("timed out" in n for n in r["file_notes"])


def test_jobs_survive_restart_and_running_jobs_are_not_expired(tmp_path, monkeypatch):
    _block_urlopen(monkeypatch)
    db = tmp_path / "jobs.sqlite"
    monkeypatch.setenv("SCAN_JOBS_DB", str(db))
    monkeypatch.setenv("SCANNER_API_KEY", "test-key")
    from scanner import jobs, api
    from fastapi.testclient import TestClient

    jobs.reopen(str(db))
    with TestClient(api.app) as client:
        missing = client.get("/scan/does-not-exist", headers={"x-api-key": "test-key"})
        assert missing.status_code == 404

        jobs.create("job-running", "app-42", True)
        running = client.get("/scan/job-running", headers={"x-api-key": "test-key"})
        assert running.status_code == 202
        assert running.json()["state"] == "running"

        # A long batch used to delete queued jobs once they were an hour old.
        old = time.time() - 99999
        with jobs._lock:
            jobs._c().execute("UPDATE jobs SET created_at=?, updated_at=? WHERE id=?", (old, old, "job-running"))
            jobs._c().commit()
        jobs.gc(3600)
        assert jobs.get("job-running")["state"] == "running"
        assert client.get("/scan/job-running", headers={"x-api-key": "test-key"}).status_code == 202

        # A restart cannot re-read the PDF. It must still return a result, not 404.
        jobs.reopen(str(db))
        n = jobs.recover_interrupted("svc-test")
        assert n == 1
        saved = client.get("/scan/job-running", headers={"x-api-key": "test-key"})
        assert saved.status_code == 200
        body = saved.json()
        assert body["state"] == "done"
        assert body["result"]["outcome"] == "REVIEW"
        assert body["result"]["status"] == "REVIEW"
        assert body["result"]["application_id"] == "app-42"
        assert body["result"]["job_id"] == "job-running"

        # Reopen again, the way a new process would, and the verdict is still there.
        jobs.reopen(str(db))
        again = client.get("/scan/job-running", headers={"x-api-key": "test-key"})
        assert again.status_code == 200
        assert again.json()["result"]["outcome"] == "REVIEW"


def test_finished_job_is_written_before_the_pdf_is_deleted(tmp_path, monkeypatch):
    _block_urlopen(monkeypatch)
    db = tmp_path / "jobs.sqlite"
    monkeypatch.setenv("SCAN_JOBS_DB", str(db))
    monkeypatch.setenv("SCANNER_API_KEY", "test-key")
    from scanner import jobs, api
    import anyio

    jobs.reopen(str(db))
    tmp = tmp_path / "upload"
    tmp.mkdir()
    path = tmp / "a.pdf"
    path.write_bytes(_pdf(["not a bank statement at all " * 5]))
    jobs.create("job-done", "app-7", True)

    async def go():
        await api._job("job-done", [("a.pdf", str(path))], str(tmp), ("app-7", "BTC Test LLC", "", "", TODAY, True), "")

    anyio.run(go)
    assert not tmp.exists()
    got = jobs.get("job-done")
    assert got["state"] == "done"
    assert got["result"]["job_id"] == "job-done"
    assert got["result"]["application_id"] == "app-7"
    assert got["result"]["status"] in ("PASS", "FAIL", "REVIEW")
    jobs.reopen(str(db))
    assert jobs.get("job-done")["result"]["job_id"] == "job-done"


def test_sync_endpoint_reads_a_pack_without_calling_out(tmp_path, monkeypatch):
    _block_urlopen(monkeypatch)
    monkeypatch.setenv("SCAN_JOBS_DB", str(tmp_path / "jobs.sqlite"))
    monkeypatch.setenv("SCANNER_API_KEY", "test-key")
    from scanner import api
    from fastapi.testclient import TestClient
    chase = sorted(glob.glob(os.path.join(ROOT, "fixtures", "pass_chase", "*.pdf")))
    files = [("files", (f"renamed-{i}.pdf", open(p, "rb").read(), "application/pdf")) for i, p in enumerate(chase)]
    with TestClient(api.app) as client:
        res = client.post(
            "/scan/sync",
            headers={"x-api-key": "test-key"},
            data={"application_id": "fixture-pack", "business_name": "BTC Test LLC", "today": "2026-12-02", "is_test": "true"},
            files=files,
        )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["outcome"] == "PASS"
    assert body["months_found"] == ["2026-07", "2026-08", "2026-09", "2026-10"]
    assert body["is_test"] is True


def test_response_shape_website_fields_still_present():
    files = [(os.path.basename(p), open(p, "rb").read()) for p in sorted(glob.glob(os.path.join(ROOT, "fixtures", "pass_chase", "*.pdf")))]
    r = run_scan(files, "shape", business_name="BTC Test LLC", today=TODAY)
    for key in ("status", "outcome", "message", "avg_monthly_deposits", "months_found", "months_missing",
                "negative_days_total", "account_type", "dba_check", "months", "required_months"):
        assert key in r
    assert r["negative_days_total"] == 0
    row = r["months"][0]
    for key in ("month", "gross_deposits", "negative_days", "negative_days_complete", "account_type", "confidence"):
        assert key in row


def test_peak_rss_across_a_stream_of_packs():
    """Several packs back to back, including a scanned PDF, must stay well under the 512 MB instance."""
    script = r"""
import gc, glob, os, sys
sys.path.insert(0, sys.argv[1])
os.chdir(sys.argv[1])
import datetime as dt
import pymupdf
from scanner.service import run_scan
TODAY = dt.date(2026, 12, 2)
for _ in range(2):
    for d in sorted(glob.glob("fixtures/*")):
        files = [(os.path.basename(p), open(p, "rb").read()) for p in sorted(glob.glob(d + "/*.pdf"))]
        run_scan(files, "m", business_name="BTC Test LLC", today=TODAY)
        del files
        gc.collect()
src = pymupdf.open()
for i in range(8):
    pg = src.new_page()
    pg.insert_text((72, 72), "EXAMPLE BANK\nBusiness Checking\nJuly 1, 2026 through July 31, 2026\nDeposits and Additions $1000.00\n" + ("line " * 30), fontsize=11)
out = pymupdf.open()
for i in range(src.page_count):
    pix = src[i].get_pixmap(dpi=120, colorspace=pymupdf.csGRAY, alpha=False)
    pg = out.new_page(width=src[i].rect.width, height=src[i].rect.height)
    pg.insert_image(pg.rect, pixmap=pix)
    pix = None
data = out.tobytes()
src.close(); out.close()
run_scan([("scan.pdf", data)], "img", business_name="ACME", today=TODAY)
hwm = None
for line in open("/proc/self/status"):
    if line.startswith("VmHWM:"):
        hwm = int(line.split()[1]) / 1024
print(f"{hwm:.1f}")
"""
    proc = subprocess.run([sys.executable, "-c", script, ROOT], cwd=ROOT, capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr[-2000:]
    peak = float(proc.stdout.strip().splitlines()[-1])
    # 512 MB Render starter. This stream measured about 84 MB after the fix.
    # The old code reached about 204 MB just by holding 12 color page images, so
    # the ceiling is low enough to catch that and still far under the instance.
    assert peak < 160, f"peak RSS {peak:.0f} MB"
