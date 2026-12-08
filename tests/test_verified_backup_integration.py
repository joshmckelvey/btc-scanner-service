"""Fictional scanner entrypoint cases; providers and native I/O are stubbed."""
import datetime as dt
from unittest.mock import Mock

import pytest
from scanner import extract, llm, service, verified_backup, vision
from scanner.rules import MonthResult


def strong(name, month='2026-11', *, account='1234', deposits=10000, negatives=0):
    end = dt.date.fromisoformat(month + '-01')
    import calendar
    row = MonthResult(month, deposits, negative_days=negatives, negative_days_complete=True,
        confidence=.95, bank='Fictional River Bank', last4=account, holder_text_match='yes',
        account_type='business', period_start=month+'-01',
        period_end=month+f'-{calendar.monthrange(end.year,end.month)[1]:02d}',
        source_file=name, financial_reconciled=True, activity_verified=True,
        beginning_balance=1000, ending_balance=1000,
        notes=['read by verified AI backup'])
    return row


@pytest.fixture
def isolated(monkeypatch):
    monkeypatch.setattr(verified_backup, 'enabled', lambda: True)
    monkeypatch.setattr(llm, 'enabled', lambda: True)
    monkeypatch.setattr(vision, 'enabled', lambda: True)
    for module, name in [(llm,'extract'), (vision,'read_files')]:
        monkeypatch.setattr(module, name, Mock(side_effect=AssertionError('legacy provider called')))
    for name in ('read_account_summary_file','read_cover_summary_file',
                 'read_category_activity_file','read_chase_file'):
        monkeypatch.setattr(extract,name,lambda *args: None)
    monkeypatch.setattr(extract, 'read_pdf_pages', lambda name,data,budget,ocr:
        ([extract.PageText(name, n, f'fictional source page {n}') for n in (1,2,3)], []))
    monkeypatch.setattr(extract, 'split_statements', lambda pages: [extract.Statement(
        pages[0].file, dt.date(2026,11,1), dt.date(2026,11,30), 'fictional')])
    monkeypatch.setattr(extract, 'analyze_statement', lambda st,names: MonthResult(
        '2026-11', 123, confidence=.6, bank='Product mistaken as institution',
        source_file=st.file, negative_days_complete=False))


def test_complete_source_recovery_replaces_only_weak_file_and_passes_all_pages(isolated, monkeypatch):
    names = ['sept.pdf','oct.pdf','nov.pdf']
    seen = []
    def recover(files, candidates, page_texts):
        seen.append((files,candidates,page_texts))
        return [strong(name, ym) for name,ym in zip(names,['2026-09','2026-10','2026-11'])], [], {'reader':'verified_backup','calls':3}
    monkeypatch.setattr(verified_backup,'read_files',recover)
    result = service.run_scan([(name,b'%PDF-'+name.encode()) for name in names],
        application_id='BTC-Test-verified', business_name='Fictional Example LLC',
        today=dt.date(2026,12,8),test=True)
    assert result['status']=='PASS' and result['next_screen']=='pass'
    assert result['months_found']==['2026-09','2026-10','2026-11']
    assert result['negative_days_average']==0
    assert result['avg_monthly_deposits']==10000
    assert len(result['months'])==3
    assert all(row['source_file'] in names for row in result['months'])
    assert all(row['native_periods_complete'] is False for row in result['months'])
    assert set(seen[0][2]['nov.pdf'])=={1,2,3}
    assert result['is_test'] is True
    assert not llm.extract.called and not vision.read_files.called


@pytest.mark.parametrize('terminal', [False,True])
def test_strong_and_terminal_native_files_never_enter_ai(isolated,monkeypatch,terminal):
    row=strong('native.pdf')
    row.notes=['native original evidence']
    if terminal:
        row.financial_reconciled=False
        row.negative_days_complete=False
        row.confidence=.6
    monkeypatch.setattr(extract,'read_cover_summary_file',lambda *args:[row])
    forbidden=Mock(side_effect=AssertionError('native file sent to AI'))
    monkeypatch.setattr(verified_backup,'read_files',forbidden)
    rows, notes, unreadable, found, usage=extract.scan_files([('native.pdf',b'%PDF-native')],[])
    assert rows==[row] and not forbidden.called
    assert row.native_terminal_conflict is terminal
    assert row.native_periods_complete is (not terminal)
    assert not llm.extract.called and not vision.read_files.called


def test_mixed_pack_preserves_native_source_and_passes_only_weak_source(isolated,monkeypatch):
    native=strong('native.pdf','2026-09');native.notes=['native original evidence']
    monkeypatch.setattr(extract,'read_cover_summary_file',lambda pages,names:
        [native] if pages[0].file=='native.pdf' else None)
    seen=[]
    def recover(files,names,page_texts):
        seen.extend(n for n,_ in files)
        return [strong('weak.pdf','2026-10')],[],{'calls':1}
    monkeypatch.setattr(verified_backup,'read_files',recover)
    rows,*_=extract.scan_files([('native.pdf',b'%PDF-native'),('weak.pdf',b'%PDF-weak')],[])
    assert seen==['weak.pdf']
    assert native in rows and len(rows)==2
    assert native.native_periods_complete is True


@pytest.mark.parametrize('failure',[TimeoutError,ValueError])
def test_provider_failure_is_neutral_and_never_uses_legacy_reader(isolated,monkeypatch,failure):
    monkeypatch.setattr(verified_backup,'read_files',Mock(side_effect=failure('synthetic')))
    result=service.run_scan([('weak.pdf',b'%PDF-weak')],business_name='Fictional Example LLC',
        today=dt.date(2026,12,8),test=True)
    assert result['status']!='PASS'
    assert any('human review' in note for note in result['file_notes'])
    assert not llm.extract.called and not vision.read_files.called


def test_off_source_or_unverified_recovery_cannot_replace_weak_evidence(isolated,monkeypatch):
    wrong=strong('other.pdf')
    weak=strong('weak.pdf');weak.activity_verified=False
    monkeypatch.setattr(verified_backup,'read_files',lambda *args,**kw:([wrong,weak],[],{}))
    rows,*_=extract.scan_files([('weak.pdf',b'%PDF-weak')],[])
    assert len(rows)==1 and rows[0].gross_deposits==123


def test_multiple_real_accounts_remain_conflicting_not_selected(isolated,monkeypatch):
    monkeypatch.setattr(verified_backup,'read_files',lambda *args,**kw:
        ([strong('weak.pdf',account='1234'),strong('weak.pdf',account='5678')],[],{}))
    rows,*_=extract.scan_files([('weak.pdf',b'%PDF-weak')],[])
    assert len(rows)==2
    assert all(any(n.startswith('review conflict:') for n in r.notes) for r in rows)


@pytest.mark.parametrize('average,status',[(15,'PASS'),(16,'FAIL')])
def test_verified_ai_does_not_change_negative_policy(isolated,monkeypatch,average,status):
    monkeypatch.setattr(verified_backup,'read_files',lambda *args,**kw:
        ([strong('weak.pdf',ym,negatives=average) for ym in ['2026-09','2026-10','2026-11']],[],{}))
    result=service.run_scan([('weak.pdf',b'%PDF-weak')],business_name='Fictional Example LLC',
        today=dt.date(2026,12,8),test=True)
    assert result['status']==status
    assert result['negative_days_average']==average


def test_resource_limited_original_is_never_bypassed(isolated,monkeypatch):
    monkeypatch.setattr(extract,'read_pdf_pages',lambda name,*args:
        ([extract.PageText(name,1,'fictional')],['limited.pdf: only first 80 pages read']))
    forbidden=Mock(side_effect=AssertionError('limited input sent to provider'))
    monkeypatch.setattr(verified_backup,'read_files',forbidden)
    rows,*_=extract.scan_files([('limited.pdf',b'%PDF-limited')],[])
    assert not forbidden.called
    assert all(not row.negative_days_complete for row in rows)


def test_different_originals_with_same_name_cannot_share_ai_quotes(isolated,monkeypatch):
    forbidden=Mock(side_effect=AssertionError('ambiguous filenames sent to AI'))
    monkeypatch.setattr(verified_backup,'read_files',forbidden)
    rows,notes,*_=extract.scan_files([('same.pdf',b'%PDF-first'),('same.pdf',b'%PDF-second')],[])
    assert not forbidden.called
    assert any('unique source filenames' in n for n in notes)


def test_one_unverified_account_blocks_complete_file_replacement(isolated,monkeypatch):
    good=strong('weak.pdf',account='1234')
    weak=strong('weak.pdf',account='5678');weak.confidence=.8
    monkeypatch.setattr(verified_backup,'read_files',lambda *args,**kw:([good,weak],[],{}))
    rows,*_=extract.scan_files([('weak.pdf',b'%PDF-weak')],[])
    assert len(rows)==1 and rows[0].gross_deposits==123


def test_health_exposes_only_backup_readiness(isolated,monkeypatch):
    from scanner import api
    health=api.health()
    assert health['verified_backup'] is True
    assert health['version']=='svc-2.6.1'
    assert not any('key' in name.lower() or 'secret' in name.lower() for name in health)


@pytest.mark.parametrize('problem', ['unreadable', 'page_budget', 'reader_timeout', 'unrecognized'])
def test_complete_months_do_not_hide_unread_extra_original(isolated, monkeypatch, problem):
    """Good required months don't prove the contents of a fourth unknown file."""
    files = [(f'{month}.pdf', b'%PDF-' + month.encode())
             for month in ('2026-09', '2026-10', '2026-11')]
    files.append(('extra.pdf', b'%PDF-unknown-extra'))
    original = extract.read_pdf_pages
    def read(name, *args):
        if name != 'extra.pdf':
            return original(name, *args)
        if problem == 'unreadable':
            return [], ['extra.pdf: could not be opened']
        if problem == 'page_budget':
            return [], ['extra.pdf: page budget reached']
        if problem == 'reader_timeout':
            return [], ['extra.pdf: reader timeout (scan budget exhausted)']
        return [extract.PageText(name, 1, 'Unrecognized original document')], []
    monkeypatch.setattr(extract, 'read_pdf_pages', read)
    monkeypatch.setattr(extract, 'read_cover_summary_file', lambda pages, names:
        [strong(pages[0].file, pages[0].file[:-4])] if pages and pages[0].file != 'extra.pdf' else None)
    monkeypatch.setattr(extract, 'split_statements', lambda pages: [])
    monkeypatch.setattr(verified_backup, 'read_files', lambda *args, **kwargs:
        ([], ['Verified AI backup: file requires review'], {'partial': True}))
    result = service.run_scan(files, business_name='Fictional Example LLC',
                              today=dt.date(2026,12,8), test=True)
    assert result['months_found'] == ['2026-09','2026-10','2026-11']
    assert result['status'] == 'REVIEW'
    assert result['next_screen'] == 'review'
    assert result['is_test'] is True


def test_extra_exact_duplicate_bytes_do_not_block_complete_pack(isolated, monkeypatch):
    files = [(f'{month}.pdf', b'%PDF-' + month.encode())
             for month in ('2026-09', '2026-10', '2026-11')]
    files.append(('duplicate.pdf', files[-1][1]))
    monkeypatch.setattr(extract, 'read_cover_summary_file', lambda pages, names:
        [strong(pages[0].file, pages[0].file[:-4])])
    forbidden = Mock(side_effect=AssertionError('native duplicate must not call AI'))
    monkeypatch.setattr(verified_backup, 'read_files', forbidden)
    result = service.run_scan(files, business_name='Fictional Example LLC',
                              today=dt.date(2026,12,8), test=True)
    assert result['status'] == 'PASS'
    assert len(result['months']) == 3
    assert not forbidden.called
