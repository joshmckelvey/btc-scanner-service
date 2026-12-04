"""Generate fictitious statements in several real-bank-like layouts. Writes fixtures/<case>/*.pdf + expected.json"""
import calendar, json, os, random, sys
from reportlab.lib.pagesizes import letter
from reportlab.pdfgen import canvas

ROOT = os.path.join(os.path.dirname(__file__), "..", "fixtures")
MONTHS = [7, 8, 9, 10]
MN = {7: "July", 8: "August", 9: "September", 10: "October", 11: "November"}

def make_txns(rnd, mm, dep_total, wd_ratio, ndep, nwd, begin, force_neg_days=0):
    days = calendar.monthrange(2026, mm)[1]
    def split(total, n):
        cuts = sorted(rnd.uniform(0, 1) for _ in range(n - 1))
        return [b - a for a, b in zip([0] + cuts, cuts + [1])]
    deps = [(rnd.randint(1, days), round(dep_total * p, 2), rnd.choice(["Deposit", "Card Processing Deposit SQUARE INC", "Remote Online Deposit", "ACH Credit CUSTOMER PAYMENT", "Wire Transfer In"])) for p in split(dep_total, ndep)]
    wds = [(rnd.randint(1, days), -round(dep_total * wd_ratio * p, 2), rnd.choice(["ACH Debit PAYROLL SERVICES", "Card Purchase SUPPLY DEPOT", "Recurring Payment INSURANCE CO", "Online Payment UTILITY", "ACH Debit RENT PAYMENT", "Card Purchase FUEL"])) for p in split(dep_total, nwd)]
    if force_neg_days:
        # one big debit early, deposits late so balance stays negative on many days
        big = begin + 600
        wds.append((1, -round(big, 2), "ACH Debit LOAN PAYMENT"))
        deps = [(max(d, force_neg_days + 3), a, s) for d, a, s in deps]
    tx = sorted(deps + wds, key=lambda t: (t[0], 0 if t[1] > 0 else 1) if not force_neg_days else (t[0], 1 if t[1] > 0 else 0))
    rows, bal = [], begin
    for d, a, s in tx:
        bal = round(bal + a, 2)
        rows.append((d, s, a, bal))
    return rows, days

def money(v):
    return f"{v:,.2f}"

def render(path, style, mm, rows, begin, days, bank, acct_lines, product, holder_lines):
    c = canvas.Canvas(path, pagesize=letter); W, H = letter
    end = rows[-1][3] if rows else begin
    td = sum(a for _, _, a, _ in rows if a > 0); tw = -sum(a for _, _, a, _ in rows if a < 0)
    period = {"chase": f"{MN[mm]} 1, 2026 through {MN[mm]} {days}, 2026",
              "bofa": f"for {MN[mm]} 1, 2026 to {MN[mm]} {days}, 2026",
              "wells": f"{mm:02d}/01/2026 - {mm:02d}/{days:02d}/2026",
              "cu": f"Statement Period: {mm:02d}/01/2026 to {mm:02d}/{days:02d}/2026"}[style]
    state = {"y": H - 50, "pg": 1}
    def line(txt, x=40, bold=False, size=9, right=None):
        if state["y"] < 60:
            c.showPage(); state["pg"] += 1; state["y"] = H - 50
            c.setFont("Helvetica", 8); c.drawString(40, state["y"], f"{bank}   {period}   page {state['pg']}"); state["y"] -= 20
        c.setFont("Helvetica-Bold" if bold else "Helvetica", size)
        c.drawString(x, state["y"], txt)
        if right is not None: c.drawRightString(W - 40, state["y"], right)
        state["y"] -= 12
    line(bank, bold=True, size=15); line(product, size=10)
    for h in holder_lines: line(h)
    for a in acct_lines: line(a)
    line(period); state["y"] -= 8
    eod = {}
    for d, _, _, b in rows: eod[d] = b
    def daily_lines(pairs_per_line):
        cur = []
        for d in sorted(eod):
            cur.append(f"{mm:02d}/{d:02d}   {money(eod[d])}")
            if len(cur) == pairs_per_line:
                line("      ".join(cur)); cur = []
        if cur: line("      ".join(cur))
    if style == "chase":
        line("CHECKING SUMMARY", bold=True)
        line("Beginning Balance", right=f"${money(begin)}"); line("Deposits and Additions", right=f"${money(td)}")
        line("ATM & Debit Card Withdrawals / Electronic Withdrawals", right=f"-${money(tw)}"); line("Ending Balance", right=f"${money(end)}")
        state["y"] -= 8; line("TRANSACTION DETAIL", bold=True)
        line("DEPOSITS AND ADDITIONS", bold=True)
        for d, s, a, _ in rows:
            if a > 0: line(f"{mm:02d}/{d:02d}   {s}", right=money(a))
        line("Total Deposits and Additions", bold=True, right=f"${money(td)}")
        line("ATM & DEBIT CARD WITHDRAWALS / ELECTRONIC WITHDRAWALS", bold=True)
        for d, s, a, _ in rows:
            if a < 0: line(f"{mm:02d}/{d:02d}   {s}", right=f"-{money(-a)}")
        line("Total Withdrawals", bold=True, right=f"${money(tw)}")
        state["y"] -= 6; line("DAILY ENDING BALANCE", bold=True); daily_lines(2)
    elif style == "bofa":
        line("Account summary", bold=True)
        line("Beginning balance on " + f"{MN[mm]} 1, 2026", right=f"${money(begin)}")
        line("Deposits and other credits", right=f"${money(td)}"); line("Withdrawals and other debits", right=f"-${money(tw)}")
        line(f"Ending balance on {MN[mm]} {days}, 2026", right=f"${money(end)}")
        state["y"] -= 8; line("Deposits and other credits", bold=True)
        for d, s, a, _ in rows:
            if a > 0: line(f"{mm:02d}/{d:02d}/26   {s}", right=money(a))
        line("Total deposits and other credits", bold=True, right=f"${money(td)}")
        line("Withdrawals and other debits", bold=True)
        for d, s, a, _ in rows:
            if a < 0: line(f"{mm:02d}/{d:02d}/26   {s}", right=f"-{money(-a)}")
        line("Total withdrawals and other debits", bold=True, right=f"-${money(tw)}")
        state["y"] -= 6; line("Daily ledger balances", bold=True); daily_lines(3)
    elif style == "wells":
        line("Activity summary", bold=True)
        line("Beginning balance on " + f"{mm}/1", right=f"${money(begin)}")
        line("Deposits/Credits", right=f"{money(td)}"); line("Withdrawals/Debits", right=f"-{money(tw)}")
        line(f"Ending balance on {mm}/{days}", right=f"${money(end)}")
        state["y"] -= 8; line("Transaction history", bold=True)
        line("Date     Description                                         Deposits/Credits    Withdrawals/Debits")
        for d, s, a, _ in rows: line(f"{mm}/{d}     {s}", right=(money(a) if a > 0 else f"-{money(-a)}"))
        state["y"] -= 6; line("Daily ending balance", bold=True); daily_lines(3)
    else:  # credit union: running balance on every line, no printed deposit total
        line("Account activity", bold=True)
        line("Beginning balance", right=f"${money(begin)}")
        for d, s, a, b in rows:
            line(f"{mm:02d}/{d:02d}   {s}", right=f"{money(a) if a>0 else '-'+money(-a)}      {money(b)}")
        line("Ending balance", right=f"${money(end)}")
    c.showPage(); c.save()
    return td, end, sum(1 for b in eod.values() if b < 0)

def build_case(name, style, kind, seed=1, months=MONTHS, bank="FIRST HARBOR BUSINESS BANK", product="Business Complete Banking",
               holders=("BTC TEST LLC", "100 MAIN ST", "MIAMI FL 33101"), dep=(19800, 21400, 17600, 23100), begin=31250.40,
               wd=0.86, force_neg=0, pick=None, combine=False, expect=None, ndep=(15, 19), nwd=(16, 22)):
    rnd = random.Random(seed)
    d = os.path.join(ROOT, name); os.makedirs(d, exist_ok=True)
    for f in os.listdir(d): os.remove(os.path.join(d, f))
    meta = {"months": {}}
    bal = begin
    paths = []
    for i, mm in enumerate(months):
        rows, days = make_txns(rnd, mm, dep[i], wd, rnd.randint(*ndep), rnd.randint(*nwd), bal, force_neg)
        p = os.path.join(d, f"stmt_{i+1}_{mm:02d}.pdf")
        td, end, neg = render(p, style, mm, rows, bal, days, bank, ["Account Number: 000000482174613"], product, list(holders))
        meta["months"][f"2026-{mm:02d}"] = {"deposits": round(td, 2), "neg_days": neg}
        bal = end; paths.append(p)
    if pick is not None:
        for i, p in enumerate(paths):
            if i not in pick: os.remove(p)
        paths = [p for i, p in enumerate(paths) if i in pick]
    if combine:
        import subprocess
        out = os.path.join(d, "combined.pdf")
        subprocess.run(["pdfunite"] + paths + [out], check=True)
        for p in paths: os.remove(p)
    meta["expect"] = expect
    json.dump(meta, open(os.path.join(d, "expected.json"), "w"), indent=1)

def main():
    biz = dict(bank="FIRST HARBOR BUSINESS BANK", product="Business Complete Banking")
    build_case("pass_chase", "chase", "pass", 1, expect="PASS", **biz)
    build_case("pass_bofa", "bofa", "pass", 2, expect="PASS", dep=(18200, 24000, 21000, 19500), bank="BANK OF EXAMPLE", product="Business Advantage Fundamentals")
    build_case("pass_wells", "wells", "pass", 3, expect="PASS", dep=(15500, 16800, 17900, 15200), bank="WELLS EXAMPLE BANK", product="Business Choice Checking", ndep=(10, 14), nwd=(10, 14))
    build_case("pass_cu", "cu", "pass", 4, expect="PASS", dep=(12100, 9800, 14300, 11200), bank="EXAMPLE FEDERAL CREDIT UNION", product="Business Checking Account", ndep=(8, 12), nwd=(9, 13))
    build_case("pass_combined", "chase", "pass", 5, expect="PASS", combine=True, **biz)
    build_case("pass_3months", "chase", "missing_middle", 6, expect="MISSING_ITEMS", pick=[0, 2, 3], **biz)
    build_case("missing_2months", "chase", "pass", 7, expect="MISSING_ITEMS", pick=[1, 3], **biz)
    build_case("personal_low", "chase", "dnq", 8, expect="DNQ_PERSONAL_BANK", dep=(1900, 2400, 1600, 2100), begin=1500, bank="FIRST HARBOR BANK",
               product="Total Checking", holders=("JANE Q TESTER", "100 MAIN ST", "MIAMI FL 33101"), ndep=(5, 7), nwd=(6, 9))
    build_case("personal_payroll_6k", "bofa", "dnq", 9, expect="DNQ_PERSONAL_BANK", dep=(6100, 5900, 6300, 6000), begin=3000, bank="BANK OF EXAMPLE",
               product="Advantage Plus Banking", holders=("JANE Q TESTER", "100 MAIN ST", "MIAMI FL 33101"), ndep=(6, 8), nwd=(10, 14))
    build_case("business_low_rev", "chase", "low", 10, expect="DNQ_LOW_REV", dep=(3100, 4200, 2800, 3600), begin=6000, **biz, ndep=(6, 8), nwd=(7, 9))
    build_case("negative_days", "chase", "neg", 11, expect="DNQ_NEG_DAYS", dep=(19800, 21400, 17600, 23100), begin=500, wd=1.0, force_neg=14, **biz)
    build_case("soleprop_dba_ok", "chase", "pass", 12, expect="PASS", dep=(12100, 13400, 11800, 12600), bank="FIRST HARBOR BANK", product="Total Checking",
               holders=("JANE Q TESTER DBA SUNSHINE TEST CAFE", "100 MAIN ST", "MIAMI FL 33101"))
    build_case("personal_16k_review", "chase", "pass", 13, expect="REVIEW", dep=(16100, 5200, 5100, 5300), bank="FIRST HARBOR BANK", product="Total Checking",
               holders=("JANE Q TESTER", "100 MAIN ST", "MIAMI FL 33101"))
    build_case("old_months_aug_nov", "chase", "pass", 14, expect="PASS", months=[8, 9, 10, 11], **biz)
    print("ok")

if __name__ == "__main__":
    main()
