"""End-to-end custody, stock conservation, recovery and authorization checks."""
import itertools
import json
from test_security_workflows import database, data, event, ORG_A, ORG_B, PROJECT_A, PROJECT_B, ADMIN_B, SITE_A
from test_material_tracking import call, receive
from kinetic.accounting import reconciliation
from kinetic.shared.auth import active_identity
from kinetic.shared.database import get_table
import lambda_api as api

sequence = itertools.count()


def flow(operation, qty=None, **fields):
    actor = fields.pop('actor', {})
    body = {'projectId': PROJECT_A, 'materialOperation': operation,
            'date': '2026-12-05', 'requestId': f'material-flow-{next(sequence):08d}', **fields}
    if qty is not None:
        body['qty'] = qty
    return call('/supervisor/materials/grn', 'POST', body, handler=api.field_operations_handler, **actor)


def snapshot(**actor):
    return data(call('/supervisor/materials/stock', handler=api.field_operations_handler,
                     query={'projectId': PROJECT_A, 'view': 'flow'}, **actor))


def setup_dispatch(qty=12):
    item = receive()
    dispatched = data(flow('dispatch', qty, itemId=item['itemId'], receivedBy='Site supervisor'))
    return item, dispatched


def receive_all():
    item, dispatched = setup_dispatch()
    transfer = snapshot()['transfers'][0]
    inventory = data(call('/inventory'))[0]
    assert inventory['inTransitStock'] == 12 and inventory['deployedStock'] == 0
    data(flow('receive', 12, transferId=transfer['transferId'], expectedVersion=transfer['version'], receivedBy='Site supervisor'))
    return item


def contractor():
    handler = api.project_commercial_handler
    registry = data(call('/subcontractors', 'POST', {'name': 'Plumbing contractor', 'contactPerson': 'Ravi', 'trade': 'Plumbing'}, handler=handler))
    return data(call(f'/projects/{PROJECT_A}/subcontractors', 'POST', {
        'registryId': registry['subcontractorId'], 'scopeOfWork': 'Plumbing', 'contractValue': 1000}, handler=handler))


def test_receipt_custody_consumption_returns_and_recovery_conserve_stock(database):
    item = receive_all()
    assigned = contractor()
    data(flow('issue', 6, itemId=item['itemId'], recipientType='Subcontractor', contractorId=assigned['subcontractorId'],
              recoveryMode='Recoverable', recoveryRate=10, receivedBy='Ravi', purpose='Plumbing', location='Block A'))
    data(flow('issue', 3, itemId=item['itemId'], recipientType='Company', receivedBy='Company supervisor', purpose='Own work', location='Block B'))
    state = snapshot()
    assert (state['stock'][0]['quantity'], state['stock'][0]['heldQty'], state['stock'][0]['receivedQty']) == (3, 9, 12)
    sub = next(lot for lot in state['holdings'] if lot['recipientType'] == 'Subcontractor')
    company = next(lot for lot in state['holdings'] if lot['recipientType'] == 'Company')
    data(flow('consume', 4, holdingId=sub['holdingId'], expectedVersion=sub['version'], receivedBy='Ravi'))
    sub = next(lot for lot in snapshot()['holdings'] if lot['holdingId'] == sub['holdingId'])
    data(flow('return', 2, holdingId=sub['holdingId'], expectedVersion=sub['version'], receivedBy='Store keeper'))
    data(flow('consume', 2, holdingId=company['holdingId'], expectedVersion=company['version'], receivedBy='Supervisor'))
    company = next(lot for lot in snapshot()['holdings'] if lot['holdingId'] == company['holdingId'])
    data(flow('damage', 1, holdingId=company['holdingId'], expectedVersion=company['version'], receivedBy='Supervisor', reason='Broken during handling'))
    data(flow('return_warehouse', 1, itemId=item['itemId'], receivedBy='Warehouse keeper'))
    state = snapshot()
    stock = state['stock'][0]
    assert (stock['quantity'], stock['usedQty'], stock['heldQty'], stock['damagedQty'], stock['returnedQty'], stock['receivedQty']) == (4, 6, 0, 1, 1, 12)
    sub = next(lot for lot in state['holdings'] if lot['recipientType'] == 'Subcontractor')
    assert sub['pendingRecoveryAmount'] == 40  # Returned material is not recoverable.
    data(flow('approve_recovery', 3, holdingId=sub['holdingId'], expectedVersion=sub['version'], reason='Agreed rate verified', reference='Settlement review 1'))
    recovery = snapshot()['recoveries'][0]
    assert recovery['amount'] == 30
    analysis = data(call('/subcontractors/analytics', handler=api.project_commercial_handler))[0]
    assert analysis['approvedMaterialRecovery'] == 30
    assert analysis['pendingMaterialRecovery'] == 10
    assert analysis['totalPaid'] == 0
    data(flow('reverse_recovery', recoveryId=recovery['recoveryId'], expectedVersion=recovery['version'], reason='Review cancelled', reference='Settlement review 2'))
    assert snapshot()['recoveries'][0]['status'] == 'Reversed'
    assert reconciliation.reconcile_stock(active_identity(event('/inventory')), ORG_A)['changes'] == []
    inventory = data(call('/inventory'))[0]
    assert (inventory['centralStock'], inventory['totalStock']) == (9, 13)


def test_partial_receipt_and_cancel_return_only_unreceived_stock(database):
    item, dispatched = setup_dispatch()
    transfer = snapshot()['transfers'][0]
    data(flow('receive', 5, transferId=transfer['transferId'], expectedVersion=transfer['version'], receivedBy='Supervisor'))
    assert flow('receive', 1, transferId=transfer['transferId'], expectedVersion=transfer['version'], receivedBy='Supervisor')['statusCode'] == 409
    transfer = snapshot()['transfers'][0]
    assert flow('receive', 8, transferId=transfer['transferId'], expectedVersion=transfer['version'], receivedBy='Supervisor')['statusCode'] == 409
    data(flow('cancel_dispatch', 7, transferId=transfer['transferId'], expectedVersion=transfer['version'], receivedBy='Warehouse keeper'))
    assert snapshot()['transfers'][0]['remainingQty'] == 0
    assert snapshot()['stock'][0]['quantity'] == 5
    assert reconciliation.reconcile_stock(active_identity(event('/inventory')), ORG_A)['changes'] == []


def test_issues_are_project_scoped_idempotent_and_cannot_overdraw(database):
    item = receive_all()
    request = dict(itemId=item['itemId'], recipientType='Company', receivedBy='Supervisor', purpose='Own work', location='Site', requestId='material-issue-idempotent')
    first = data(flow('issue', 5, **request))
    assert data(flow('issue', 5, **request))['materialEventId'] == first['materialEventId']
    assert flow('issue', 4, **request)['statusCode'] == 400
    assert flow('issue', 8, **{**request, 'requestId': 'material-overdraw-001'})['statusCode'] == 409
    assert flow('issue', 1, **{**request, 'requestId': 'material-foreign-001', 'projectId': PROJECT_B})['statusCode'] == 403
    assert flow('issue', 1, **{**request, 'requestId': 'material-tenant-001', 'actor': {'sub': ADMIN_B, 'org': ORG_B}})['statusCode'] == 403
    assert flow('issue', 1, **{**request, 'requestId': 'material-forged-sub-001', 'recipientType': 'Subcontractor', 'contractorId': 'sub_' + 'c' * 32})['statusCode'] == 400
    assert flow('issue', 1, **{**request, 'requestId': 'material-company-recovery', 'recoveryMode': 'Recoverable', 'recoveryRate': 10})['statusCode'] == 400


def test_supervisors_can_acknowledge_and_use_material_but_cannot_dispatch_or_approve_recovery(database):
    item, dispatched = setup_dispatch()
    actor = {'sub': SITE_A, 'role': 'supervisor'}
    transfer = snapshot(**actor)['transfers'][0]
    data(flow('receive', 12, transferId=transfer['transferId'], expectedVersion=transfer['version'], receivedBy='Supervisor', actor=actor))
    data(flow('issue', 4, itemId=item['itemId'], recipientType='Company', receivedBy='Supervisor', purpose='Own work', location='Site', actor=actor))
    assert flow('dispatch', 1, itemId=item['itemId'], receivedBy='Supervisor', actor=actor)['statusCode'] == 403
    holding = snapshot()['holdings'][0]
    assert flow('approve_recovery', 1, holdingId=holding['holdingId'], expectedVersion=holding['version'], reason='Test', reference='Test', actor=actor)['statusCode'] == 403
    assert call('/supervisor/materials/stock', handler=api.field_operations_handler, query={'projectId': PROJECT_B, 'view': 'flow'}, **actor)['statusCode'] == 403


def test_material_recovery_requires_consumption_and_cannot_be_counted_twice(database):
    item = receive_all()
    assigned = contractor()
    data(flow('issue', 5, itemId=item['itemId'], recipientType='Subcontractor', contractorId=assigned['subcontractorId'],
              recoveryMode='Recoverable', recoveryRate=10, receivedBy='Ravi', purpose='Plumbing', location='Site'))
    holding = snapshot()['holdings'][0]
    assert flow('approve_recovery', 1, holdingId=holding['holdingId'], expectedVersion=holding['version'], reason='Review', reference='Bill 1')['statusCode'] == 409
    data(flow('consume', 3, holdingId=holding['holdingId'], expectedVersion=holding['version'], receivedBy='Supervisor'))
    holding = snapshot()['holdings'][0]
    approval = dict(holdingId=holding['holdingId'], expectedVersion=holding['version'], reason='Review', reference='Bill 1', requestId='recovery-fixed-request')
    first = data(flow('approve_recovery', 2, **approval))
    assert data(flow('approve_recovery', 2, **approval))['materialEventId'] == first['materialEventId']
    holding = snapshot()['holdings'][0]
    assert flow('approve_recovery', 2, holdingId=holding['holdingId'], expectedVersion=holding['version'], reason='Review', reference='Bill 2')['statusCode'] == 409
    analysis = data(call('/subcontractors/analytics', handler=api.project_commercial_handler))[0]
    assert analysis['approvedMaterialRecovery'] == 20 and analysis['pendingMaterialRecovery'] == 10
    assert analysis['totalPaid'] == 0


def test_return_remains_possible_after_subcontractor_deactivation_and_reconciliation_repairs_custody(database):
    item = receive_all()
    assigned = contractor()
    data(flow('issue', 3, itemId=item['itemId'], recipientType='Subcontractor', contractorId=assigned['subcontractorId'], receivedBy='Ravi', purpose='Plumbing', location='Site'))
    get_table('PARTIES_TABLE').update_item(Key={'PK': f'ORG#{ORG_A}#PROJECT#{PROJECT_A}', 'SK': 'SUBCONTRACTOR#' + assigned['subcontractorId']},
                                         UpdateExpression='SET #s = :s', ExpressionAttributeNames={'#s': 'status'}, ExpressionAttributeValues={':s': 'Inactive'})
    holding = snapshot()['holdings'][0]
    data(flow('return', 1, holdingId=holding['holdingId'], expectedVersion=holding['version'], receivedBy='Store keeper'))
    table = get_table('INVENTORY_TABLE')
    table.update_item(Key={'PK': f'ORG#{ORG_A}#PROJECT#{PROJECT_A}', 'SK': 'BALANCE#' + item['itemId']},
                      UpdateExpression='SET heldQty = :q', ExpressionAttributeValues={':q': 99})
    identity = active_identity(event('/inventory'))
    assert reconciliation.reconcile_stock(identity, ORG_A)['changes']
    reconciliation.reconcile_stock(identity, ORG_A, True)
    assert snapshot()['stock'][0]['heldQty'] == 2
    assert reconciliation.reconcile_stock(identity, ORG_A)['changes'] == []
