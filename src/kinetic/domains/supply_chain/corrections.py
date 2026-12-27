"""Append-only stock corrections and atomic, one-time receipt reversals."""
import time
from botocore.exceptions import ClientError
from kinetic.accounting import audit
from kinetic.shared import model
from kinetic.accounting import transactions as storage
from kinetic.shared.auth import OPERATIONS_ADMIN, SUPER_ADMIN, require_role
from kinetic.shared.values import HttpError, clean, now, number, versioned_put


def conflict(code, message):
    return HttpError(409, {'success': False, 'error': {'code': code, 'message': message}})


def correct(identity, table, method, path, body, org, pid):
    require_role(identity, OPERATIONS_ADMIN, SUPER_ADMIN)
    if method != 'POST' or pid:
        raise ValueError('Record warehouse corrections at organization level using POST')
    reversal = path.startswith('/warehouse/grn/') and path.endswith('/reverse')
    if not reversal and path != '/warehouse/adjustments':
        raise ValueError('Unknown warehouse correction')
    central = f'ORG#{org}'
    reason = body['reason'].strip()
    if not reason or len(reason) > 500:
        raise ValueError('Enter a correction reason of up to 500 characters')
    identifier = model.new_id('warehouse-event', 'adjustments|' + body['requestId'])
    key = {'PK': central, 'SK': 'WAREHOUSE-ADJUSTMENTS#' + identifier}
    receipt_id = path.split('/')[3] if reversal else None
    if receipt_id:
        model.validate_id('warehouse-event', receipt_id)
    action = {'reason': reason, 'date': body['date'], 'reference': body.get('reference', '').strip()}
    if reversal:
        action['receiptId'] = receipt_id
    else:
        action.update({field: body[field] for field in ('itemId', 'qty', 'adjustmentType', 'expectedQuantity')})
    prior = table.get_item(Key=key, ConsistentRead=True).get('Item')
    if prior:
        if prior.get('correctionRequest') != action:
            raise ValueError('Request ID already used for a different correction')
        return clean(prior)
    operations = []
    source = None
    if reversal:
        source = table.get_item(Key={'PK': central, 'SK': 'WAREHOUSE-GRN#' + receipt_id}, ConsistentRead=True).get('Item')
        if not source or source.get('orgId') != org or source.get('recordKind') != 'grn':
            raise ValueError('Choose a receipt in this organization')
        if source.get('status') == 'Reversed':
            raise conflict('ALREADY_REVERSED', 'This receipt has already been reversed. Refresh the receipt list.')
        if source.get('version', 0) != body['expectedVersion']:
            raise conflict('CONFLICT', 'The receipt changed. Refresh before reversing it.')
        if body['date'] < source['date']:
            raise ValueError('The reversal date cannot be earlier than the receipt date')
        item_id, quantity, movement = source['itemId'], source['qty'], 'receipt_reversal'
        delta = -quantity
        target = source.get('targetProjectId')
        updated = {**source, 'status': 'Reversed', 'reversalId': identifier, 'reversedAt': now(),
                   'reversedBy': identity.user_id, 'reversalReason': reason, 'version': source.get('version', 0) + 1}
        operations.append(versioned_put(table, source, updated))
        operations.append(audit.operation(identity, 'stock.receipt-reversed', source, updated, reason))
        if source.get('billId'):
            from kinetic.shared.database import get_table
            operations.append({'Update': {'TableName': get_table('FINANCE_TABLE').name,
                'Key': {'PK': f"ORG#{org}#PROJECT#{source['billProjectId']}",
                        'SK': f"BILL-RECEIPT#{source['billId']}#{item_id}"},
                'UpdateExpression': 'ADD quantity :delta', 'ConditionExpression': 'quantity >= :qty',
                'ExpressionAttributeValues': {':delta': -quantity, ':qty': quantity}}})
    else:
        item_id = body['itemId']
        quantity = number(body['qty'], 'Adjustment quantity', True)
        movement = body['adjustmentType']
        if movement not in {'damage', 'loss', 'count_increase', 'count_decrease'}:
            raise ValueError('Choose a valid adjustment type')
        delta = quantity if movement == 'count_increase' else -quantity
        target = None
    catalog = table.get_item(Key={'PK': central, 'SK': 'INVENTORY-ITEM#' + item_id}, ConsistentRead=True).get('Item')
    if not catalog or catalog.get('orgId') != org:
        raise ValueError('Choose a registered material in this organization')
    location = central + '#PROJECT#' + target if target else central
    balance_key = {'PK': location, 'SK': 'BALANCE#' + item_id}
    balance = table.get_item(Key=balance_key, ConsistentRead=True).get('Item', {})
    available = balance.get('quantity', 0)
    if not reversal and available != body['expectedQuantity']:
        raise conflict('STOCK_CHANGED', 'Stock changed since you opened the form. Refresh the balance before saving.')
    if delta < 0 and available < quantity:
        raise conflict('INSUFFICIENT_STOCK', f'Cannot remove {quantity} {catalog["unit"]}: the original stock location has {available} available. Return issued material to that location first or reduce the adjustment quantity.')
    event = {**key, 'warehouseEventId': identifier, 'entityType': 'warehouse-event', 'recordKind': 'adjustments',
             'orgId': org, 'targetProjectId': target, 'itemId': item_id, 'item': catalog['name'], 'unit': catalog['unit'],
             'category': catalog.get('category', 'General'), 'qty': quantity, 'quantityDelta': delta,
             'movementType': movement, 'reason': reason, 'reference': action['reference'], 'date': body['date'],
             'createdAt': now(), 'createdBy': identity.user_id, 'requestId': body['requestId'], 'correctionRequest': action}
    if reversal:
        event.update(receiptId=receipt_id, rate=source.get('rate', 0), amount=delta * source.get('rate', 0))
    values = {':delta': delta, ':name': catalog['name'], ':unit': catalog['unit'], ':org': org, ':id': item_id,
              ':category': catalog.get('category', 'General'), ':kind': 'stock-balance', ':opk': central,
              ':osk': f'stock-balance##{location}#{item_id}'}
    write = {'TableName': table.name, 'Key': balance_key,
             'UpdateExpression': 'SET #n = :name, #u = :unit, orgId = :org, itemId = :id, category = :category, entityType = :kind, OrgPK = :opk, OrgSK = :osk ADD quantity :delta',
             'ExpressionAttributeNames': {'#n': 'name', '#u': 'unit'}, 'ExpressionAttributeValues': values}
    if not reversal:
        write['ConditionExpression'] = 'quantity = :expected' if 'quantity' in balance else 'attribute_not_exists(quantity)'
        if 'quantity' in balance:
            values[':expected'] = available
    else:
        write['ConditionExpression'] = 'quantity >= :qty'
        values[':qty'] = quantity
    operations.append({'Update': write})
    total = {'TableName': table.name, 'Key': {'PK': central, 'SK': 'TOTAL#' + item_id},
             'UpdateExpression': 'ADD quantity :delta', 'ExpressionAttributeValues': {':delta': delta}}
    if delta < 0:
        total['ConditionExpression'] = 'quantity >= :qty'
        total['ExpressionAttributeValues'][':qty'] = quantity
    operations.extend([
        {'Update': total},
        {'Put': {'TableName': table.name, 'Item': event, 'ConditionExpression': 'attribute_not_exists(PK)'}},
        {'Update': {'TableName': table.name, 'Key': {'PK': central, 'SK': 'CONTROL#STOCK'},
            'UpdateExpression': 'ADD revision :one', 'ConditionExpression': 'attribute_not_exists(leaseUntil) OR leaseUntil < :now',
            'ExpressionAttributeValues': {':one': 1, ':now': int(time.time())}}},
        audit.operation(identity, 'stock.receipt-reversed' if reversal else 'stock.adjusted', after=event, reason=reason),
    ])
    try:
        storage.transact(table, operations)
    except ClientError as error:
        if error.response['Error']['Code'] == 'TransactionCanceledException':
            raise conflict('STOCK_CHANGED', 'The receipt or stock balance changed. Refresh before retrying this correction.') from error
        raise
    return clean(event)
