"""Vendor invoice totals, settlements and linked stock receipts."""
from test_security_workflows import database, data, event, ORG_A, ORG_B, PROJECT_A, PROJECT_B, ADMIN_B
from test_vendor_materials import material, supplier, call
import lambda_api as api


def invoice(vendor, item, **changes):
    body = dict(vendorId=vendor['vendorId'], billNumber='312', clientOrContractor='Untrusted vendor name',
                date='2026-12-15', grossAmount=268096, requestId='vendor-invoice-312',
                items=[dict(materialId=item['itemId'], quantity=100, rate=2272, taxRate=18, hsn='4412')])
    return call(api.finance_handler, f'/projects/{PROJECT_A}/bills', 'POST', {**body, **changes})


def setup_invoice():
    item = material('Shuttering plywood', 'PCS')
    vendor = supplier([item['itemId']])
    bill = data(invoice(vendor, item))
    path = f"/projects/{PROJECT_A}/bills/{bill['billId']}"
    data(call(api.finance_handler, path, 'PATCH', {'status': 'Approved'}))
    return item, vendor, bill, path


def test_itemized_invoice_server_totals_vendor_and_no_stock_change(database):
    item = material('Shuttering plywood', 'PCS')
    vendor = supplier([item['itemId']])
    bill = data(invoice(vendor, item))
    assert bill['grossAmount'] == 268096
    assert bill['taxableAmount'] == 227200
    assert bill['taxAmount'] == 40896
    assert bill['items'][0]['totalAmount'] == 268096
    assert bill['items'][0]['unit'] == 'PCS'
    assert bill['clientOrContractor'] == vendor['name']
    assert bill['status'] == 'Pending'
    assert data(call(api.supply_chain_handler, '/inventory'))[0]['centralStock'] == 0
    assert data(invoice(vendor, item))['billId'] == bill['billId']
    assert invoice(vendor, item, grossAmount=1)['statusCode'] == 400
    other = supplier([])
    assert invoice(other, item, requestId='invalid-invoice-vendor')['statusCode'] == 400
    assert invoice(vendor, item, dueDate='2026-12-01')['statusCode'] == 400
    assert call(api.finance_handler, f"/projects/{PROJECT_A}/bills/{bill['billId']}", 'PATCH', {'items': []})['statusCode'] == 400


def test_multi_item_invoice_rounds_each_line_and_tax(database):
    first, second = material('Sand', 'Ton'), material('Cement', 'Bags')
    vendor = supplier([first['itemId'], second['itemId']])
    lines = [dict(materialId=first['itemId'], quantity=3, rate=1.005, taxRate=5),
             dict(materialId=second['itemId'], quantity=2, rate=100, taxRate=18)]
    bill = data(invoice(vendor, first, items=lines, grossAmount=239.17))
    assert bill['items'][0]['taxableAmount'] == 3.02
    assert bill['items'][0]['taxAmount'] == .15
    assert bill['grossAmount'] == 239.17
    assert invoice(vendor, first, items=[lines[0], lines[0]], grossAmount=6.34)['statusCode'] == 400


def test_partial_payments_approval_overpayment_reversal_and_vendor_scope(database):
    item, vendor, bill, path = setup_invoice()
    payload = dict(projectId=PROJECT_A, vendorId=vendor['vendorId'], billId=bill['billId'],
                   amount=100000, mode='Cash', date='2026-12-15', requestId='invoice-partial-one')
    first = data(call(api.finance_handler, '/payments', 'POST', payload))
    assert data(call(api.finance_handler, path)).get('paidAmount', 0) == 0
    first = data(call(api.finance_handler, '/payments/' + first['paymentId'], 'PATCH', {'status': 'Approved'}))
    assert data(call(api.finance_handler, path))['paidAmount'] == 100000
    second = data(call(api.finance_handler, '/payments', 'POST', {**payload, 'amount': 168096, 'requestId': 'invoice-partial-two'}))
    data(call(api.finance_handler, '/payments/' + second['paymentId'], 'PATCH', {'status': 'Approved'}))
    assert data(call(api.finance_handler, path))['paidAmount'] == 268096
    assert call(api.finance_handler, '/payments', 'POST', {**payload, 'requestId': 'invoice-overpayment'})['statusCode'] == 400
    data(call(api.finance_handler, '/payments/' + first['paymentId'] + '/reverse', 'POST',
              dict(reason='Refund received', reference='REFUND-001', expectedVersion=first['version'], requestId='invoice-refund-one')))
    assert data(call(api.finance_handler, path))['paidAmount'] == 168096
    other = supplier([item['itemId']])
    assert call(api.finance_handler, '/payments', 'POST', {**payload, 'vendorId': other['vendorId'], 'requestId': 'invoice-wrong-vendor'})['statusCode'] == 400
    assert call(api.finance_handler, '/payments', 'POST', {**payload, 'orgId': ORG_B, 'projectId': PROJECT_B, 'requestId': 'invoice-cross-tenant'}, sub=ADMIN_B, org=ORG_B)['statusCode'] == 400


def test_linked_receipts_are_partial_idempotent_capped_and_reversible(database):
    item, vendor, bill, path = setup_invoice()
    body = dict(item=item['name'], unit=item['unit'], qty=40, rate=2272, vendorId=vendor['vendorId'],
                billId=bill['billId'], billProjectId=PROJECT_A, date='2026-12-15', requestId='invoice-receipt-first')
    receipt = data(call(api.supply_chain_handler, '/warehouse/grn', 'POST', body))
    assert receipt['billId'] == bill['billId']
    assert data(call(api.supply_chain_handler, '/warehouse/grn', 'POST', body))['warehouseEventId'] == receipt['warehouseEventId']
    assert data(call(api.supply_chain_handler, '/inventory'))[0]['centralStock'] == 40
    assert call(api.supply_chain_handler, '/warehouse/grn', 'POST', {**body, 'qty': 70, 'requestId': 'invoice-receipt-over'})['statusCode'] == 409
    data(call(api.supply_chain_handler, '/warehouse/grn/' + receipt['warehouseEventId'] + '/reverse', 'POST',
              dict(reason='Returned delivery', date='2026-12-15', reference='RETURN', expectedVersion=receipt.get('version', 0), requestId='invoice-receipt-return')))
    assert data(call(api.supply_chain_handler, '/inventory'))[0]['centralStock'] == 0
    data(call(api.supply_chain_handler, '/warehouse/grn', 'POST', {**body, 'qty': 100, 'requestId': 'invoice-receipt-full'}))
    assert data(call(api.supply_chain_handler, '/inventory'))[0]['centralStock'] == 100
    assert data(call(api.finance_handler, path)).get('paidAmount', 0) == 0


def test_named_vendor_material_invoice_can_receive_stock(database):
    item = material('Plywood', 'PCS')
    vendor = data(call(api.supply_chain_handler, '/vendors', 'POST', {'name': 'Timber supplier', 'materialsSupplied': 'Plywood'}))
    bill = data(invoice(vendor, item, items=[dict(materialName='Plywood', unit='PCS', quantity=100, rate=2272, taxRate=18)]))
    data(call(api.finance_handler, f"/projects/{PROJECT_A}/bills/{bill['billId']}", 'PATCH', {'status': 'Approved'}))
    receipt = data(call(api.supply_chain_handler, '/warehouse/grn', 'POST', dict(item='Plywood', unit='PCS', qty=10, rate=2272,
        vendorId=vendor['vendorId'], billId=bill['billId'], billProjectId=PROJECT_A, requestId='named-invoice-stock')))
    assert receipt['billNumber'] == '312'
    assert data(call(api.supply_chain_handler, '/inventory'))[0]['centralStock'] == 10
