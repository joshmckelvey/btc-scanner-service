import datetime as dt, io, os, sys, time, resource
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import pymupdf
from scanner.service import run_scan
from scanner import llm
TODAY = dt.date(2026, 12, 2)

def pdf(pages):
    doc = pymupdf.open()
    for lines in pages:
        pg = doc.new_page()
        y = 60
        for ln in lines:
            pg.insert_text((40, y), ln, fontsize=8); y += 11
            if y > 780: break
    return doc.tobytes()

def stmt(mm, deps, wds, begin=20000.0, header_each_page=False, neg=False, paren=False):
    days = [31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31][mm - 1]
    name = ["", "", "", "", "", "", "July", "August", "September", "October"][mm - 1] if mm >= 7 else "x"
    period = f"{name} 1, 2026 through {name} {days}, 2026"
    td = sum(deps); tw = sum(wds); end = begin + td - tw
    lines = ["ACME BANK", "Business Checking", "ACME ROOFING LLC", period, "ACCOUNT SUMMARY",
             f"Beginning Balance ${begin:,.2f}", f"Deposits and Credits ${td:,.2f}", f"Withdrawals and Debits ${tw:,.2f}", f"Ending Balance ${end:,.2f}", "DEPOSITS AND CREDITS"]
    for i, a in enumerate(deps): lines.append(f"{mm:02d}/{(i*2)%27+1:02d} DEPOSIT {i} {a:,.2f}")
    lines.append(f"Total Deposits and Credits ${td:,.2f}")
    lines.append("WITHDRAWALS AND DEBITS")
    for i, a in enumerate(wds): lines.append(f"{mm:02d}/{(i*2)%27+2:02d} PAYMENT {i} " + (f"({a:,.2f})" if paren else f"-{a:,.2f}"))
    lines.append(f"Total Withdrawals and Debits ${tw:,.2f}")
    pages = [lines[:25], lines[25:]] if not header_each_page else [lines[:25], [period] + lines[25:]]
    return pdf(pages)

def test_parentheses_negatives_and_repeated_headers():
    files = [(f"s{m}.pdf", stmt(m, [4000, 3000, 6000], [2000, 1000], header_each_page=True, paren=True)) for m in (7, 8, 9, 10)]
    r = run_scan(files, "a", business_name="Acme Roofing LLC", today=TODAY)
    assert r["outcome"] in ("PASS", "REVIEW"), r
    assert all(abs(m["gross_deposits"] - 13000) < 0.01 for m in r["months"]), r["months"]
    assert len(r["months"]) == 4

def test_duplicate_file_same_month_not_double_counted():
    f = stmt(7, [8000, 8000], [1000])
    files = [("a.pdf", f), ("b.pdf", f), ("c.pdf", stmt(8, [8000, 8000], [1000])), ("d.pdf", stmt(9, [8000, 8000], [1000])), ("e.pdf", stmt(10, [8000, 8000], [1000]))]
    r = run_scan(files, "a", business_name="Acme Roofing LLC", today=TODAY)
    assert r["avg_monthly_deposits"] == 16000.0

def test_big_file_memory_and_time():
    pages = []
    for p in range(80):
        pages.append([f"{7:02d}/{(i%28)+1:02d} ACH CREDIT SOMETHING {i} {100+i}.00" for i in range(60)])
    t = time.time(); r = run_scan([("big.pdf", pdf(pages))], "big", business_name="x", today=TODAY)
    assert time.time() - t < 20 and r["status"] == "REVIEW"
    assert r["peak_rss_mb"] < 300

def test_llm_fallback_with_mock(monkeypatch):
    monkeypatch.setenv("LLM_API_KEY", "x")
    def fake(text):
        return {"statements": [{"period_start": f"2026-{m:02d}-01", "period_end": f"2026-{m:02d}-28", "account_type": "business", "holder": "Acme Roofing LLC",
                                "beginning_balance": 100, "ending_balance": 200, "total_deposits": 9000, "total_withdrawals": 8900, "negative_balance_days": 0} for m in (7, 8, 9, 10)]}
    monkeypatch.setattr(llm, "_call", fake)
    import functools
    monkeypatch.setattr(llm, "extract", functools.partial(llm.extract, call=fake))
    junk = pdf([["Some odd bank layout with no recognisable totals", "07/03 something 123.45"]])
    r = run_scan([("odd.pdf", junk)], "l", business_name="Acme Roofing LLC", today=TODAY)
    assert len(r["months"]) >= 4 and r["avg_monthly_deposits"] == 9000.0
    # LLM can never create a PASS on its own without complete negative-day coverage
    assert r["outcome"] == "REVIEW"
