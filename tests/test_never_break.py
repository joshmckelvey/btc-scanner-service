import datetime as dt
import pymupdf
from scanner.service import run_scan

TODAY = dt.date(2026, 12, 2)
MSG = "couldn't read this as a bank statement"


def _pdf(text=""):
    d = pymupdf.open(); p = d.new_page()
    if text:
        p.insert_text((72, 72), text)
    return d.tobytes()


def _ok(r):
    assert r["status"] in ("PASS", "FAIL", "REVIEW") and r["next_screen"] and r["screen_message"]


def test_non_statement_documents_say_unreadable():
    for name, blob in [("lease.pdf", _pdf("This lease agreement is made between landlord and tenant. " * 5)),
                       ("blank.pdf", _pdf()), ("garbage.pdf", b"%PDF-1.4 garbage \x00\x01"), ("id.jpg", b"\xff\xd8\xff not an image"),
                       ("empty.pdf", b"")]:
        r = run_scan([(name, blob)], "x", business_name="BTC Test LLC", today=TODAY)
        _ok(r)
        assert r["status"] == "REVIEW" and r["next_screen"] == "unreadable" and MSG in r["screen_message"], (name, r["message"])


def test_no_files_and_password_pdf_do_not_crash():
    _ok(run_scan([], "x", business_name="BTC Test LLC", today=TODAY))
    d = pymupdf.open(); d.new_page()
    enc = d.tobytes(encryption=pymupdf.PDF_ENCRYPT_AES_256, owner_pw="a", user_pw="b")
    r = run_scan([("locked.pdf", enc)], "x", business_name="BTC Test LLC", today=TODAY)
    _ok(r); assert r["status"] == "REVIEW"
