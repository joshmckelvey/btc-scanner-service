import glob, json, os, sys, time, datetime as dt
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from scanner.service import run_scan
TODAY = dt.date(2026, 12, 2)
ok = bad = 0
for d in sorted(glob.glob(os.path.join(os.path.dirname(__file__), "..", "fixtures", "*"))):
    name = os.path.basename(d)
    exp = json.load(open(os.path.join(d, "expected.json")))
    files = [(os.path.basename(p), open(p, "rb").read()) for p in sorted(glob.glob(d + "/*.pdf"))]
    bn = "BTC Test LLC" if "soleprop" not in name else "Sunshine Test Cafe"
    t = time.time()
    r = run_scan(files, name, business_name=bn, dba="", today=TODAY)
    good = r["outcome"] == exp["expect"]
    # numeric check on deposits
    for m in r["months"]:
        tru = exp["months"].get(m["month"])
        if tru and m["gross_deposits"] is not None and abs(m["gross_deposits"] - tru["deposits"]) > 0.5:
            good = False; print("  deposit mismatch", name, m["month"], m["gross_deposits"], tru["deposits"])
    ok += good; bad += (not good)
    print(("PASS " if good else "FAIL "), f"{name:24s} want={exp['expect']:18s} got={r['outcome']:18s} {r.get('message','')[:70]} | {r['elapsed_ms']}ms rss={r['peak_rss_mb']}MB")
    if not good:
        for m in r["months"]: print("    ", m["month"], m["gross_deposits"], m["confidence"], m["negative_days"], m["negative_days_complete"], m["account_type"], m["name_match"], m["notes"])
print(f"\n{ok}/{ok+bad} cases pass")
