"""Invented institutions, holders, accounts and cycles; no original PDF/text tracked."""
import calendar
import datetime as dt
import hashlib
import json
import os
from dataclasses import replace
from pathlib import Path
import socket

import pytest

from scanner import extract, llm, service, vision
from scanner.extract import PageText
from scanner.native_category_activity import read_category_activity_file
from scanner.rules import decide


def row(*cells):
    s = ''
    for edge, value in cells:
        s += ' ' * max(1, edge-len(value)-len(s)) + value
    return s


def fixture(month=2, year=2031, end_day=None, account='XX973108', bank='CYPRESS EXAMPLE BANK', holder='DBA WREN’S REPAIR'):
    last = end_day or calendar.monthrange(year, month)[1]
    end = dt.date(year, month, last)
    prior = dt.date(year, month, 1)-dt.timedelta(days=1)
    d = lambda day: dt.date(year, month, day).strftime('%m/%d/%y')
    full_end = end.strftime('%m/%d/%Y')
    def header(page):
        return (f'{bank}\nTel: 000-000-0000\n'+(holder+'\n123 EXAMPLE ROAD\n' if page == 1 else '')+
                f'Statement Date: {full_end} Account No.: {account} Page: {page}\n')
    def footer(page):
        return f'{"End Statement" if page == 4 else "Continued"} 4/731/{page}{"E" if page == 4 else ""}\n'
    def tx(day, description, amount):
        return row((12,d(day)),(80,description),(120,amount))+'\n'
    compact = 'Date Check # Amount Date Check # Amount\n'
    daily = (f'{d(3)} 350.00- {d(8)} 450.00 - {d(12)} 150.00\n{d(20)} 1,350.00\n')
    first = (header(1)+'ACCOUNTS AT A GLANCE\nAccount No. Sub Acct. Account Title Acct Type Balance\n'+
        f'{account} Orchard Business Checking Deposit 1,350.00\nOrchard Business Checking SUMMARY\n'+
        'Category Number Amount\n'+f'Balance Forward From {prior:%m/%d/%y} 100.00 -\n'+
        'Deposits 2 800.00+\nDebits 2 200.00\nAutomatic Withdrawals 1 100.00\n'+
        'Automatic Deposits 1 900.00+\nCard Activity 1 50.00\nMiscellaneous Credits 1 100.00+\n'+
        f'Ending Balance On {d(last)} 1,350.00\nCHECKS AND OTHER DEBITS\n'+compact+
        f'{d(3)} 701 150.00 {d(8)} Withdraw 50.00\nALL DEBIT ACTIVITY\n'+compact+
        f'{d(3)} 701 150.00 {d(8)} Withdraw 50.00\n'+row((12,'Date'),(80,'Description'),(120,'Amount'))+'\n'+
        tx(3,'UNRELATED ACH', '100.00')+footer(1))
    second = (header(2)+'ALL DEBIT ACTIVITY (cont.)\n'+row((12,'Date'),(80,'Description'),(120,'Amount'))+'\n'+
        tx(8,'UNRELATED CARD','50.00')+'ALL CREDIT ACTIVITY\nDate Type Amount Date Type Amount\n'+
        f'{d(12)} Deposit 600.00 {d(20)} Deposit 200.00\n'+row((12,'Date'),(80,'Description'),(120,'Amount'))+'\n'+
        tx(20,'AUTOMATIC CREDIT','900.00')+tx(20,'OTHER CREDIT','100.00')+
        '                        WRAPPED NONNUMERIC DESCRIPTION\n'+footer(2))
    third = (header(3)+'DAILY BALANCE SUMMARY\n'+
        f'Beginning Ledger Balance on {prior:%m/%d/%y} was 100.00-\n'+
        'Date Balance Date Balance Date Balance\n'+daily+f'This Statement Cycle Reflects {last} Days\n'+footer(3))
    fourth = (f'EXAMPLE IMAGE HOLDER\nAccount No. : {account}\nStmt. Date : {full_end} Page : 4\n'+
        'IMAGE STATEMENT\nAM: 150.00 CK: 701 DT: 02/03 SQ: 123 Paid\n'+footer(4))
    return [PageText('invented.pdf',i,t,layout=t) for i,t in enumerate([first,second,third,fourth],1)]


def read(pages):
    return read_category_activity_file(pages,['Wrens Repair'])[0]


def mutate(pages, old, new, page):
    p = pages[page]
    assert old in p.layout
    t = p.layout.replace(old,new,1)
    pages[page] = PageText(p.file,p.page,t,layout=t)
    return pages


@pytest.mark.parametrize('month,year,end,account,bank', [
    (2,2031,28,'XX973108','CYPRESS EXAMPLE BANK'),
    (3,2032,30,'***6842','ARBITRARY CREDIT UNION'),
    (1,2024,29,'XX88420','ANOTHER TEST BANK'),
])
def test_complete_actual_cycle_not_calendar_extension(month,year,end,account,bank):
    r = read(fixture(month,year,end,account,bank))
    assert r.financial_reconciled and r.activity_verified and r.negative_days_complete
    assert (r.negative_days,r.gross_deposits,r.deposit_count)==(11,1800,4)
    assert r.beginning_balance==-100 and r.ending_balance==1350
    assert r.bank==bank and r.last4==account[-4:] and r.holder_text_match=='yes'
    assert r.period_start==f'{year}-{month:02}-01' and r.period_end==f'{year}-{month:02}-{end:02}'
    assert any(f'{end} actual cycle calendar dates' in n for n in r.notes)


@pytest.mark.parametrize('old,new,page',[
    ('Deposits 2 800.00+','Deposits 3 800.00+',0),
    ('Automatic Deposits 1 900.00+','Automatic Deposits 1 900.01+',0),
    ('Card Activity 1 50.00','Card Activity 1 50.01',0),
    ('Miscellaneous Credits 1 100.00+','Miscellaneous Credits 1 100.00+\nUnknown Credits 0 0.00',0),
    ('Deposits 2 800.00+','Deposits 2 800.00+\nDeposits 0 0.00',0),
    ('Balance Forward From 01/31/31 100.00 -','Balance Forward From 01/31/31 100.00',0),
    ('Ending Balance On 02/28/31 1,350.00','Ending Balance On 02/27/31 1,350.00',0),
    ('02/03/31 701 150.00 02/08/31 Withdraw 50.00\nALL','02/03/31 701 150.00 02/08/31 Withdraw 50.00\nALL',0),
    ('02/12/31 Deposit 600.00','02/12/31 Deposit 600.01',1),
    ('02/12/31 Deposit 600.00','02/12/31 Deposit 600.000',1),
    ('02/12/31 Deposit 600.00','02/12/31 Deposit -600.00',1),
    ('02/12/31 Deposit 600.00','03/12/31 Deposit 600.00',1),
    ('02/12/31 Deposit 600.00','02/30/31 Deposit 600.00',1),
    ('02/12/31 Deposit 600.00','02/13/31 Deposit 600.00',1),
    ('ALL CREDIT ACTIVITY','ALL CREDIT ACTIVITY (cont.)',1),
    ('ALL DEBIT ACTIVITY (cont.)','UNREADABLE ACTIVITY TITLE',1),
    ('50.00\nALL CREDIT','50.000\nALL CREDIT',1),
    ('50.00\nALL CREDIT','50.00-\nALL CREDIT',1),
    ('02/03/31 350.00-','02/03/31 350.00',2),
    ('02/03/31 350.00-','02/03/31 350.01-',2),
    ('02/03/31 350.00-','02/03/31 350.00- 02/03/31 350.00-',2),
    ('02/03/31 350.00-','03/03/31 350.00-',2),
    ('02/03/31 350.00-','',2),
    ('02/20/31 1,350.00','02/20/31 1,350.000',2),
    ('was 100.00-','was 100.00',2),
    ('was 100.00-','was 100.00-',2),
    ('Reflects 28 Days','Reflects 29 Days',2),
    ('XX973108','XX973109',1),
    ('02/28/2031','02/27/2031',1),
    ('Page: 2','Page: 3',1),
    ('4/731/2','4/732/2',1),
    ('4/731/2','5/731/2',1),
    ('End Statement 4/731/4E','Continued 4/731/4',3),
    ('Orchard Business Checking Deposit 1,350.00','Other Business Checking Deposit 1,350.00',0),
    ('ACCOUNTS AT A GLANCE','ACCOUNTS AT A GLANCE\nXX111111 Other Business Deposit 1.00',0),
])
def test_corrupt_or_missing_count_money_balance_date_identity_fails_closed(old,new,page):
    if old == new:
        # Explicit missing check and missing daily opening tests, retaining the
        # duplicate check summary so it cannot stand in for actual activity.
        pages=fixture()
        p=pages[page]
        if page==0:
            t=p.layout.rsplit('02/03/31 701 150.00 02/08/31 Withdraw 50.00\n',1)
            p.layout=''.join(t)
        else:
            p.layout=p.layout.replace('Beginning Ledger Balance on 01/31/31 was 100.00-\n','')
        p.text=p.layout
    else:
        pages=mutate(fixture(),old,new,page)
    r=read(pages)
    assert not r.financial_reconciled and not r.activity_verified and not r.negative_days_complete
    assert r.negative_days is None and r.deposit_count is None
    assert any(n.startswith('review conflict:') for n in r.notes)


@pytest.mark.parametrize('missing',range(4))
def test_missing_any_physical_page_fails_closed(missing):
    pages=fixture(); del pages[missing]
    r=read(pages)
    assert not r.financial_reconciled and not r.negative_days_complete and r.negative_days is None


def test_ocr_and_nonpositioned_rows_cannot_be_native_proof():
    pages=fixture(); pages[1].ocr=True
    assert not read(pages).negative_days_complete
    pages=fixture(); pages[1].layout=''
    assert not read(pages).negative_days_complete


@pytest.mark.parametrize('title,page', [('ALL DEBIT ACTIVITY',0),('ALL CREDIT ACTIVITY',1),('DAILY BALANCE SUMMARY',2)])
def test_missing_exhaustive_section_heading_fails_closed(title,page):
    r=read(mutate(fixture(),title,'UNREADABLE SECTION',page))
    assert not r.financial_reconciled and r.negative_days is None


def test_duplicate_serial_is_not_an_additional_check_even_if_totals_match():
    r=read(mutate(fixture(),'Withdraw 50.00\n'+row((12,'Date'),(80,'Description'),(120,'Amount')),
        '701 50.00\n'+row((12,'Date'),(80,'Description'),(120,'Amount')),0))
    assert not r.negative_days_complete and any('duplicate check' in n for n in r.notes)


def test_date_within_wrapped_description_is_not_a_posting_column():
    old=row((12,'02/03/31'),(80,'UNRELATED ACH'),(120,'100.00'))
    new=row((45,'02/03/31'),(80,'UNRELATED ACH'),(120,'100.00'))
    r=read(mutate(fixture(),old,new,0))
    assert not r.negative_days_complete and any('positioned posting' in n for n in r.notes)


def test_verified_negative_closing_carries_only_through_actual_cycle_end():
    pages=fixture(month=3,year=2032,end_day=30)
    changes={
        'Automatic Withdrawals 1 100.00':'Automatic Withdrawals 1 2,100.00',
        '1,350.00':'650.00-',
        row((12,'03/03/32'),(80,'UNRELATED ACH'),(120,'100.00')):
            row((12,'03/03/32'),(80,'UNRELATED ACH'),(120,'2,100.00')),
        '350.00-':'2,350.00-', '450.00 -':'2,450.00-', '150.00\n':'1,850.00-\n',
    }
    for p in pages:
        for old,new in changes.items():
            p.layout=p.layout.replace(old,new)
        p.text=p.layout
    r=read(pages)
    assert r.negative_days_complete and r.negative_days==30 and r.ending_balance==-650
    assert r.period_end=='2032-03-30'  # No March 31 imputation.


def test_unrelated_summary_not_claimed():
    assert read_category_activity_file([PageText('x',1,'SOME BANK\nCategory Number Amount')],[]) is None


def test_holder_apostrophes_are_joined_but_counterparty_cannot_supply_identity():
    assert read(fixture(holder="DBA WREN'S REPAIR")).holder_text_match=='yes'
    pages=fixture(holder='UNRELATED OWNER LLC')
    pages=mutate(pages,'OTHER CREDIT','WREN’S REPAIR',1)
    assert read(pages).holder_text_match=='no'


def test_full_synthetic_pdf_dispatch_is_native_and_does_not_call_optional_readers(monkeypatch):
    import pymupdf
    def forbidden(*a,**k):
        pytest.fail('complete native fixture must not invoke provider/OCR/network')
    monkeypatch.setattr(llm,'enabled',lambda:True)
    monkeypatch.setattr(vision,'enabled',lambda:True)
    monkeypatch.setattr(llm,'extract',forbidden)
    monkeypatch.setattr(vision,'read_files',forbidden)
    monkeypatch.setattr(socket,'create_connection',forbidden)
    monkeypatch.setattr(socket.socket,'connect',forbidden)
    files=[]
    for month in [2,3,4,5]:
        with pymupdf.open() as doc:
            for p in fixture(month=month,holder="DBA WREN'S REPAIR"):
                page=doc.new_page(width=700,height=900)
                page.insert_text((30,30),p.layout,fontname='cour',fontsize=6)
            files.append((f'invented-{month}.pdf',doc.tobytes()))
    results,notes,unreadable,found,usage=extract.scan_files(files,['Wrens Repair'],ocr_fn=forbidden)
    assert len(results)==4 and all(r.negative_days_complete for r in results)
    assert [r.negative_days for r in results]==[11]*4
    # Small arithmetic fixture, not a revenue fixture: separately exercise the
    # negative policy using above-threshold gross evidence.
    decision=decide([replace(r,gross_deposits=8000) for r in results],dt.date(2031,6,6),['Wrens Repair'])
    assert decision.status=='PASS' and decision.outcome=='PASS'


def test_private_original_four_files_offline_only_when_explicit_manifest_opted_in(monkeypatch):
    manifest=os.environ.get('BTC_CATEGORY_PRIVATE_MANIFEST')
    if not manifest:
        pytest.skip('private originals are outside repo and explicitly opt-in')
    record=json.loads(Path(manifest).read_text())
    files=[]
    for f in record['files']:
        data=Path(f['path']).read_bytes()
        assert hashlib.sha256(data).hexdigest()==f['sha256']
        files.append((f['originalName'],data))
    def forbidden(*a,**k):
        pytest.fail('native original proof must not call network/provider/OCR')
    monkeypatch.setattr(llm,'enabled',lambda:True)
    monkeypatch.setattr(vision,'enabled',lambda:True)
    monkeypatch.setattr(llm,'extract',forbidden)
    monkeypatch.setattr(vision,'read_files',forbidden)
    monkeypatch.setattr(service,'OCR',forbidden)
    monkeypatch.setattr(socket.socket,'connect',forbidden)
    monkeypatch.setattr(socket,'create_connection',forbidden)
    result=service.run_scan(files,business_name=record['businessName'],dba=record.get('dba',''),
        today=dt.date.fromisoformat(record['originalSubmissionDateET']),test=True)
    rows=sorted(result['months'],key=lambda r:r['month'])
    assert result['status']=='PASS' and result['outcome']=='PASS'
    assert result['avg_monthly_deposits']==42689.12
    assert result['negative_days_complete'] and result['negative_days_total']==44
    assert [r['negative_days'] for r in rows]==[6,10,12,16]
    assert [r['deposit_count'] for r in rows]==[17,28,29,32]
    assert rows[-1]['period_end'].endswith('-30')
    assert all(r['financial_reconciled'] and r['activity_verified'] and r['name_match']=='yes' for r in rows)
    assert result['months_missing']==[] and result['business_name_match']=='yes'
    for f in record['files']:
        assert hashlib.sha256(Path(f['path']).read_bytes()).hexdigest()==f['sha256']
