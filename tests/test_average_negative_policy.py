"""Pure invented rows; no documents, models, network or database."""
from dataclasses import replace
import pytest
from scanner.rules import decide
from test_duplicate_resolution_recovery import pack, TODAY

@pytest.mark.parametrize('counts,expected', [
    ([4,6,8,11], 'PASS'), ([31,0,0,0], 'PASS'), ([10,10,10,10], 'PASS'),
    ([15,15,15,15], 'PASS'), ([30,30,0,0], 'PASS'), ([31,30,0,0], 'FAIL'),
    ([16,15,15,15], 'FAIL'), ([16,16,16,16], 'FAIL'),
    ([11,0,0], 'PASS'), ([15,15,15], 'PASS'), ([30,15,0], 'PASS'),
    ([16,15,15], 'FAIL'), ([20,20,6], 'FAIL'),
])
def test_average_of_actual_selected_months(counts, expected):
    rows = [replace(row, negative_days=count) for row, count in zip(pack()[-len(counts):], counts)]
    result = decide(rows, TODAY, [])
    assert result.status == expected
    assert result.detail['negative_days_average'] == sum(counts) / len(counts)
    assert result.detail['negative_days_total'] == sum(counts)

@pytest.mark.parametrize('minimum,expected', [(14, 'REVIEW'), (15, 'REVIEW'), (16, 'FAIL')])
def test_native_printed_minima_only_prove_average_failure(minimum, expected):
    rows = [replace(row, negative_days=minimum, negative_days_complete=False,
                    negative_days_verified_minimum=minimum,
                    notes=['printed category credits/debits/net reconcile to the cent',
                           'daily balances incomplete/unknown; negative-day coverage unverified'])
            for row in pack()]
    result = decide(rows, TODAY, [])
    assert result.status == expected
    assert result.detail['negative_days_average'] is None
    assert result.detail['negative_days_total'] is None
    assert result.detail['negative_days_complete'] is False

def test_unknown_oldest_is_not_divided_as_zero():
    rows = pack(negative_days=15)
    rows[0] = replace(rows[0], negative_days=None, negative_days_complete=False)
    result = decide(rows, TODAY, [])
    assert result.status == 'REVIEW' and result.detail['negative_days_average'] is None

def test_extra_nonwindow_month_cannot_dilute_average():
    from test_duplicate_resolution_recovery import record
    result = decide(pack(negative_days=16) + [record('2026-06', negative_days=0)], TODAY, [])
    assert result.status == 'FAIL' and result.detail['negative_days_average'] == 16
