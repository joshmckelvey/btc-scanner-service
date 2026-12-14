"""Review portal: the short list of packs the checker could not decide on its own.

GET  /review                       queue (login required)
POST /review/login                 password -> signed session cookie
POST /review/{job_id}/decision     approve | reject | rerun
GET  /review/file/{sid}/{sha}      view a statement from the pack
"""
from __future__ import annotations

import hashlib
import hmac
import html
import os
import time
from datetime import datetime
from urllib.parse import quote

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse

from . import pipeline, store
from .config import settings
from .links import make_token, valid_token
from .window import ET

router = APIRouter()
COOKIE = "review_session"
SESSION_HOURS = 12
QUALIFIED_MSG = ("Thanks! Your bank statements are complete and we have everything we need for review. "
                 "A funding specialist will be in touch with next steps.")
REJECT_MSG = "Thanks for sending your bank statements. After review, we're not able to move forward right now."


def _key() -> bytes:
    return hashlib.sha256(("review-portal:" + settings.review_password).encode()).digest()


def _sign(exp: int) -> str:
    return f"{exp}." + hmac.new(_key(), str(exp).encode(), hashlib.sha256).hexdigest()


def _logged_in(request: Request) -> bool:
    if not settings.review_password:
        return False
    try:
        exp, sig = (request.cookies.get(COOKIE) or "").split(".", 1)
        return int(exp) > time.time() and hmac.compare_digest(_sign(int(exp)), f"{exp}.{sig}")
    except Exception:
        return False


def _require(request: Request) -> None:
    if not settings.review_password:
        raise HTTPException(503, "The review portal is off. Set REVIEW_PASSWORD to turn it on.")
    if not _logged_in(request):
        raise HTTPException(401, "not signed in")


def e(x) -> str:
    return html.escape("" if x is None else str(x))


CSS = """
:root{--bg:#f6f5f2;--card:#fff;--ink:#1c1b19;--mut:#6b6860;--line:#e3e0d8;--ok:#1f7a4d;--bad:#a8322a;--hold:#8a5a00;--accent:#2b4c7e}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.5 system-ui,-apple-system,"Segoe UI",sans-serif}
header{display:flex;justify-content:space-between;align-items:baseline;padding:20px 28px;border-bottom:1px solid var(--line);background:var(--card)}
h1{font-size:18px;margin:0;letter-spacing:.01em}main{max-width:980px;margin:0 auto;padding:24px 20px 60px}
h2{font-size:13px;text-transform:uppercase;letter-spacing:.08em;color:var(--mut);margin:28px 0 10px}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:18px 20px;margin-bottom:16px}
.top{display:flex;justify-content:space-between;gap:12px;flex-wrap:wrap}.biz{font-size:17px;font-weight:650}
.pill{display:inline-block;font-size:12px;font-weight:600;padding:2px 9px;border-radius:99px;border:1px solid currentColor}
.hold{color:var(--hold)}.ok{color:var(--ok)}.bad{color:var(--bad)}.mut{color:var(--mut)}
.why{margin:10px 0 12px;padding:10px 12px;background:#fbf6e9;border-left:3px solid var(--hold);border-radius:4px}
table{border-collapse:collapse;width:100%;font-size:14px;margin:8px 0}th,td{text-align:left;padding:6px 8px;border-bottom:1px solid var(--line)}
th{font-size:12px;color:var(--mut);font-weight:600}td.n{font-variant-numeric:tabular-nums}
.files a{color:var(--accent);margin-right:14px;white-space:nowrap}
form.act{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-top:14px}
input[type=text],input[type=password]{flex:1;min-width:220px;padding:9px 10px;border:1px solid var(--line);border-radius:7px;font:inherit}
button{font:inherit;font-weight:600;padding:9px 16px;border-radius:7px;border:1px solid var(--line);background:#fff;cursor:pointer}
button.go{background:var(--ok);border-color:var(--ok);color:#fff}button.no{color:var(--bad);border-color:var(--bad)}
button:focus-visible,a:focus-visible,input:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
.empty{padding:36px;text-align:center;color:var(--mut)}.login{max-width:360px;margin:12vh auto}
details{margin-top:10px}summary{cursor:pointer;color:var(--mut)}pre{white-space:pre-wrap;font-size:13px;background:#faf9f6;padding:12px;border-radius:6px;overflow:auto}
@media(max-width:640px){header{padding:14px 16px}main{padding:16px 12px}th:nth-child(2),td:nth-child(2){display:none}}
"""


def _page(title: str, body: str) -> HTMLResponse:
    return HTMLResponse(
        f"<!doctype html><html lang='en'><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"<title>{e(title)}</title><style>{CSS}</style></head><body>{body}</body></html>")


def _money(x) -> str:
    from .decide import _money as m
    return m(x)


def _months_table(r: dict) -> str:
    rows = []
    for m in r.get("months") or []:
        cov = m["coverage"] if m["coverage"] != "partial" else "partial, missing " + ", ".join(f"{a} to {b}" for a, b in m["gaps"])
        dep = "—" if m["coverage"] == "missing" else _money(m["gross_deposits"])
        if m["coverage"] == "missing":
            neg = "—"
        elif m["coverage"] == "partial" and m.get("negative_days_in_covered_period") is not None:
            neg = f"{m['negative_days_in_covered_period']} in covered days"
        elif m["negative_days"] is None:
            neg = f"unknown (at least {m['negative_days_seen']})"
        else:
            neg = str(m["negative_days"])
        rows.append(f"<tr><td>{e(m['label'])}</td><td>{e(m['role'])}</td><td>{e(cov)}</td>"
                    f"<td class='n'>{e(dep)}</td><td class='n'>{e(neg)}</td></tr>")
    if not rows:
        return "<p class='mut'>No monthly figures could be read for this pack.</p>"
    return ("<table><thead><tr><th>Month</th><th>Role</th><th>Coverage</th><th>Gross deposits</th><th>Negative days</th></tr></thead>"
            "<tbody>" + "".join(rows) + "</tbody></table>")


KIND = {"ownership": "Confirm the business name", "unverified": "Figures could not be verified", "technical": "Reading failed"}


def _card(job: dict, token: str = "") -> str:
    r = job["result"]
    sid = job["submission_id"]
    q = f"?j={e(job['id'])}&t={e(token)}" if token else ""
    action = f"/review/link/{e(job['id'])}/decision" if token else f"/review/{e(job['id'])}/decision"
    hidden = f"<input type='hidden' name='t' value='{e(token)}'>" if token else ""
    acct = r.get("account") or {}
    av = r.get("averages") or {}
    files = "".join(f"<a href='/review/file/{e(sid)}/{e(f['sha256'])}{q}' target='_blank' rel='noopener'>{e(f['filename'])}</a>"
                    for f in store.active_files(sid))
    avg = ""
    if av.get("avg_monthly_deposits") is not None:
        avg = (f"<p>Average deposits <b>{_money(av['avg_monthly_deposits'])}</b> (minimum {_money(av['min_avg_monthly_deposits'])}) · "
               f"average negative days <b>{av['avg_negative_days_max']:.2f}</b> (maximum {av['max_avg_negative_days']:g}) · "
               f"{len(av['months_used'])} months used</p>")
    kind = (r.get("review") or {}).get("kind")
    warn = "" if kind == "ownership" else "<p class='bad'><b>The figures above are not verified.</b> Open the statements before approving.</p>"
    owner = ", ".join(acct.get("holder_names") or []) or "not read"
    return f"""<section class='card'>
<div class='top'><div><div class='biz'>{e(r.get('business_name'))}</div>
<div class='mut'>Submission {e(sid)} · reviewed {e(r.get('reviewed_at'))}</div></div>
<div><span class='pill hold'>{e(KIND.get(kind, 'Held for review'))}</span></div></div>
<div class='why'>{e(r.get('reason'))}</div>
<p>Account on statements: <b>{e(owner)}</b>{' · ' + e(acct.get('bank')) if acct.get('bank') else ''}{' · ending ' + e(acct.get('last4')) if acct.get('last4') else ''}</p>
{avg}{_months_table(r)}{warn}
<p class='files'>Statements: {files or "<span class='mut'>none stored</span>"}</p>
<details><summary>Full report</summary><pre>{e(r.get('report_markdown'))}</pre></details>
<form class='act' method='post' action='{action}'>{hidden}
<input type='text' name='note' placeholder='Message to merchant (needed for "Ask for documents")' aria-label='Message to merchant'>
<button class='go' name='action' value='approve'>Approve and send</button>
<button name='action' value='ask'>Ask for documents</button>
<button class='no' name='action' value='reject'>Reject</button>
<button name='action' value='rerun'>Re-run check</button>
</form></section>"""


@router.get("/review", response_class=HTMLResponse)
def queue(request: Request):
    if not settings.review_password:
        return _page("Review", "<main><div class='card empty'>The review portal is off. Set REVIEW_PASSWORD on the service to turn it on.</div></main>")
    if not _logged_in(request):
        bad = "<p class='bad'>Wrong password.</p>" if request.query_params.get("bad") else ""
        return _page("Sign in", f"<main><div class='card login'><h1>Statement review</h1>{bad}"
                                "<form class='act' method='post' action='/review/login'>"
                                "<input type='password' name='password' placeholder='Password' aria-label='Password' autofocus required>"
                                "<button class='go'>Sign in</button></form></div></main>")
    jobs = [j for j in store.latest_jobs() if j["status"] == "done" and j["result"]]
    held = [j for j in jobs if j["result"].get("outcome") == "needs_review" and not j.get("decision")]
    running = [j for j in store.latest_jobs() if j["status"] in ("queued", "running")]
    decided = sorted((j for j in jobs if j.get("decision")), key=lambda j: j["decided_at"] or 0, reverse=True)[:15]
    auto = [j for j in jobs if not j.get("decision") and j["result"].get("outcome") != "needs_review"]
    counts = {}
    for j in auto:
        counts[j["result"]["outcome"]] = counts.get(j["result"]["outcome"], 0) + 1
    summary = " · ".join(f"{n} {k.replace('_', ' ')}" for k, n in sorted(counts.items())) or "none yet"
    body = [f"<header><h1>Statement review</h1><span class='mut'>{len(held)} waiting · handled automatically: {e(summary)}"
            f"{' · ' + str(len(running)) + ' in progress' if running else ''}</span></header><main>"]
    body.append("<h2>Waiting for you</h2>")
    body.append("".join(_card(j) for j in held) or "<div class='card empty'>Nothing is waiting. Packs only land here when the checker can't decide on its own.</div>")
    if decided:
        body.append("<h2>Recently decided</h2><div class='card'><table><thead><tr><th>Business</th><th>Submission</th><th>Decision</th><th>When</th><th>Note</th></tr></thead><tbody>")
        for j in decided:
            when = datetime.fromtimestamp(j["decided_at"], ET).strftime("%b %d, %I:%M %p") if j["decided_at"] else ""
            cls = "ok" if j["decision"] == "approve" else ("hold" if j["decision"] == "ask" else "bad")
            body.append(f"<tr><td>{e(j['result'].get('business_name'))}</td><td>{e(j['submission_id'])}</td>"
                        f"<td class='{cls}'>{ {'approve': 'Approved', 'ask': 'Asked for documents'}.get(j['decision'], 'Rejected') }</td><td>{e(when)}</td><td>{e(j.get('decision_note'))}</td></tr>")
        body.append("</tbody></table></div>")
    body.append("</main>")
    return _page("Statement review", "".join(body))


@router.post("/review/login")
def login(request: Request, password: str = Form(...)):
    if not settings.review_password:
        raise HTTPException(503, "The review portal is off.")
    if not hmac.compare_digest(password.encode(), settings.review_password.encode()):
        time.sleep(1.0)
        return RedirectResponse("/review?bad=1", status_code=303)
    exp = int(time.time()) + SESSION_HOURS * 3600
    resp = RedirectResponse("/review", status_code=303)
    https = request.url.scheme == "https" or request.headers.get("x-forwarded-proto", "") == "https"
    resp.set_cookie(COOKIE, _sign(exp), max_age=SESSION_HOURS * 3600, httponly=True, samesite="strict", secure=https)
    return resp


@router.post("/review/{job_id}/decision")
def decision(job_id: str, request: Request, action: str = Form(...), note: str = Form("")):
    _require(request)
    _apply(job_id, action, note)
    return RedirectResponse("/review", status_code=303)


@router.get("/review/link/{job_id}", response_class=HTMLResponse)
def link_page(job_id: str, t: str = ""):
    """Opened from the email. Only shows the pack; nothing changes until a button is pressed,
    so mail scanners that pre-open links cannot approve anything."""
    if not valid_token(job_id, t):
        return _page("Review", "<main><div class='card empty'>This review link is invalid or has expired.</div></main>")
    job = store.get_job(job_id)
    if not job or not job["result"]:
        return _page("Review", "<main><div class='card empty'>This pack could not be found.</div></main>")
    latest = store.latest_job(job["submission_id"])
    r = job["result"]
    if latest["id"] != job_id:
        msg = "New statements arrived for this business after this email was sent, so this result is out of date. A fresh result will follow."
    elif job.get("decision"):
        msg = f"Already handled: {e(job['decision'])}." + (f" Note: {e(job.get('decision_note'))}" if job.get("decision_note") else "")
    elif r.get("outcome") != "needs_review":
        msg = "This pack is no longer waiting for a decision."
    else:
        return _page("Review " + str(r.get("business_name")), "<header><h1>Statement review</h1></header><main>" + _card(job, t) + "</main>")
    return _page("Review", f"<header><h1>Statement review</h1></header><main><div class='card empty'><b>{e(r.get('business_name'))}</b><br>{msg}</div></main>")


@router.post("/review/link/{job_id}/decision", response_class=HTMLResponse)
def link_decision(job_id: str, action: str = Form(...), note: str = Form(""), t: str = Form("")):
    if not valid_token(job_id, t):
        raise HTTPException(401, "invalid or expired review link")
    r = _apply(job_id, action, note)
    done = {"approve": "Approved. The pack is being sent in.", "reject": "Rejected. The merchant will be told.",
            "ask": "Sent back to the merchant with your message.", "rerun": "The check is running again. You'll get a new email if it still needs you."}[action]
    return _page("Done", f"<header><h1>Statement review</h1></header><main><div class='card empty'><b>{e(r.get('business_name'))}</b><br>{done}</div></main>")


def _apply(job_id: str, action: str, note: str) -> dict:
    job = store.get_job(job_id)
    if not job or job["status"] != "done" or not job["result"]:
        raise HTTPException(404, "unknown job")
    latest = store.latest_job(job["submission_id"])
    if latest["id"] != job_id:
        raise HTTPException(409, "This pack changed after the page loaded. Go back and refresh.")
    if job.get("decision") or job["result"].get("outcome") != "needs_review":
        raise HTTPException(409, "This pack is no longer waiting for a decision.")
    note = note.strip()[:500]

    if action == "rerun":
        sub = store.get_submission(job["submission_id"])
        new = store.create_job(job["submission_id"], pipeline.pack_hash(sub, store.active_files(job["submission_id"])), job["callback_url"] or "")
        pipeline.submit(new["id"])
        return job["result"]
    if action not in ("approve", "reject", "ask"):
        raise HTTPException(400, "unknown action")
    if action == "ask" and not note:
        raise HTTPException(400, "Type the message for the merchant (what to upload) before choosing Ask for documents.")

    r = job["result"]
    now = time.time()
    r["review"] = {**(r.get("review") or {}), "held": False, "decision": action, "note": note,
                   "decided_at": datetime.fromtimestamp(now, ET).isoformat(timespec="seconds")}
    if action == "approve":
        r.update(outcome="qualifies", deliver_full_pack=True, approved_by_reviewer=True, applicant_message=QUALIFIED_MSG,
                 reason="Approved by a reviewer. Checker's finding: " + (r.get("reason") or ""))
    elif action == "ask":
        r.update(outcome="needs_documents", deliver_full_pack=False, approved_by_reviewer=False, applicant_message=note,
                 required_corrections=[note], reason="A reviewer asked the merchant for documents. Checker's finding: " + (r.get("reason") or ""))
    else:
        r.update(outcome="rejected_by_reviewer", deliver_full_pack=False, approved_by_reviewer=False,
                 applicant_message=note or REJECT_MSG,
                 reason="Rejected by a reviewer. Checker's finding: " + (r.get("reason") or ""))
    r["report_markdown"] = f"**Reviewer decision: {action.upper()}**{' — ' + note if note else ''}\n\n" + (r.get("report_markdown") or "")
    store.update_job(job_id, result=r, decision=action, decision_note=note, decided_at=now, callback_status=None)
    pipeline.pool().submit(pipeline.send_callback, job_id)
    return r


@router.get("/review/file/{sid}/{sha}")
def view_file(sid: str, sha: str, request: Request, j: str = "", t: str = ""):
    via_link = bool(j) and valid_token(j, t) and (store.get_job(j) or {}).get("submission_id") == sid
    if not via_link:
        _require(request)
    f = store.file_in_submission(sid, sha)
    if not f or not os.path.exists(store.file_path(sha)):
        raise HTTPException(404, "file not found")
    return FileResponse(store.file_path(sha), media_type="application/pdf",
                        headers={"Content-Disposition": "inline; filename*=UTF-8''" + quote(f["filename"])})
