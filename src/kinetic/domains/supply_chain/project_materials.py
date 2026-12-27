"""Project-store custody, receipt acknowledgments and reviewed material recovery."""
from decimal import Decimal
import time
from botocore.exceptions import ClientError
from kinetic.accounting import audit, transactions
from kinetic.shared import model
from kinetic.shared.auth import AuthorizationError, OPERATIONS_ADMIN, SUPER_ADMIN, SUPERVISOR, require_role
from kinetic.shared.database import get_table
from kinetic.shared.values import HttpError, clean, now, number, rows, versioned_put

OPERATIONS = {'dispatch', 'receive', 'cancel_dispatch', 'issue', 'consume', 'return',
              'damage', 'return_warehouse', 'approve_recovery', 'reverse_recovery'}
COUNTERS = ('usedQty', 'returnedQty', 'heldQty', 'companyHeldQty', 'subcontractorHeldQty', 'damagedQty')


def conflict(message):
    return HttpError(409, {'success': False, 'error': {'code': 'MATERIAL_FLOW_CONFLICT', 'message': message}})


def summary(org, pid):
    if not pid:
        raise ValueError('Open material movements inside a project')
    from kinetic.domains.supply_chain.inventory import project_material_summary
    table = get_table('INVENTORY_TABLE')
    pk = f'ORG#{org}#PROJECT#{pid}'
    transfers = rows(table, pk, 'TRANSFER#')
    holdings = rows(table, pk, 'HOLDING#')
    for lot in holdings:
        rate = lot.get('recoveryRate', Decimal(0))
        eligible = lot.get('consumedQty', 0) + lot.get('damagedQty', 0)
        lot.update(recoverableAmount=eligible * rate,
                   pendingRecoveryAmount=(eligible - lot.get('approvedRecoveryQty', 0)) * rate,
                   approvedRecoveryAmount=lot.get('approvedRecoveryQty', 0) * rate)
    return {
        'stock': [clean(project_material_summary(table, item, org)) for item in rows(table, pk, 'BALANCE#')],
        'transfers': [clean(item) for item in transfers],
        'holdings': [clean(item) for item in holdings],
        'recoveries': [clean(item) for item in rows(table, pk, 'RECOVERY#')],
        'movements': [clean(item) for item in sorted(rows(table, pk, 'FLOW#'), key=lambda item: item['createdAt'], reverse=True)],
        'contractors': [clean(item) for item in rows(get_table('PARTIES_TABLE'), pk, 'SUBCONTRACTOR#')
                        if item.get('type') != 'Procurement' and item.get('status') == 'Active'],
    }


def move(identity, body, org, pid=None):
    operation = body['materialOperation']
    if operation not in OPERATIONS:
        raise ValueError('Choose a valid material operation')
    require_role(identity, OPERATIONS_ADMIN, SUPER_ADMIN, SUPERVISOR)
    if operation in {'dispatch', 'cancel_dispatch', 'approve_recovery', 'reverse_recovery'}:
        require_role(identity, OPERATIONS_ADMIN, SUPER_ADMIN)
    if pid and body.get('targetProjectId') and body['targetProjectId'] != pid:
        raise ValueError('Destination must match the current project')
    pid = pid or body.get('targetProjectId')
    model.validate_id('project', pid)
    central, pk = f'ORG#{org}', f'ORG#{org}#PROJECT#{pid}'
    project = get_table('PROJECTS_TABLE').get_item(Key={'PK': central, 'SK': 'PROJECT#' + pid}, ConsistentRead=True).get('Item')
    if not project or project.get('orgId') != org or project.get('status') in {'Archived', 'Inactive', 'Completed'}:
        raise ValueError('Choose an active project in this organization')
    if SUPERVISOR in identity.roles and identity.user_id not in project.get('supervisorIds', []):
        raise AuthorizationError('You are not assigned to this project')
    table = get_table('INVENTORY_TABLE')
    identifier = model.new_id('warehouse-event', f'project-flow|{pid}|{body["requestId"]}')
    event_key = {'PK': pk, 'SK': 'FLOW#' + identifier}
    action = {key: value for key, value in body.items() if key not in {'orgId', 'projectId', 'targetProjectId'}}
    existing = table.get_item(Key=event_key, ConsistentRead=True).get('Item')
    if existing:
        if existing['flowRequest'] != action:
            raise ValueError('Request ID already used for a different material movement')
        return clean(existing)
    stamp = now()
    event = {**event_key, 'materialEventId': identifier, 'warehouseEventId': identifier,
             'entityType': 'project-material-movement', 'recordKind': 'project-flow', 'orgId': org,
             'projectId': pid, 'targetProjectId': pid, 'materialOperation': operation,
             'movementType': operation, 'date': body['date'], 'createdAt': stamp,
             'createdBy': identity.user_id, 'requestId': body['requestId'], 'flowRequest': action}
    writes, deltas = [], []

    def get_lot(prefix, field):
        model.validate_id('warehouse-event', body.get(field))
        item = table.get_item(Key={'PK': pk, 'SK': prefix + '#' + body[field]}, ConsistentRead=True).get('Item')
        if not item or item.get('orgId') != org:
            raise ValueError('Choose a material record in this project')
        if item.get('version', 0) != body.get('expectedVersion'):
            raise conflict('This material record changed. Refresh before saving.')
        if body['date'] < item['date']:
            raise ValueError('Movement date cannot be earlier than its source record')
        return item

    source = None
    if operation in {'receive', 'cancel_dispatch'}:
        source = get_lot('TRANSFER', 'transferId')
    elif operation in {'consume', 'return', 'damage', 'approve_recovery'}:
        source = get_lot('HOLDING', 'holdingId')
    elif operation == 'reverse_recovery':
        source = get_lot('RECOVERY', 'recoveryId')
    item_id = source['itemId'] if source else body.get('itemId')
    from kinetic.domains.supply_chain.inventory import catalog_material
    catalog = catalog_material(org, item_id)
    if not source and catalog.get('status') in {'Inactive', 'Archived'}:
        raise ValueError('Choose an active catalog material')
    event.update(itemId=item_id, item=catalog['name'], name=catalog['name'], unit=catalog['unit'], category=catalog.get('category', 'General'))
    qty = source['qty'] if operation == 'reverse_recovery' else number(body.get('qty'), 'Quantity', True)
    event['qty'] = qty
    for field in ('receivedBy', 'purpose', 'location', 'reference', 'reason'):
        if body.get(field):
            event[field] = body[field].strip()

    def balance(partition, key, **changes):
        values, names, additions, conditions = {}, {}, [], []
        for index, (field, delta) in enumerate(changes.items()):
            names[f'#f{index}'] = field
            values[f':d{index}'] = delta
            additions.append(f'#f{index} :d{index}')
            if delta < 0:
                values[f':min{index}'] = -delta
                conditions.append(f'#f{index} >= :min{index}')
        current = table.get_item(Key={'PK': partition, 'SK': key}, ConsistentRead=True).get('Item', {})
        if any(current.get(field, 0) + delta < 0 for field, delta in changes.items()):
            raise conflict('Insufficient material balance. Refresh and reduce the quantity.')
        values.update({':org': org, ':id': item_id, ':name': catalog['name'], ':unit': catalog['unit'], ':category': catalog.get('category', 'General')})
        names.update({'#name': 'name', '#unit': 'unit'})
        expression = 'SET orgId = :org, itemId = :id, #name = :name, #unit = :unit, category = :category'
        if key.startswith(('BALANCE#', 'TRANSIT#')):
            expression += ', entityType = :kind, OrgPK = :opk, OrgSK = :osk'
            kind = 'stock-balance' if key.startswith('BALANCE#') else 'material-transit'
            values.update({':kind': kind, ':opk': central, ':osk': f'{kind}##{partition}#{item_id}'})
        write = {'TableName': table.name, 'Key': {'PK': partition, 'SK': key},
                 'UpdateExpression': expression + ' ADD ' + ', '.join(additions),
                 'ExpressionAttributeNames': names, 'ExpressionAttributeValues': values}
        if conditions:
            write['ConditionExpression'] = ' AND '.join(conditions)
        writes.append({'Update': write})
        deltas.append({'PK': partition, 'SK': key, 'changes': changes})

    def put_lot(before, after):
        after.update(version=before.get('version', 0) + 1, updatedAt=stamp)
        writes.append(versioned_put(table, before, after))

    stock_key, transit_key = 'BALANCE#' + item_id, 'TRANSIT#' + item_id
    if operation == 'dispatch':
        if not str(body.get('receivedBy', body.get('issuedTo', ''))).strip():
            raise ValueError('Enter the dispatched-to contact')
        destination = body.get('destinationType', 'ProjectStore')
        if destination not in {'ProjectStore', 'Subcontractor'}:
            raise ValueError('Choose the project store or an assigned subcontractor')
        if destination == 'Subcontractor':
            contractor_id = body.get('contractorId')
            model.validate_id('subcontractor', contractor_id)
            contractor = get_table('PARTIES_TABLE').get_item(Key={'PK': pk, 'SK': 'SUBCONTRACTOR#' + contractor_id}, ConsistentRead=True).get('Item')
            if not contractor or contractor.get('orgId') != org or contractor.get('type') == 'Procurement' or contractor.get('status') != 'Active':
                raise ValueError('Choose an active subcontractor assigned to this project')
            if not str(body.get('purpose', '')).strip():
                raise ValueError('Work purpose is required for a subcontractor dispatch')
            mode = body.get('recoveryMode', 'Free')
            if mode not in {'Free', 'Recoverable'}:
                raise ValueError('Choose a supply arrangement')
            rate = number(body.get('recoveryRate', 0), 'Recovery rate')
            if (mode == 'Recoverable' and rate <= 0) or (mode == 'Free' and rate):
                raise ValueError('Enter a positive rate only for recoverable material')
            event.update(destinationType=destination, recipientType='Subcontractor', contractorId=contractor_id,
                         contractorName=contractor['name'], purpose=body['purpose'].strip(),
                         recoveryMode=mode, recoveryRate=rate)
        else:
            event.update(destinationType='ProjectStore')
        balance(central, stock_key, quantity=-qty)
        balance(pk, transit_key, quantity=qty)
        lot = {**event, 'SK': 'TRANSFER#' + identifier, 'entityType': 'material-transfer', 'transferId': identifier,
               'receivedQty': 0, 'cancelledQty': 0, 'remainingQty': qty, 'status': 'In transit', 'version': 1}
        writes.append({'Put': {'TableName': table.name, 'Item': lot, 'ConditionExpression': 'attribute_not_exists(PK)'}})
    elif operation in {'receive', 'cancel_dispatch'}:
        if qty > source['remainingQty']:
            raise conflict('Quantity exceeds the material still in transit.')
        if not body.get('receivedBy', '').strip():
            raise ValueError('Enter the person acknowledging this movement')
        balance(pk, transit_key, quantity=-qty)
        if operation == 'receive' and source.get('destinationType') == 'Subcontractor':
            balance(pk, stock_key, heldQty=qty, subcontractorHeldQty=qty)
            holding_id = model.new_id('warehouse-event', f"direct-holding|{source['transferId']}|{source['receivedQty']}|{qty}")
            holding = {key: source[key] for key in ('orgId', 'projectId', 'targetProjectId', 'itemId', 'item', 'name', 'unit', 'category', 'date', 'purpose', 'location', 'recoveryMode', 'recoveryRate', 'contractorId', 'contractorName') if key in source}
            holding.update(PK=pk, SK='HOLDING#' + holding_id, entityType='material-holding', holdingId=holding_id,
                           date=body['date'],
                           recipientType='Subcontractor', receivedBy=body['receivedBy'].strip(), qty=qty,
                           remainingQty=qty, consumedQty=0, returnedQty=0, damagedQty=0, approvedRecoveryQty=0,
                           version=1, createdAt=stamp)
            writes.append({'Put': {'TableName': table.name, 'Item': holding, 'ConditionExpression': 'attribute_not_exists(PK)'}})
            event.update(holdingId=holding_id, contractorId=source['contractorId'], contractorName=source['contractorName'], recipientType='Subcontractor')
        else:
            balance(pk if operation == 'receive' else central, stock_key, quantity=qty)
        after = dict(source, remainingQty=source['remainingQty'] - qty)
        field = 'receivedQty' if operation == 'receive' else 'cancelledQty'
        after[field] += qty
        after['status'] = 'Closed' if not after['remainingQty'] else 'Partially received'
        put_lot(source, after)
        event['transferId'] = source['transferId']
    elif operation == 'issue':
        recipient = body.get('recipientType')
        if recipient not in {'Company', 'Subcontractor'}:
            raise ValueError('Select company work or subcontractor work')
        if not all(str(body.get(field, '')).strip() for field in ('receivedBy', 'purpose')):
            raise ValueError('Received by and work purpose are required')
        mode = body.get('recoveryMode', 'Free')
        if mode not in {'Free', 'Recoverable'}:
            raise ValueError('Choose a supply arrangement')
        rate = number(body.get('recoveryRate', 0), 'Recovery rate')
        if recipient == 'Company' and (body.get('contractorId') or mode != 'Free' or rate):
            raise ValueError('Company work cannot carry subcontractor material recovery')
        if mode == 'Free' and rate:
            raise ValueError('Free company-supplied material cannot have a recovery rate')
        if mode == 'Recoverable' and rate <= 0:
            raise ValueError('Enter the agreed recovery rate per unit')
        event.update(recipientType=recipient, recoveryMode=mode, recoveryRate=rate)
        if recipient == 'Subcontractor':
            model.validate_id('subcontractor', body.get('contractorId'))
            contractor = get_table('PARTIES_TABLE').get_item(Key={'PK': pk, 'SK': 'SUBCONTRACTOR#' + body['contractorId']}, ConsistentRead=True).get('Item')
            if not contractor or contractor.get('orgId') != org or contractor.get('type') == 'Procurement' or contractor.get('status') != 'Active':
                raise ValueError('Choose an active subcontractor assigned to this project')
            event.update(contractorId=body['contractorId'], contractorName=contractor['name'])
        balance(pk, stock_key, quantity=-qty, heldQty=qty,
                **{'companyHeldQty' if recipient == 'Company' else 'subcontractorHeldQty': qty})
        lot = {**event, 'SK': 'HOLDING#' + identifier, 'entityType': 'material-holding', 'holdingId': identifier,
               'remainingQty': qty, 'consumedQty': 0, 'returnedQty': 0, 'damagedQty': 0, 'approvedRecoveryQty': 0, 'version': 1}
        writes.append({'Put': {'TableName': table.name, 'Item': lot, 'ConditionExpression': 'attribute_not_exists(PK)'}})
    elif operation in {'consume', 'return', 'damage'}:
        if qty > source['remainingQty']:
            raise conflict('Quantity exceeds this recipient’s remaining material.')
        if not body.get('receivedBy', '').strip():
            raise ValueError('Enter the person confirming this movement')
        if operation == 'damage' and not body.get('reason', '').strip():
            raise ValueError('Enter a reason for damaged or lost materials')
        changes = {'heldQty': -qty, 'companyHeldQty' if source['recipientType'] == 'Company' else 'subcontractorHeldQty': -qty}
        changes['quantity' if operation == 'return' else 'usedQty' if operation == 'consume' else 'damagedQty'] = qty
        balance(pk, stock_key, **changes)
        if operation != 'return':
            balance(central, 'TOTAL#' + item_id, quantity=-qty)
        after = dict(source, remainingQty=source['remainingQty'] - qty)
        after[{'consume': 'consumedQty', 'return': 'returnedQty', 'damage': 'damagedQty'}[operation]] += qty
        put_lot(source, after)
        event.update(holdingId=source['holdingId'], recipientType=source['recipientType'])
        if source.get('contractorId'):
            event.update(contractorId=source['contractorId'], contractorName=source['contractorName'])
    elif operation == 'return_warehouse':
        if not body.get('receivedBy', '').strip():
            raise ValueError('Enter the warehouse receiver')
        balance(pk, stock_key, quantity=-qty, returnedQty=qty)
        balance(central, stock_key, quantity=qty)
    else:
        if not body.get('reason', '').strip() or not body.get('reference', '').strip():
            raise ValueError('A reason and settlement reference are required')
        if operation == 'approve_recovery':
            if source.get('recoveryMode') != 'Recoverable':
                raise ValueError('This material was supplied without recovery')
            available = source['consumedQty'] + source['damagedQty'] - source['approvedRecoveryQty']
            if qty > available:
                raise conflict('Only consumed or damaged material not already approved can be recovered.')
            put_lot(source, dict(source, approvedRecoveryQty=source['approvedRecoveryQty'] + qty))
            recovery = {**event, 'SK': 'RECOVERY#' + identifier, 'entityType': 'material-recovery',
                        'recoveryId': identifier, 'holdingId': source['holdingId'], 'contractorId': source['contractorId'],
                        'contractorName': source['contractorName'], 'rate': source['recoveryRate'],
                        'amount': qty * source['recoveryRate'], 'status': 'Approved', 'version': 1}
            writes.append({'Put': {'TableName': table.name, 'Item': recovery, 'ConditionExpression': 'attribute_not_exists(PK)'}})
            event.update(holdingId=source['holdingId'], contractorId=source['contractorId'], amount=recovery['amount'])
        else:
            if source['status'] != 'Approved':
                raise conflict('This recovery has already been reversed.')
            holding = table.get_item(Key={'PK': pk, 'SK': 'HOLDING#' + source['holdingId']}, ConsistentRead=True)['Item']
            if holding['approvedRecoveryQty'] < qty:
                raise conflict('The recovery balance changed. Refresh and try again.')
            put_lot(holding, dict(holding, approvedRecoveryQty=holding['approvedRecoveryQty'] - qty))
            put_lot(source, dict(source, status='Reversed', reversalReason=body['reason'], reversedBy=identity.user_id))
            event.update(holdingId=source['holdingId'], recoveryId=source['recoveryId'], contractorId=source['contractorId'], amount=-source['amount'])
    event['stockDeltas'] = deltas
    writes.extend([
        {'Put': {'TableName': table.name, 'Item': event, 'ConditionExpression': 'attribute_not_exists(PK)'}},
        {'Put': {'TableName': table.name, 'Item': {**event, 'PK': central, 'SK': ('WAREHOUSE-ISSUE-VOUCHERS#' if operation == 'dispatch' else 'WAREHOUSE-FLOW#') + identifier}, 'ConditionExpression': 'attribute_not_exists(PK)'}},
        {'Update': {'TableName': table.name, 'Key': {'PK': central, 'SK': 'CONTROL#STOCK'},
                    'UpdateExpression': 'ADD revision :one', 'ConditionExpression': 'attribute_not_exists(leaseUntil) OR leaseUntil < :now',
                    'ExpressionAttributeValues': {':one': 1, ':now': int(time.time())}}},
        audit.operation(identity, 'material.' + operation, after=event),
    ])
    try:
        transactions.transact(table, writes)
    except ClientError as error:
        if error.response['Error']['Code'] == 'TransactionCanceledException':
            saved = table.get_item(Key=event_key, ConsistentRead=True).get('Item')
            if saved and saved['flowRequest'] == action:
                return clean(saved)
            raise conflict('Stock or the material record changed. Refresh before trying again.') from error
        raise
    return clean(event)
