"""Validated vendor invoice lines. Invoice registration never changes stock."""
from decimal import Decimal, ROUND_HALF_UP

from kinetic.domains.finance.payments import payment_material
from kinetic.shared.values import number
from kinetic.shared.database import get_table
from kinetic.shared import model


def rounded(value):
    return Decimal(value).quantize(Decimal('.01'), rounding=ROUND_HALF_UP)


def prepare(body, org, pk):
    if not body.get('vendorId') or not body.get('items') or not body.get('date'):
        raise ValueError('Choose a vendor, invoice date and at least one invoice item')
    if body.get('dueDate') and body['dueDate'] < body['date']:
        raise ValueError('Due date cannot precede the invoice date')
    lines, seen = [], set()
    for source in body['items']:
        material = {key: source[key] for key in ('materialId', 'materialName') if source.get(key)}
        if len(material) != 1:
            raise ValueError('Select one vendor material for each invoice item')
        selection = dict(material, vendorId=body['vendorId'])
        payment_material(selection, org, pk)
        quantity = number(source['quantity'], 'Quantity', True)
        rate = number(source['rate'], 'Rate', True)
        tax_rate = number(source['taxRate'], 'Tax rate')
        if any(Decimal(value) != Decimal(value).quantize(Decimal('.000001')) for value in (quantity, rate, tax_rate)):
            raise ValueError('Quantity, rate and tax must use at most six decimal places')
        if tax_rate > 100:
            raise ValueError('Tax rate must be between zero and 100 percent')
        unit = selection.get('materialUnit') or str(source.get('unit', '')).strip()
        if not unit:
            raise ValueError('Enter a unit for each invoice material')
        key = (' '.join(selection['material'].split()).casefold(), ' '.join(unit.split()).casefold())
        if key in seen:
            raise ValueError('Combine duplicate invoice materials into one line')
        seen.add(key)
        taxable = rounded(quantity * rate)
        tax = rounded(taxable * tax_rate / 100)
        lines.append({**material, 'material': selection['material'], 'unit': unit,
                      'quantity': quantity, 'rate': rate, 'taxRate': tax_rate,
                      'hsn': source.get('hsn', '').strip(), 'taxableAmount': taxable,
                      'taxAmount': tax, 'totalAmount': taxable + tax})
    subtotal = sum(line['taxableAmount'] for line in lines)
    tax_total = sum(line['taxAmount'] for line in lines)
    if body['grossAmount'] != subtotal + tax_total:
        raise ValueError('Invoice total must equal item quantities × rates plus tax')
    body.update(items=lines, taxableAmount=subtotal, taxAmount=tax_total,
                clientOrContractor=selection['vendorName'], vendorName=selection['vendorName'], type='Vendor')


def receipt_operations(body, event, org):
    project = model.validate_id('project', body.get('billProjectId'))
    table = get_table('FINANCE_TABLE')
    pk = f'ORG#{org}#PROJECT#{project}'
    bill = table.get_item(Key={'PK': pk, 'SK': 'BILL#' + body['billId']}, ConsistentRead=True).get('Item')
    if not bill or bill.get('orgId') != org or bill.get('status') != 'Approved' or bill.get('vendorId') != body.get('vendorId'):
        raise ValueError('Choose an approved invoice for this vendor')
    line = next((line for line in bill.get('items', []) if line.get('materialId') == event['itemId'] or (
        not line.get('materialId') and ' '.join(line['material'].split()).casefold() == event['item'].casefold()
        and ' '.join(line['unit'].split()).casefold() == event['unit'].casefold())), None)
    if not line:
        raise ValueError('The received material must be on the linked invoice')
    remaining = line['quantity'] - event['qty']
    if remaining < 0:
        raise ValueError('Receipt quantity exceeds the invoiced quantity')
    event.update(billId=bill['billId'], billProjectId=project, billNumber=bill['billNumber'])
    return [
        {'ConditionCheck': {'TableName': table.name, 'Key': {'PK': pk, 'SK': bill['SK']},
            'ConditionExpression': '#s = :s AND #v = :v', 'ExpressionAttributeNames': {'#s': 'status', '#v': 'version'},
            'ExpressionAttributeValues': {':s': 'Approved', ':v': bill['version']}}},
        {'Update': {'TableName': table.name, 'Key': {'PK': pk, 'SK': f"BILL-RECEIPT#{bill['billId']}#{event['itemId']}"},
            'UpdateExpression': 'ADD quantity :qty',
            'ConditionExpression': 'attribute_not_exists(quantity) OR quantity <= :limit',
            'ExpressionAttributeValues': {':qty': event['qty'], ':limit': remaining}}},
    ]
