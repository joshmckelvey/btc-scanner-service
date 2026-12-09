"""Fictional counted-source grammar and opt-in, read-only private source proof."""
import builtins
import copy
import hashlib
import json
import os
from pathlib import Path
import socket
from types import SimpleNamespace

import pytest

from scanner.counted_source import _cents, read_counted_source_file

NAME = 'Willow Lantern Fabrication LLC'
ACCOUNT = '7439 1026 5628'
PERIOD = 'April 1, 2026 to April 30, 2026'


def table(date, description, amount):
    return f'{date:>21}   {description:<100}{amount:>36}'


COLS = table('Date', 'Description', 'Amount')
FEE_COLS = table('Date', 'Transaction description', 'Amount')
CREDIT1 = table('04/02/26', 'Customer remittance', '100.10')
CREDIT2 = table('04/06/26', 'Second customer remittance', '50.00')
DEBIT1 = table('04/03/26', 'Supplier invoice', '-20.00')
DEBIT2 = table('04/04/26', 'Card purchase reference 7123', '-30.00')
FEE1 = table('04/30/26', 'Service charge', '-8.61')


def fixture():
    summary = [
        'Example Community Bank, N.A.', 'Your Business Workshop Checking',
        'for ' + PERIOD + ' Account number: ' + ACCOUNT, NAME,
        'Account summary', 'Beginning balance on April 1, 2026 -$1.00',
        '# of deposits/credits: 2', 'Deposits and other credits 150.10',
        '# of withdrawals/debits: 3', 'Withdrawals and other debits -50.00',
        '# of items-previous cycle¹: 0', 'Checks -0.00', '# of days in cycle: 30',
        'Service fees -8.61', 'Average ledger balance: $80.00',
        'Ending balance on April 30, 2026 $90.49', 'Other information is available online.',
    ]
    bodies = [summary,
        ['IMPORTANT INFORMATION:', 'BANK DEPOSIT ACCOUNTS', 'Please review your statement promptly.'],
        ['Your checking account', 'Deposits and other credits', COLS, CREDIT1,
         'continued on the next page', 'Learn more about account security online.'],
        ['Deposits and other credits - continued', COLS,
         ' ' * 30 + 'Payment description wrapped across physical pages', CREDIT2,
         'Total deposits and other credits $150.10',
         'Withdrawals and other debits', COLS, DEBIT1,
         'Card account # XXXX XXXX XXXX 7123', 'continued on the next page'],
        ['Withdrawals and other debits - continued', COLS, DEBIT2,
         'Subtotal for card account # XXXX XXXX XXXX 7123 -$30.00',
         'Total withdrawals and other debits -$50.00', 'Service fees',
         'Your fee information is shown below.', 'Total Overdraft fees $0.00 $0.00',
         'Total NSF: Returned Item fees $0.00 $0.00', 'continued on the next page'],
        ['Service fees - continued', 'The prior monthly fee was waived for the period ending 03/31/26.',
         FEE_COLS, FEE1, 'Total service fees -$8.61',
         'Note your Ending Balance already reflects the subtraction of Service Fees.',
         'Daily ledger balances', 'Date Balance ($) Date Balance($) Date Balance ($)',
         '04/01 -1.00 04/03 79.10 04/06 99.10', '04/02 99.10 04/04 49.10 04/30 90.49'],
        ['This page intentionally left blank'],
    ]
    pages = []
    for i, body in enumerate(bodies, 1):
        if i > 1:
            header = NAME + ' ! Account # ' + ACCOUNT + ' ! ' + PERIOD
            if body[0] == 'Your checking account':
                body = [body[0], header] + body[1:]
            else:
                body = [header] + body
        lines = body + [f'Page {i} of {len(bodies)}']
        pages.append(SimpleNamespace(file='arbitrary-name.pdf', page=i,
            text='\n'.join(lines), layout='\n'.join(lines), ocr=False))
    return pages


def replace(pages, page, old, new):
    assert old in pages[page].layout
    pages[page].layout = pages[page].layout.replace(old, new)
    pages[page].text = pages[page].layout


def terminal(pages):
    result = read_counted_source_file(pages, [NAME])
    assert result is not None and len(result) == 1
    r = result[0]
    assert r.native_terminal_conflict
    assert r.financial_reconciled is False and r.activity_verified is False
    assert not r.negative_days_complete and r.negative_days is None
    assert r.native_counted_source_evidence['source_verified'] is False
    return r


def test_full_fictional_source_proof():
    r = read_counted_source_file(fixture(), [NAME])[0]
    assert not r.native_terminal_conflict, r.notes
    assert (r.month, r.gross_deposits, r.deposit_count, r.negative_days) == ('2026-04', 150.10, 2, 1)
    assert r.financial_reconciled and r.activity_verified and r.negative_days_complete
    assert r.confidence == .95 and r.account_type == 'business' and r.holder_text_match == 'yes'
    assert r.bank == 'Example Community Bank, N.A.' and r.last4 == '5628'
    assert r.period_start == '2026-04-01' and r.period_end == '2026-04-30'
    assert r.beginning_balance == -1 and r.ending_balance == 90.49
    assert r.native_counted_source_evidence['posting_counts'] == [2, 2, 1]
    assert r.native_counted_source_evidence['actual_calendar_days'] == 30
    assert r.native_counted_source_evidence['printed_balance_count'] == 6


@pytest.mark.parametrize('token,cents', [('1.00', 100), ('-1.00', -100), ('$1.00', 100),
    ('-$1.00', -100), ('1,234.56-', -123456), ('(1,234.56)', -123456), ('-0.00', 0)])
def test_integer_signed_cents(token, cents):
    assert _cents(token) == cents


@pytest.mark.parametrize('token', ['1.001', '1,23.00', '--1.00', '1.00x', '(1.00)-', '1.0'])
def test_malformed_cents_rejected(token):
    with pytest.raises(ValueError):
        _cents(token)


@pytest.mark.parametrize('mutation', [
    'omitted_credit', 'omitted_debit', 'omitted_fee', 'duplicate_credit', 'same_value_duplicate_debit',
    'duplicate_fee', 'canceling_rows', 'wrong_credit_count', 'wrong_debit_count', 'debit_count_excludes_fee',
    'wrong_credit_summary', 'wrong_debit_summary', 'wrong_fee_summary', 'wrong_opening', 'wrong_closing',
    'wrong_daily', 'missing_daily', 'duplicate_daily', 'outside_daily', 'wrong_total', 'missing_total',
    'missing_summary', 'missing_summary_row', 'duplicate_summary', 'unsigned_debit', 'unsigned_fee',
    'negative_credit', 'invalid_date', 'outside_posting', 'malformed_posting_date', 'unparsed_amount',
    'misaligned_amount', 'extra_account', 'extra_same_account', 'extra_page_account', 'wrong_page_account',
    'wrong_page_period', 'wrong_page_title', 'missing_header', 'missingpage', 'duplicatepage', 'reorderedpage',
    'extra_page', 'bad_printed_number', 'bad_printed_total', 'missing_footer', 'ocr', 'no_layout',
    'cross_file', 'duplicate_section', 'missing_continued', 'unmarked_continuation', 'extra_dated_in_prose',
    'extra_dated_after_continue', 'extra_dated_blank_page', 'extra_dated_disclosure', 'malformed_daily',
    'wrong_card_subtotal', 'missing_card_subtotal', 'wrong_card_identity', 'nonzero_checks', 'wrong_days',
    'partial_period', 'duplicate_counts', 'extra_summary_on_page', 'extra_nonfinancial_page',
])
def test_mutations_fail_closed(mutation):
    p = fixture()
    if mutation == 'omitted_credit': replace(p, 3, CREDIT2, '')
    elif mutation == 'omitted_debit': replace(p, 4, DEBIT2, '')
    elif mutation == 'omitted_fee': replace(p, 5, FEE1, '')
    elif mutation == 'duplicate_credit': replace(p, 3, CREDIT2, CREDIT2+'\n'+CREDIT2)
    elif mutation == 'same_value_duplicate_debit': replace(p, 4, DEBIT2, DEBIT2+'\n'+DEBIT2)
    elif mutation == 'duplicate_fee': replace(p, 5, FEE1, FEE1+'\n'+FEE1)
    elif mutation == 'canceling_rows':
        replace(p, 3, CREDIT2, CREDIT2+'\n'+table('04/06/26','Extra credit','10.00'))
        replace(p, 3, DEBIT1, DEBIT1+'\n'+table('04/06/26','Extra debit','-10.00'))
    elif mutation == 'wrong_credit_count': replace(p, 0, 'deposits/credits: 2','deposits/credits: 3')
    elif mutation == 'wrong_debit_count': replace(p, 0, 'withdrawals/debits: 3','withdrawals/debits: 4')
    elif mutation == 'debit_count_excludes_fee': replace(p, 0, 'withdrawals/debits: 3','withdrawals/debits: 2')
    elif mutation == 'wrong_credit_summary': replace(p, 0, 'credits 150.10','credits 150.11')
    elif mutation == 'wrong_debit_summary': replace(p, 0, 'debits -50.00','debits -50.01')
    elif mutation == 'wrong_fee_summary': replace(p, 0, 'fees -8.61','fees -8.60')
    elif mutation == 'wrong_opening': replace(p, 0, '2026 -$1.00','2026 -$1.01')
    elif mutation == 'wrong_closing': replace(p, 0, '2026 $90.49','2026 $90.48')
    elif mutation == 'wrong_daily': replace(p, 5, '04/03 79.10','04/03 79.11')
    elif mutation == 'missing_daily': replace(p, 5, '04/03 79.10','')
    elif mutation == 'duplicate_daily': replace(p, 5, '04/03 79.10','04/03 79.10 04/03 79.10')
    elif mutation == 'outside_daily': replace(p, 5, '04/03 79.10','05/03 79.10')
    elif mutation == 'wrong_total': replace(p, 3, 'credits $150.10','credits $150.11')
    elif mutation == 'missing_total': replace(p, 3, 'Total deposits and other credits $150.10','')
    elif mutation == 'missing_summary': replace(p, 0, 'Account summary','Overview')
    elif mutation == 'missing_summary_row': replace(p, 0, 'Checks -0.00','')
    elif mutation == 'duplicate_summary': replace(p, 0, 'Account summary','Account summary\nAccount summary')
    elif mutation == 'unsigned_debit': replace(p, 4, DEBIT2, table('04/04/26','Card purchase reference 7123','30.00'))
    elif mutation == 'unsigned_fee': replace(p, 5, FEE1, table('04/30/26','Service charge','8.61'))
    elif mutation == 'negative_credit': replace(p, 3, CREDIT2, table('04/06/26','Second customer remittance','-50.00'))
    elif mutation == 'invalid_date': replace(p, 3, '04/06/26','04/31/26')
    elif mutation == 'outside_posting': replace(p, 3, '04/06/26','03/06/26')
    elif mutation == 'malformed_posting_date': replace(p, 3, '04/06/26','04/06')
    elif mutation == 'unparsed_amount': replace(p, 3, CREDIT2,CREDIT2+' junk')
    elif mutation == 'misaligned_amount': replace(p, 3,CREDIT2,CREDIT2.replace('50.00','         50.00'))
    elif mutation == 'extra_account': replace(p, 3, COLS,COLS+'\nAccount number: 6677 8899 0011')
    elif mutation == 'extra_same_account': replace(p, 3, COLS,COLS+'\nAccount number: '+ACCOUNT)
    elif mutation == 'extra_page_account': replace(p, 6, 'This page intentionally left blank','This page intentionally left blank\nAccount # 667788990011')
    elif mutation == 'wrong_page_account': replace(p, 4, ACCOUNT,'7439 1026 5629')
    elif mutation == 'wrong_page_period': replace(p, 4,PERIOD,'April 1, 2026 to April 29, 2026')
    elif mutation == 'wrong_page_title': replace(p, 4,NAME,'Another Workshop LLC')
    elif mutation == 'missing_header': replace(p,4,NAME+' ! Account # '+ACCOUNT+' ! '+PERIOD,'')
    elif mutation == 'missingpage': del p[6]
    elif mutation == 'duplicatepage': p.insert(4,copy.deepcopy(p[4]))
    elif mutation == 'reorderedpage': p[3],p[4]=p[4],p[3]
    elif mutation == 'extra_page': p.append(SimpleNamespace(file=p[0].file,page=8,layout='Page 8 of 8',text='',ocr=False))
    elif mutation == 'bad_printed_number': replace(p,4,'Page 5 of 7','Page 4 of 7')
    elif mutation == 'bad_printed_total': replace(p,4,'Page 5 of 7','Page 5 of 8')
    elif mutation == 'missing_footer': replace(p,4,'Page 5 of 7','')
    elif mutation == 'ocr': p[3].ocr=True
    elif mutation == 'no_layout': p[3].layout=''
    elif mutation == 'cross_file': p[3].file='different.pdf'
    elif mutation == 'duplicate_section': replace(p,3,'Withdrawals and other debits\n','Deposits and other credits\n')
    elif mutation == 'missing_continued': replace(p,3,'credits - continued','credits')
    elif mutation == 'unmarked_continuation': replace(p,2,'continued on the next page','')
    elif mutation == 'extra_dated_in_prose': replace(p,5,'The prior monthly fee was waived for the period ending 03/31/26.','04/01/26 invisible posting -1.00')
    elif mutation == 'extra_dated_after_continue': replace(p,2,'Learn more about account security online.',table('04/01/26','Hidden posting','1.00'))
    elif mutation == 'extra_dated_blank_page': replace(p,6,'This page intentionally left blank','This page intentionally left blank\n'+CREDIT1)
    elif mutation == 'extra_dated_disclosure': replace(p,1,'Please review your statement promptly.',CREDIT1)
    elif mutation == 'malformed_daily': replace(p,5,'04/03 79.10','04/03 79.1')
    elif mutation == 'wrong_card_subtotal': replace(p,4,'7123 -$30.00','7123 -$30.01')
    elif mutation == 'missing_card_subtotal': replace(p,4,'Subtotal for card account # XXXX XXXX XXXX 7123 -$30.00','')
    elif mutation == 'wrong_card_identity': replace(p,4,'7123 -$30.00','7124 -$30.00')
    elif mutation == 'nonzero_checks': replace(p,0,'Checks -0.00','Checks -1.00')
    elif mutation == 'wrong_days': replace(p,0,'days in cycle: 30','days in cycle: 31')
    elif mutation == 'partial_period': replace(p,0,'for April 1,','for April 2,')
    elif mutation == 'duplicate_counts': replace(p,6,'This page intentionally left blank','# of deposits/credits: 2')
    elif mutation == 'extra_summary_on_page': replace(p,6,'This page intentionally left blank','Account summary')
    elif mutation == 'extra_nonfinancial_page': replace(p,6,'This page intentionally left blank','New unexpected attachment')
    else: raise AssertionError(mutation)
    terminal(p)


@pytest.mark.parametrize('page', [0, 4])
def test_footer_cannot_discard_a_posting(page):
    p=fixture()
    replace(p,page,f'Page {page+1} of 7',f'04/04/26 Invisible debit -30.00 Page {page+1} of 7')
    terminal(p)


def test_zero_fee_source_without_invented_fee_date():
    p=fixture()
    replace(p,0,'withdrawals/debits: 3','withdrawals/debits: 2')
    replace(p,0,'Service fees -8.61','Service fees -0.00')
    replace(p,0,'2026 $90.49','2026 $99.10')
    replace(p,5,FEE_COLS+'\n'+FEE1+'\nTotal service fees -$8.61','')
    replace(p,5,'04/30 90.49','04/30 99.10')
    r=read_counted_source_file(p,[NAME])[0]
    assert r.financial_reconciled, r.notes
    assert r.native_counted_source_evidence['posting_counts']==[2,2,0]


def test_same_value_occurrences_are_never_deduplicated():
    p=fixture()
    # Two separate printed rows with identical date/description/amount need both
    # occurrences in the count, gross total and daily ledger, not a set/dict key.
    replace(p,3,CREDIT2,CREDIT2+'\n'+CREDIT2)
    replace(p,3,'credits $150.10','credits $200.10')
    replace(p,0,'deposits/credits: 2','deposits/credits: 3')
    replace(p,0,'credits 150.10','credits 200.10')
    replace(p,0,'2026 $90.49','2026 $140.49')
    replace(p,5,'04/06 99.10','04/06 149.10')
    replace(p,5,'04/30 90.49','04/30 140.49')
    r=read_counted_source_file(p,[NAME])[0]
    assert r.financial_reconciled, r.notes
    assert r.native_counted_source_evidence['posting_counts']==[3,2,1]


def test_daily_ledger_continues_across_physical_pages():
    p=fixture()
    replace(p,5,'04/02 99.10 04/04 49.10 04/30 90.49','continued on the next page')
    replace(p,6,'This page intentionally left blank',
        'Daily ledger balances - continued\nDate Balance ($) Date Balance ($)\n04/02 99.10 04/04 49.10 04/30 90.49')
    r=read_counted_source_file(p,[NAME])[0]
    assert r.financial_reconciled and r.negative_days==1, r.notes


@pytest.mark.parametrize('row', [
    'Account Number 112233445566', 'Account No. 112233445566',
    'Additional period April 1, 2026 to April 30, 2026',
])
def test_extra_unclassified_identity_in_fee_narrative(row):
    p=fixture()
    replace(p,5,'The prior monthly fee was waived for the period ending 03/31/26.',row)
    terminal(p)


def test_missing_account_or_name_is_not_inferred_from_filename():
    p=fixture()
    for page in p:
        page.file='Willow-Lantern-Fabrication-business-743910265628-April-2026.pdf'
    replace(p,0,ACCOUNT,'XXXX XXXX XXXX')
    terminal(p)


def test_transaction_payee_is_not_institution_title_or_product():
    p=fixture()
    replace(p,3,CREDIT2,table('04/06/26','Other Bank personal account','50.00'))
    r=read_counted_source_file(p,['Other Bank'])[0]
    assert r.financial_reconciled and r.holder_text_match=='no'
    assert r.bank=='Example Community Bank, N.A.' and r.account_type=='business'


def test_unrelated():
    assert read_counted_source_file([],[]) is None
    assert read_counted_source_file([SimpleNamespace(layout='unrelated',text='unrelated')],[]) is None


def test_no_io_or_provider_calls(monkeypatch):
    p=fixture()
    def forbidden(*args,**kwargs):
        raise AssertionError('no I/O or provider use permitted')
    monkeypatch.setattr(builtins,'open',forbidden)
    monkeypatch.setattr(socket,'socket',forbidden)
    monkeypatch.setattr(socket,'create_connection',forbidden)
    r=read_counted_source_file(p,[NAME])[0]
    assert r.financial_reconciled, r.notes


def _positioned(page):
    """Same deterministic native positioning contract; avoids extract import cycle."""
    rows=[]
    for word in sorted(page.get_text('words'),key=lambda w:(w[1],w[0])):
        if not rows or abs(word[1]-rows[-1][0][1])>2:
            rows.append([word])
        else:
            rows[-1].append(word)
    lines=[]
    for words in rows:
        line=''
        for word in sorted(words,key=lambda w:w[0]):
            col=max(0,round(word[2]/3)-len(word[4]))
            if line:
                col=max(col,len(line)+1)
            line+=' '*max(0,col-len(line))+word[4]
        lines.append(line)
    return '\n'.join(lines)


def test_optional_private_originals_read_only(monkeypatch):
    input_path=os.environ.get('COUNTED_SOURCE_PRIVATE_INPUT')
    if not input_path:
        pytest.skip('private immutable originals opt-in only')
    import pymupdf
    manifest=json.loads(Path(input_path).read_text())
    def forbidden(*args,**kwargs):
        raise AssertionError('provider/network access forbidden')
    monkeypatch.setattr(socket,'socket',forbidden)
    monkeypatch.setattr(socket,'create_connection',forbidden)
    rows=[]
    for file in manifest['files']:
        blob=Path(file['path']).read_bytes()
        assert hashlib.sha256(blob).hexdigest()==file['sha256']
        with pymupdf.open(stream=blob,filetype='pdf') as doc:
            pages=[SimpleNamespace(file='neutral-source.pdf',page=i+1,layout=_positioned(page),
                    text=page.get_text(),ocr=False) for i,page in enumerate(doc)]
        r=read_counted_source_file(pages,[manifest['business']])[0]
        assert r.financial_reconciled and r.activity_verified and r.negative_days_complete, r.notes
        assert r.holder_text_match=='yes' and r.account_type=='business'
        rows.append(r)
        assert hashlib.sha256(Path(file['path']).read_bytes()).hexdigest()==file['sha256']
    # Expected results are external independent truth; no private sources are copied.
    truth=json.loads(Path(input_path).with_name('decision.json').read_text())
    assert {r.month:r.negative_days for r in rows}=={r['month']:r['days'] for r in truth['negativeDaysByMonth']}
    assert sum(round(r.gross_deposits*100) for r in rows)/100/len(rows)==truth['averageMonthlyDeposits']
    assert all(r.native_counted_source_evidence['actual_calendar_days'] in (28,29,30,31) for r in rows)


def test_uncounted_family_with_shared_daily_label_is_unrelated():
    text = ('Example Bank\nBusiness Checking\nExample LLC\nAccount Number: 12345678\n'
            'for April 1, 2026 to April 30, 2026\nAccount summary\n'
            'Deposits and other credits\n150.10\nDaily ledger balances\n04/01 100.00')
    p = SimpleNamespace(file='unrelated.pdf', page=1, text=text, layout=text, ocr=False)
    assert read_counted_source_file([p], [NAME]) is None


def test_both_count_labels_missing_from_counted_family_remains_terminal():
    p = fixture()
    replace(p, 0, '# of deposits/credits: 2', '')
    replace(p, 0, '# of withdrawals/debits: 3', '')
    terminal(p)


@pytest.mark.parametrize('header', [
    'Acct. No. 667788990011', 'Acct No: 667788990011', 'Account ending in 0011',
    'Account ending 0011', 'Account No. 667788990011', 'ACCOUNT # 667788990011',
])
def test_alternate_extra_account_headers_cannot_hide_in_fee_prose(header):
    p = fixture()
    replace(p, 4, 'Your fee information is shown below.', header+'\nNo transactions this period')
    terminal(p)
