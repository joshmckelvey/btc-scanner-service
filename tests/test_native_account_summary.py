"""Synthetic structural fixtures only; no original applicant data."""
import calendar
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import socket

import pytest

from scanner import extract, llm, service, vision
from scanner.extract import PageText
from scanner.native_account_summary import read_account_summary_file
from scanner.rules import decide


def row(*cells):
    s = ""
    for edge, value in cells:
        s += " " * max(1, edge-len(value)-len(s)) + value
    return s


def header(end, page=1, total=2, account='XX7654321'):
    if page > 1:
        return f'EXAMPLE WIDGETS LLC  {account}  Statement Ending {end}  Page {page} of {total}\n'
    return (f'Statement Ending {end}\nPage 1 of {total}\nCustomer Number: {account}\n'
            'EXAMPLE WIDGETS LLC\n101 SAMPLE AVENUE\nTEST CITY TX 70000\n'
            'Online Access www.samplebank.example\nSummary of Accounts\n'
            'Account Type  Account Number  Ending Balance\n')


def old(month=8, negative=False):
    end=f'{month:02}/'+str(calendar.monthrange(2026,month)[1])+'/2026'
    d=lambda day:f'{month:02}/{day:02}/2026'
    # Complete credits 10,000; two checks 200+300, electronic debit 100.
    opening='$100.00' if negative else '$1,000.00'
    closing='$9,500.00' if negative else '$10,400.00'
    low='($500.00)' if negative else '$400.00'
    last='$9,500.00' if negative else '$10,400.00'
    first=(header(end)+f'SMALL BUSINESS  XX7654321  {closing}\nSMALL BUSINESS - XX7654321\n'
           'Account Summary\nDate Description Amount\n'
           f'{d(1)} Beginning Balance {opening}\n1 Credit(s) This Period $10,000.00\n'
           f'3 Debit(s) This Period $600.00\n{end} Ending Balance {closing}\n'
           f'Deposits\nDate Description Amount\n{d(20)} DEPOSIT $10,000.00\n1 item(s) totaling $10,000.00\n')
    second=(header(end,2)+'Electronic Debits (continued)\nDate Description Amount\n'
            f'{d(2)} PAYMENT $100.00\n1 item(s) totaling $100.00\n'
            'Checks Cleared (continued)\nCheck Nbr Date Amount  Check Nbr Date Amount\n'
            f'111 {d(2)} $200.00  112* {d(2)} $300.00\n2 item(s) totaling $500.00\n'
            f'Daily Balances\nDate Amount Date Amount\n{d(2)} {low}  {d(20)} {last}\n'
            'Overdraft and Returned Item Fees\n0000000000009999\n')
    return [PageText('fake.pdf',1,first,layout=first),PageText('fake.pdf',2,second,layout=second)]


def new(month=10, last_day=31, opening='$1,000.00', start=None):
    end=f'{month:02}/{last_day:02}/2026'; start=start or f'{month:02}/01/2026'
    first=(header(end,total=1)+f'SMALL BUSIENSS  XX7654321  $10,900.00\nSMALL BUSIENSS - XX7654321\n'
           'Account Summary\nDate Description Amount\n'
           f'{start} Beginning Balance {opening}\n1 Credit(s) This Period $10,000.00\n'
           f'1 Debit(s) This Period $100.00\n{end} Ending Balance $10,900.00\n'
           'Account Activity\n'+row((12,'Post Date'),(45,'Description'),(80,'Debits'),(100,'Credits'),(120,'Balance'))+'\n'+
           row((12,start),(45,'Beginning Balance'),(120,opening))+'\n'+
           row((12,f'{month:02}/02/2026'),(45,'DEPOSIT'),(100,'$10,000.00'),(120,'$11,000.00'))+'\n'+
           '                        10/04/2026 DATE IN WRAPPED DESCRIPTION\n'+
           row((12,f'{month:02}/03/2026'),(45,'PAYMENT'),(80,'$100.00'),(120,'$10,900.00'))+'\n'+
           row((12,end),(45,'Ending Balance'),(120,'$10,900.00'))+'\n'+
           f'Daily Balances\n{month:02}/02/2026 $11,000.00  {month:02}/03/2026 $10,900.00\n')
    return [PageText('fake.pdf',1,first,layout=first)]


def read(pages):
    return read_account_summary_file(pages,['Example Widgets LLC'])


def mutate(pages, before, after, page=0):
    p=pages[page]
    assert before in p.layout
    text=p.layout.replace(before,after,1)
    pages[page]=PageText(p.file,p.page,text,layout=text)
    return pages


def test_old_complete_multicolumn_checks_continuation_and_image_identity():
    r=read(old())[0]
    assert r.financial_reconciled and r.negative_days_complete and r.confidence >= .9
    assert (r.gross_deposits,r.deposit_count,r.negative_days,r.last4)==(10000,1,0,'4321')
    assert r.holder_text_match=='yes' and r.account_type=='business'
    assert r.bank=='samplebank.example' and r.source_file=='fake.pdf'


def test_native_new_column_ledger_and_wrapped_description_dates():
    r=read(new())[0]
    assert r.financial_reconciled and r.negative_days_complete and r.negative_days==0
    assert r.period_start=='2026-10-01' and r.period_end=='2026-10-31'


@pytest.mark.parametrize('builder,before,after,page',[
    (old,'1 Credit(s)','2 Credit(s)',0),
    (old,'$10,000.00','$10,000.01',0),
    (old,'08/02/2026 PAYMENT $100.00','',1),
    (old,'08/02/2026 $400.00','08/02/2026 $400.01',1),
    (old,'08/31/2026 Ending Balance $10,400.00','',0),
    (old,'XX7654321  Statement','XX0000000  Statement',1),
    (old,'08/02/2026 PAYMENT $100.00','08/02/2026 PAYMENT $100.000',1),
    (old,'1 item(s) totaling $100.00','2 item(s) totaling $100.00',1),
    (new,'1 Debit(s)','2 Debit(s)',0),
    (new,'$11,000.00','$11,000.01',0),
    (new,'10/31/2026','10/30/2026',0),
    (new,'$11,000.00','$11,000.000',0),
    (new,'1 Debit(s) This Period $100.00','1 Debit(s) This Period $100.00\nService Fee $1.00',0),
    (old,'SMALL BUSINESS  XX7654321  $10,400.00','SMALL BUSINESS  XX7654321  $10,400.00\nOTHER BUSINESS  XX1111111  $5,000.00',0),
    (old,'08/02/2026 $400.00','08/02/2026 $400.00  08/02/2026 $400.00',1),
    (old,'Page 2 of 2','Page 2 of 3',1),
])
def test_malformed_or_conflicting_input_cannot_pass(builder,before,after,page):
    rows=read(mutate(builder(),before,after,page))
    assert not rows[0].negative_days_complete and rows[0].financial_reconciled is False
    # Three other complete fake months eliminate missing-month artifacts.
    months=rows+[read(old(m))[0] for m in [8,9,11] if f'2026-{m:02}' != rows[0].month]
    assert decide(months,dt.date(2026,12,7),['Example Widgets LLC']).status=='REVIEW'


def test_missing_page_fails_closed():
    r=read(old()[:1])[0]
    assert not r.financial_reconciled and not r.negative_days_complete


def test_malformed_oldest_supplied_summary_cannot_hide_behind_three_month_waiver():
    pages=[]
    for month in [8,9,10,11]:
        pages.extend(old(month))
    for i,p in enumerate(pages,1):
        p.page=i
    pages=mutate(pages,'1 Credit(s) This Period $10,000.00','bad unreadable credit summary')
    rows=read(pages)
    assert len(rows)==4 and not any(r.negative_days_complete for r in rows)
    assert decide(rows,dt.date(2026,12,7),['Example Widgets LLC']).status=='REVIEW'


def test_negative_eod_counted_over_real_nonposting_dates():
    r=read(old(negative=True))[0]
    assert r.financial_reconciled and r.negative_days_complete
    assert r.negative_days==18  # Aug 2 through Aug 19, not merely one table row.


def test_no_calendar_end_extrapolation_without_adjacent_complete_boundary():
    r=read(new(last_day=30))[0]
    assert not r.negative_days_complete and r.negative_days is None


def test_opening_before_month_applies_real_prior_postings_not_fresh_imputation():
    # Prior-month negative posting must carry into the target month until its
    # first credit. This rejects resetting the calendar at the opening balance.
    pages=old(month=11,negative=True)
    pages=mutate(pages,'11/01/2026 Beginning Balance','10/31/2026 Beginning Balance')
    pages=mutate(pages,'11/02/2026','10/31/2026',page=1)
    # Both check dates and daily evidence are the same prior-month posting date.
    pages[1].layout=pages[1].layout.replace('11/02/2026','10/31/2026')
    pages[1].text=pages[1].layout
    r=read(pages)[0]
    assert r.negative_days_complete and r.negative_days==19


def test_adjacent_boundary_proves_missing_calendar_date_not_invented_period():
    october=new(last_day=30)
    november=new(month=11,last_day=30,opening='$10,900.00',start='10/31/2026')
    # Keep exact accounting: next ledger starts at prior closing balance.
    text=november[0].layout.replace('$11,000.00','$20,900.00').replace('$10,900.00','$20,800.00')
    text=text.replace('10/31/2026 Beginning Balance $20,800.00','10/31/2026 Beginning Balance $10,900.00')
    lines=text.splitlines()
    for i,l in enumerate(lines):
        if 'Beginning Balance' in l and '10/31/2026' in l:
            lines[i]=l.replace('$20,800.00','$10,900.00')
    text='\n'.join(lines)+'\n'; november=[PageText('fake.pdf',2,text,layout=text)]
    rows=read(october+november)
    assert len(rows)==2 and all(r.negative_days_complete for r in rows)
    assert rows[0].period_end=='2026-10-30' and rows[1].period_start=='2026-10-31'
    bad=read(october+mutate(november,'1 Debit(s)','2 Debit(s)'))
    assert not bad[0].negative_days_complete


def test_unrelated_format_is_not_claimed():
    assert read([PageText('x.pdf',1,'Unrelated document')]) is None


def test_private_original_offline_when_explicit_fixture_directory_available(monkeypatch):
    root=Path(os.environ.get('BTC_NATIVE_PRIVATE_FIXTURE_DIR','/nonexistent'))
    manifest=root/'original-manifest-private.json'
    if not manifest.exists():
        pytest.skip('private original is external and opt-in only')
    record=json.loads(manifest.read_text()); f=record['files'][0]
    data=Path(f['path']).read_bytes()
    assert hashlib.sha256(data).hexdigest()==f['sha256']
    def forbidden(*a,**k):
        pytest.fail('native whole-file proof must not invoke network/provider/OCR')
    monkeypatch.setattr(llm,'enabled',lambda:True)
    monkeypatch.setattr(vision,'enabled',lambda:True)
    monkeypatch.setattr(llm,'extract',forbidden)
    monkeypatch.setattr(vision,'read_files',forbidden)
    monkeypatch.setattr(service,'OCR',forbidden)
    monkeypatch.setattr(socket.socket,'connect',forbidden)
    monkeypatch.setattr(socket,'create_connection',forbidden)
    result=service.run_scan([(f['originalName'],data)],str(record['appId']),business_name=record['businessName'],
                            dba=record['dba'],owner_name=record['ownerName'],today=dt.date(2026,12,7),test=True)
    assert result['status']=='PASS' and result['avg_monthly_deposits']==123734.68
    assert result['negative_days_total']==0 and result['negative_days_complete']
    assert len(result['months'])==6 and all(r['financial_reconciled'] and r['confidence']>=.9 for r in result['months'])
    assert [r['bank'] for r in result['months'][-4:]]==['Texas National Bank','Texas National Bank','Citizens Bank','Citizens Bank']
    assert [r['gross_deposits'] for r in result['months'][-4:]]==[80495,203818.82,115395.24,95229.65]
    assert hashlib.sha256(Path(f['path']).read_bytes()).hexdigest()==f['sha256']
    pages,notes=extract.read_pdf_pages(f['originalName'],data,[100],forbidden)
    assert len(pages)==46 and not notes
    missing=read_account_summary_file([p for p in pages if p.page != 41],[record['businessName']])
    assert decide(missing,dt.date(2026,12,7),[record['businessName']]).status=='REVIEW'
    assert not missing[-1].negative_days_complete
