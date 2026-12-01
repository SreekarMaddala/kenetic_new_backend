"""Group instalments remain original-month liabilities until fully paid."""
from decimal import Decimal
import pytest
from kinetic.accounting import reconciliation
from kinetic.domains.payroll import settlement as payroll_settlement
from kinetic.shared.auth import Identity
from kinetic.shared.database import get_table
import lambda_api as api
from test_model import app_database, data
from test_named_gang_advances import setup, payroll, advance, balance, attend, PATH


def payment(cycle, gang, amount, request='partial-payment-001', **changes):
    return {'month': cycle['month'], 'expectedCreatedAt': cycle['createdAt'], 'settlementGroup': gang['gangId'],
            'paymentAmount': amount, 'requestId': request, 'reference': request,
            'expectedSettlementRevision': cycle.get('settlementRevision', 0), **changes}


def test_half_payment_carries_to_future_months_and_final_payment_deducts_advances_once(app_database):
    db = app_database
    call = db[0]
    pid, gang, members = setup(db)
    data(advance(db, pid, gang))
    cycle = payroll(db, pid)
    endpoint = f'/projects/{pid}/payroll'
    body = payment(cycle, gang, 200)
    first = data(call(api.governance_handler, endpoint + '/disburse', 'POST', body))
    assert first['status'] == 'Partially Paid' and first['paidAmount'] == 200
    assert first['paidGroups'] == {}
    assert first['groupPayments'][gang['gangId']]['amount'] == 200
    assert first['staff'] == cycle['staff']
    assert sum(member['payrollPaid'] for member in first['memberPayments'].values()) == 200
    assert sum(member['settlementNet'] - member['payrollPaid'] for member in first['memberPayments'].values()) == 200
    assert data(call(api.governance_handler, endpoint + '/disburse', 'POST', body))['paidAmount'] == 200
    assert call(api.governance_handler, endpoint + '/2026-10', 'DELETE')['statusCode'] == 400
    summaries = [data(call(api.workforce_handler, PATH + '/' + member['workerId'],
                      query={'projectId': pid, 'month': '2026-10'}))['summary'] for member in members]
    assert sum(summary['payrollPaid'] for summary in summaries) == 200
    assert sum(summary['outstanding'] for summary in summaries) == 200
    assert balance(db, gang)['reserved'] == 1000
    before_generation = data(call(api.governance_handler, endpoint, query={'month': '2026-11', 'includeArrears': 'true'}))
    assert [row['month'] for row in before_generation] == ['2026-10']
    assert data(call(api.governance_handler, endpoint, query={'month': '2026-11'})) == []
    attend(db, pid, members, day='2026-11-04')
    november = payroll(db, pid, month='2026-11')
    assert november['amount'] == 1400
    carried = data(call(api.governance_handler, endpoint, query={'month': '2026-11', 'includeArrears': 'true'}))
    assert [row['month'] for row in carried] == ['2026-10', '2026-11']
    assert data(call(api.governance_handler, endpoint + '/disburse', 'POST', body))['paidAmount'] == 200
    final = data(call(api.governance_handler, endpoint + '/disburse', 'POST', payment(first, gang, 200, 'partial-payment-002')))
    assert final['status'] == 'Paid' and final['paidAmount'] == 400
    assert balance(db, gang)['reserved'] == 0 and balance(db, gang)['recovered'] == 1000
    assert data(call(api.governance_handler, endpoint + '/disburse', 'POST', payment(first, gang, 200, 'partial-payment-002')))['paidAmount'] == 400
    assert [row['month'] for row in data(call(api.governance_handler, endpoint, query={'month': '2026-11', 'includeArrears': 'true'}))] == ['2026-11']
    assert data(call(api.projects_handler, '/projects/' + pid))['spent'] == 1400
    ledger = data(call(api.projects_handler, '/projects/' + pid + '/spending'))
    assert sum(row['amount'] for row in ledger if row['source'] == 'Payroll Settlement') == 400
    actor = Identity(db[2], db[1], frozenset({'operations_admin'}))
    assert reconciliation.reconcile(actor, db[1], pid)['changes'] == []


@pytest.mark.parametrize('amount', [0, -1, 1401, 100.001, True])
def test_invalid_payment_amounts_do_not_post_cash(app_database, amount):
    db = app_database
    pid, gang, _ = setup(db)
    cycle = payroll(db, pid)
    endpoint = f'/projects/{pid}/payroll'
    assert db[0](api.governance_handler, endpoint + '/disburse', 'POST', payment(cycle, gang, amount))['statusCode'] == 400
    saved = data(db[0](api.governance_handler, endpoint, query={'month': cycle['month']}))[0]
    assert saved['paidAmount'] == 0 and saved['status'] == 'Pending'
    assert data(db[0](api.projects_handler, '/projects/' + pid))['spent'] == 0


def test_request_reuse_and_stale_balances_are_rejected(app_database):
    db = app_database
    pid, gang, _ = setup(db)
    cycle = payroll(db, pid)
    endpoint = f'/projects/{pid}/payroll/disburse'
    first = payment(cycle, gang, 700)
    saved = data(db[0](api.governance_handler, endpoint, 'POST', first))
    for change in ({'paymentAmount': 600}, {'reference': 'different'}, {'requestId': 'new-stale-request'},
                   {'requestId': 'staff-payment-001', 'settlementGroup': 'staff'},
                   {'requestId': 'all-payment-0001', 'settlementGroup': 'all'}):
        assert db[0](api.governance_handler, endpoint, 'POST', {**first, **change})['statusCode'] == 400
    assert db[0](api.governance_handler, endpoint, 'POST', payment(saved, gang, 701, 'overpayment-001'))['statusCode'] == 400
    assert data(db[0](api.projects_handler, '/projects/' + pid))['spent'] == 700
    # The original full-settlement endpoint pays only the outstanding remainder.
    final = data(db[0](api.governance_handler, endpoint, 'POST', {
        'month': cycle['month'], 'reference': 'remaining-balance', 'expectedCreatedAt': cycle['createdAt'], 'settlementGroup': 'all'}))
    assert final['paidAmount'] == 1400 and final['status'] == 'Paid'


def test_currency_apportionment_never_loses_or_duplicates_a_paise():
    cycle = {'groupPayments': {'g1': {'amount': Decimal('0.01')}}}
    members = [{'labourId': key, 'gangId': 'g1', 'net': Decimal('0.01')} for key in ('a', 'b', 'c')]
    details = payroll_settlement.payment_details(cycle, members)
    assert sum(row['payrollPaid'] for row in details.values()) == Decimal('0.01')
    assert sum(row['settlementNet'] - row['payrollPaid'] for row in details.values()) == Decimal('0.02')


def test_concurrent_payment_cannot_overwrite_a_newer_balance(app_database, monkeypatch):
    from kinetic.accounting import transactions as storage
    db = app_database
    pid, gang, _ = setup(db)
    cycle = payroll(db, pid)
    original = storage.transact
    def raced(table, operations):
        if any(op.get('Put', {}).get('Item', {}).get('entityType') == 'payroll-settlement' for op in operations):
            table.update_item(Key={'PK': cycle['PK'] if 'PK' in cycle else f'ORG#{db[1]}#PROJECT#{pid}', 'SK': 'PAYROLL#' + cycle['month']},
                              UpdateExpression='SET settlementRevision = :revision', ExpressionAttributeValues={':revision': 1})
        return original(table, operations)
    monkeypatch.setattr(storage, 'transact', raced)
    response = db[0](api.governance_handler, f'/projects/{pid}/payroll/disburse', 'POST', payment(cycle, gang, 700))
    assert response['statusCode'] == 409
    saved = get_table('PAYROLL_TABLE').get_item(Key={'PK': f'ORG#{db[1]}#PROJECT#{pid}', 'SK': 'PAYROLL#' + cycle['month']})['Item']
    assert saved['paidAmount'] == 0
    assert data(db[0](api.projects_handler, '/projects/' + pid))['spent'] == 0
