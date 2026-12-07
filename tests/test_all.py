import datetime as dt, glob, json, os, sys
import pytest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from scanner.rules import required_months, name_match, decide, MonthResult
from scanner.service import run_scan
HERE = os.path.dirname(__file__)
LIVE = "/workspace/btc-scanner-livetest-1202"
TODAY = dt.date(2026, 12, 2)

def test_window_rolls_on_the_6th():
    assert required_months(dt.date(2026, 12, 2)) == ["2026-07", "2026-08", "2026-09", "2026-10"]
    assert required_months(dt.date(2026, 12, 5)) == ["2026-07", "2026-08", "2026-09", "2026-10"]
    assert required_months(dt.date(2026, 12, 6)) == ["2026-08", "2026-09", "2026-10", "2026-11"]
    assert required_months(dt.date(2026, 12, 31)) == ["2026-08", "2026-09", "2026-10", "2026-11"]
    assert required_months(dt.date(2027, 1, 2)) == ["2026-08", "2026-09", "2026-10", "2026-11"]
    assert required_months(dt.date(2027, 1, 6)) == ["2026-09", "2026-10", "2026-11", "2026-12"]
    assert required_months(dt.date(2027, 3, 1)) == ["2026-10", "2026-11", "2026-12", "2027-01"]

def test_name_match():
    assert name_match(["BTC Test LLC"], "BTC TEST LLC 100 MAIN ST") == "yes"
    assert name_match(["Sunshine Test Cafe"], "JANE Q TESTER DBA SUNSHINE TEST CAFE") == "yes"
    assert name_match(["Acme Roofing Inc"], "JANE Q TESTER") == "no"

def mr(m, g, **k):
    d = dict(confidence=0.95, negative_days=0, negative_days_complete=True, account_type="business", holder_text_match="yes")
    d.update(k); return MonthResult(month=m, gross_deposits=g, **d)

def test_boundaries():
    mk = lambda vals, **k: [mr(f"2026-{7+i:02d}", v, **k) for i, v in enumerate(vals)]
    assert decide(mk([5000] * 4), TODAY, ["x"]).outcome == "PASS"            # exactly $5K avg passes
    assert decide(mk([4999.99] * 4), TODAY, ["x"]).outcome == "DNQ_LOW_REV"
    assert decide(mk([6000] * 4, negative_days=2), TODAY, ["x"]).outcome == "PASS"   # 8 total
    assert decide(mk([6000] * 4, negative_days=3), TODAY, ["x"]).outcome == "PASS"  # average below 10
    ms = mk([6000] * 4); ms[0].negative_days = 10; ms[1].negative_days = 0; ms[2].negative_days = 0; ms[3].negative_days = 0
    assert decide(ms, TODAY, ["x"]).outcome == "PASS"  # average 2.5
    ms[0].negative_days = 11
    assert decide(ms, TODAY, ["x"]).outcome == "PASS"  # average 2.75
    assert decide(mk([6000] * 4, negative_days=15), TODAY, ["x"]).outcome == "PASS"
    assert decide(mk([6000] * 4, negative_days=16), TODAY, ["x"]).outcome == "DNQ_NEG_DAYS"
    assert decide(mk([8000] * 3), TODAY, ["x"]).outcome == "MISSING_ITEMS"  # newest missing is NOT optional
    d = decide(mk([8000] * 4)[1:], TODAY, ["x"]); assert d.outcome == "PASS" and "oldest" in d.message.lower()
    assert decide(mk([8000] * 2), TODAY, ["x"]).outcome == "MISSING_ITEMS"
    # deposit sources are never questioned: a huge one-off still counts as revenue
    assert decide(mk([40000, 0, 0, 0]), TODAY, ["x"]).outcome == "PASS"
    assert decide(mk([6000] * 4, negative_days_complete=False), TODAY, ["x"]).outcome == "REVIEW"
    assert decide([], TODAY, ["x"], any_statement_found=False).outcome == "REVIEW"
    low_conf = mk([8000] * 4, confidence=0.4)
    assert decide(low_conf, TODAY, ["x"]).outcome == "REVIEW"  # uncertain reads must not claim absent documents

def _cases():
    out = []
    for d in sorted(glob.glob(os.path.join(HERE, "..", "fixtures", "*"))):
        out.append((os.path.basename(d), d))
    return out

@pytest.mark.parametrize("name,d", _cases())
def test_fixture(name, d):
    exp = json.load(open(os.path.join(d, "expected.json")))
    files = [(os.path.basename(p), open(p, "rb").read()) for p in sorted(glob.glob(d + "/*.pdf"))]
    r = run_scan(files, name, business_name="Sunshine Test Cafe" if "soleprop" in name else "BTC Test LLC", today=TODAY)
    assert r["outcome"] == exp["expect"], r["message"]
    for m in r["months"]:
        t = exp["months"].get(m["month"])
        if t and m["gross_deposits"] is not None:
            assert abs(m["gross_deposits"] - t["deposits"]) < 0.5

LIVECASES = [("pass", "PASS"), ("realstyle", "PASS"), ("dnq", "DNQ_PERSONAL_BANK"), ("low", "DNQ_LOW_REV"), ("neg", "DNQ_NEG_DAYS")]

@pytest.mark.skipif(not os.path.isdir(LIVE), reason="live test pdfs not present")
@pytest.mark.parametrize("sub,want", LIVECASES)
def test_site_test_packs(sub, want):
    files = [(os.path.basename(p), open(p, "rb").read()) for p in sorted(glob.glob(f"{LIVE}/{sub}/stmt_*.pdf"))]
    r = run_scan(files, sub, business_name="BTC Test LLC", owner_name="BTC Test", today=TODAY)
    assert r["outcome"] == want, (r["message"], [(m["month"], m["gross_deposits"], m["confidence"], m["account_type"]) for m in r["months"]])

@pytest.mark.skipif(not os.path.isdir(LIVE), reason="live test pdfs not present")
def test_site_combined_and_missing():
    r = run_scan([("c.pdf", open(f"{LIVE}/comb/combined_4mo.pdf", "rb").read())], "c", business_name="BTC Test LLC", today=TODAY)
    assert r["outcome"] == "PASS" and len(r["months"]) == 4
    files = [(os.path.basename(p), open(p, "rb").read()) for p in sorted(glob.glob(f"{LIVE}/pass/stmt_*.pdf"))[1:]]
    assert run_scan(files, "m", business_name="BTC Test LLC", today=TODAY)["outcome"] == "PASS"       # 3 of 4 is fine
    assert run_scan(files[:2], "m", business_name="BTC Test LLC", today=TODAY)["outcome"] == "MISSING_ITEMS"

def test_garbage_and_edge_files():
    r = run_scan([("x.pdf", b"not a pdf")], "g", business_name="BTC Test LLC", today=TODAY); assert r["status"] == "REVIEW"
    r = run_scan([], "g", business_name="BTC Test LLC", today=TODAY); assert r["status"] == "REVIEW"
    import pymupdf
    doc = pymupdf.open(); pg = doc.new_page(); pg.insert_text((72, 72), "Grocery list: eggs milk bread"); data = doc.tobytes()
    r = run_scan([("list.pdf", data)], "g", business_name="BTC Test LLC", today=TODAY); assert r["status"] == "REVIEW"
    doc = pymupdf.open(); doc.new_page(); data = doc.tobytes()   # blank page like a scan with no OCR
    r = run_scan([("blank.pdf", data)], "g", business_name="BTC Test LLC", today=TODAY); assert r["status"] == "REVIEW"
    enc = pymupdf.open(); enc.new_page(); data = enc.tobytes(encryption=pymupdf.PDF_ENCRYPT_AES_256, owner_pw="o", user_pw="u")
    r = run_scan([("enc.pdf", data)], "g", business_name="BTC Test LLC", today=TODAY); assert r["status"] == "REVIEW"

def test_never_raises():
    r = run_scan([("a.pdf", b"%PDF-1.4\n" + b"\x00" * 50)], "g", business_name="x", today=TODAY); assert r["status"] == "REVIEW"


def test_fnbo_summary_and_hyphen_dates():
    """First National Bank of Omaha prints Total Electronic Deposits and MM-DD dates."""
    from scanner.extract import summary_deposits, parse_transactions, parse_summary_balances, bank_name, negative_days
    import datetime as dt
    text = """
ACME TRUCKING LLC
Write us at: First National Bank of Omaha
Visit us at: fnbo.com
Free Business Checking
Account Summary
Beginning Balance                                      $687.27
4 Credit(s) This Period                                    $4,917.57
101 Debit(s) This Period                                   $5,500.33
Ending Balance                                         $104.51
Deposit Activity
ELECTRONIC
07-06       BUSINESS MOBILE DEPOSIT                                                                                     $958.71
07-13       BUSINESS MOBILE DEPOSIT                                                                                        $1,493.17
07-20       BUSINESS MOBILE DEPOSIT                                                                                        $1,240.69
07-27       BUSINESS MOBILE DEPOSIT                                                                                        $1,225.00
                                                                      Total Electronic Deposits                                     $4,917.57
Withdrawal Activity
ELECTRONIC
07-01        P & D MARKET                                                                            $15.74
07-31        OTHER WITHDRAWAL                                                                        $5484.59
"""
    assert summary_deposits(text) == 4917.57
    b, e = parse_summary_balances(text)
    assert b == 687.27 and e == 104.51
    start, end = dt.date(2026,7,1), dt.date(2026,7,31)
    txns = parse_transactions(text, start, end, b)
    credits = [t for t in txns if t[1] > 0]
    debits = [t for t in txns if t[1] < 0]
    assert abs(sum(t[1] for t in credits) - 4917.57) < 0.01
    assert len(credits) == 4
    assert len(debits) == 2
    nd, complete = negative_days(txns, None, b, start, end, e)
    assert complete is True
    assert nd == 0
    assert "First National Bank of Omaha" in bank_name(text)


def test_rebuilt_neg_days_incomplete_when_balances_do_not_tie():
    from scanner.extract import parse_transactions, negative_days
    import datetime as dt
    text = """
Deposit Activity
07-01       DEPOSIT $100.00
Withdrawal Activity
07-02        PAYMENT $50.00
"""
    start, end = dt.date(2026,7,1), dt.date(2026,7,31)
    txns = parse_transactions(text, start, end, 200.0)
    nd, complete = negative_days(txns, None, 200.0, start, end, 10.00)
    assert complete is False
