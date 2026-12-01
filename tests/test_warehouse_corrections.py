import json
import pytest
from kinetic.shared import model
from kinetic.accounting import reconciliation
from kinetic.accounting import transactions as storage
from kinetic.shared.auth import active_identity
from kinetic.shared.database import get_table
import lambda_api as api
from test_security_workflows import ORG_A, ORG_B, ADMIN_B, PROJECT_A, SITE_A, database, event, data


def call(path, method='POST', body=None, **identity):
    return api.supply_chain_handler(event(path, method, body, **identity), None)


def receive(qty=20, **extra):
    return data(call('/warehouse/grn', body={'item': 'Steel', 'unit': 'Kg', 'qty': qty,
        'rate': 50, 'date': '2026-11-01', 'requestId': 'correction-receipt-001', **extra}))


def adjustment(item, kind='damage', qty=2, expected=20, request='adjustment-request-001', **extra):
    return call('/warehouse/adjustments', body={'itemId': item['itemId'], 'qty': qty,
        'adjustmentType': kind, 'expectedQuantity': expected, 'reason': 'Physical stock checked',
        'date': '2026-11-02', 'requestId': request, **extra})


def reverse(receipt, request='receipt-reversal-001', **extra):
    return call('/warehouse/grn/' + receipt['warehouseEventId'] + '/reverse', body={
        'reason': 'Receipt entered in error', 'date': '2026-11-02', 'requestId': request,
        'expectedVersion': 0, **extra})


def balance():
    return data(call('/inventory', 'GET'))[0]


def assert_reconciles():
    assert reconciliation.reconcile_stock(active_identity(event('/inventory')), ORG_A)['changes'] == []


@pytest.mark.parametrize('kind,expected', [('damage', 18), ('loss', 18), ('count_decrease', 18), ('count_increase', 22)])
def test_central_corrections_change_central_and_total_once(database, kind, expected):
    receipt = receive()
    saved = data(adjustment(receipt, kind))
    assert saved['reason'] == 'Physical stock checked'
    assert saved['quantityDelta'] == (2 if kind == 'count_increase' else -2)
    assert data(adjustment(receipt, kind))['warehouseEventId'] == saved['warehouseEventId']
    assert adjustment(receipt, kind, qty=3)['statusCode'] == 400
    item = balance()
    assert (item['centralStock'], item['totalStock'], item['deployedStock']) == (expected, expected, 0)
    history = data(call('/warehouse/adjustments', 'GET'))
    assert len(history) == 1 and history[0]['createdBy']
    assert_reconciles()


def test_receipt_reversal_is_one_time_and_preserves_original_receipt(database):
    receipt = receive()
    saved = data(reverse(receipt))
    assert saved['receiptId'] == receipt['warehouseEventId']
    assert saved['quantityDelta'] == -20
    assert data(reverse(receipt))['warehouseEventId'] == saved['warehouseEventId']
    assert reverse(receipt, request='second-reversal-request')['statusCode'] == 409
    original = data(call('/warehouse/grn', 'GET'))[0]
    assert original['qty'] == 20 and original['status'] == 'Reversed'
    assert original['reversalId'] == saved['warehouseEventId']
    assert balance()['totalStock'] == balance()['centralStock'] == 0
    assert_reconciles()


def test_issued_receipt_cannot_be_reversed_until_stock_is_returned(database):
    receipt = receive()
    body = {'item': 'Steel', 'unit': 'Kg', 'qty': 5, 'targetProjectId': PROJECT_A,
            'movementType': 'issue', 'requestId': 'correction-issue-001'}
    data(call('/warehouse/issue-vouchers', body=body))
    assert reverse(receipt)['statusCode'] == 409
    assert adjustment(receipt, qty=16, expected=15)['statusCode'] == 409
    assert data(call('/warehouse/adjustments', 'GET')) == []
    assert data(call('/warehouse/grn', 'GET'))[0].get('status') != 'Reversed'
    data(call('/warehouse/issue-vouchers', body={**body, 'movementType': 'return', 'requestId': 'correction-return-001'}))
    data(reverse(receipt))
    assert balance()['centralStock'] == balance()['totalStock'] == 0
    assert_reconciles()


def test_reversal_of_direct_project_receipt_does_not_remove_central_stock(database):
    receipt = receive(targetProjectId=PROJECT_A)
    data(reverse(receipt))
    stock = balance()
    assert stock['centralStock'] == stock['deployedStock'] == stock['totalStock'] == 0
    assert stock['projectBalances'][0]['receivedQty'] == 0
    assert_reconciles()


def test_adjustments_leave_project_balances_unchanged(database):
    receipt = receive()
    data(call('/warehouse/issue-vouchers', body={'item': 'Steel', 'unit': 'Kg', 'qty': 8,
        'targetProjectId': PROJECT_A, 'requestId': 'correction-issue-001'}))
    data(adjustment(receipt, qty=2, expected=12))
    item = balance()
    assert (item['centralStock'], item['deployedStock'], item['totalStock']) == (10, 8, 18)
    assert item['projectBalances'][0]['quantity'] == 8
    assert_reconciles()


def test_count_increase_can_establish_opening_stock_for_an_empty_catalog_item(database):
    item = data(call('/inventory', body={'name': 'Steel', 'unit': 'Kg'}))
    data(adjustment(item, kind='count_increase', qty=5, expected=0))
    assert balance()['centralStock'] == balance()['totalStock'] == 5
    assert data(call('/warehouse/grn', 'GET')) == []
    assert_reconciles()


def test_reconciliation_repairs_correction_balances_without_erasing_history(database):
    receipt = receive()
    data(adjustment(receipt, qty=3))
    table = get_table('INVENTORY_TABLE')
    table.update_item(Key={'PK': 'ORG#' + ORG_A, 'SK': 'TOTAL#' + receipt['itemId']},
        UpdateExpression='SET quantity = :q', ExpressionAttributeValues={':q': 99})
    identity = active_identity(event('/inventory'))
    reconciliation.reconcile_stock(identity, ORG_A, True)
    assert balance()['totalStock'] == 17
    assert len(data(call('/warehouse/adjustments', 'GET'))) == 1
    assert_reconciles()


@pytest.mark.parametrize('changes', [{'qty': 0}, {'qty': -1}, {'reason': '   '}, {'reason': 'x' * 501},
    {'adjustmentType': 'receipt'}, {'expectedQuantity': 19}, {'itemId': model.new_id('inventory-item')}])
def test_invalid_or_stale_adjustments_do_not_change_stock(database, changes):
    receipt = receive()
    assert adjustment(receipt, **changes)['statusCode'] in {400, 409}
    assert balance()['totalStock'] == 20
    assert data(call('/warehouse/adjustments', 'GET')) == []


def test_reversal_validates_date_version_and_request_identity(database):
    receipt = receive()
    for changes in [{'date': '2026-10-31'}, {'expectedVersion': 5}, {'reason': '   '}]:
        assert reverse(receipt, **changes)['statusCode'] in {400, 409}
    data(reverse(receipt))
    assert reverse(receipt, reason='Different reason')['statusCode'] == 400
    assert_reconciles()


def test_corrections_are_admin_only_and_cannot_cross_organizations(database):
    receipt = receive()
    adjustment_body = {'itemId': receipt['itemId'], 'qty': 1, 'expectedQuantity': 20,
        'adjustmentType': 'loss', 'reason': 'Checked', 'date': '2026-11-02', 'requestId': 'admin-adjustment-001'}
    reversal_body = {'reason': 'Wrong', 'date': '2026-11-02', 'requestId': 'admin-reversal-001', 'expectedVersion': 0}
    for path, body in [('/warehouse/adjustments', adjustment_body), ('/warehouse/grn/' + receipt['warehouseEventId'] + '/reverse', reversal_body)]:
        assert call(path, body=body, sub=ADMIN_B, org=ORG_B)['statusCode'] == 400
        assert call(path, body=body, sub=SITE_A, role='supervisor', query={'projectId': PROJECT_A})['statusCode'] == 403
    assert balance()['totalStock'] == 20


def test_racing_issue_cannot_be_overwritten_by_a_stale_count_adjustment(database, monkeypatch):
    receipt = receive()
    transact = storage.transact
    raced = False
    def race(table, operations):
        nonlocal raced
        if not raced:
            raced = True
            data(call('/warehouse/issue-vouchers', body={'item': 'Steel', 'unit': 'Kg', 'qty': 4,
                'targetProjectId': PROJECT_A, 'requestId': 'racing-issue-001'}))
        return transact(table, operations)
    monkeypatch.setattr(storage, 'transact', race)
    assert adjustment(receipt, qty=2)['statusCode'] == 409
    item = balance()
    assert (item['centralStock'], item['deployedStock'], item['totalStock']) == (16, 4, 20)
    assert data(call('/warehouse/adjustments', 'GET')) == []
    assert_reconciles()


def test_racing_reversals_cannot_remove_a_receipt_twice(database, monkeypatch):
    receipt = receive()
    transact = storage.transact
    raced = False
    def race(table, operations):
        nonlocal raced
        if not raced:
            raced = True
            data(reverse(receipt, request='winning-reversal-001'))
        return transact(table, operations)
    monkeypatch.setattr(storage, 'transact', race)
    assert reverse(receipt, request='losing-reversal-001')['statusCode'] == 409
    assert len(data(call('/warehouse/adjustments', 'GET'))) == 1
    assert balance()['centralStock'] == balance()['totalStock'] == 0
    assert_reconciles()
