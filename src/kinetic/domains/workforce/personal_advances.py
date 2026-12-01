"""Organization-level personal advances, reserved and recovered once through payroll."""
from kinetic.accounting import audit
from kinetic.shared import model
from kinetic.accounting import transactions as storage
from kinetic.shared.auth import OPERATIONS_ADMIN, SUPER_ADMIN, require_role
from kinetic.shared.database import get_table
from kinetic.shared.values import clean, now, rows, versioned_put


def worker(table, org, wid, active=True):
    model.validate_id('worker', wid)
    saved = table.get_item(Key={'PK': f'ORG#{org}', 'SK': f'WORKER#{wid}'}, ConsistentRead=True).get('Item')
    if not saved or saved.get('orgId') != org or (active and saved.get('status') in {'Inactive', 'Archived'}):
        raise ValueError('Choose an active worker in this organization')
    return saved


def account(table, org, wid):
    return table.get_item(Key={'PK': f'ORG#{org}', 'SK': f'WORKER-ADVANCE-ACCOUNT#{wid}'}, ConsistentRead=True).get('Item', {})


def change(table, org, wid, before, **deltas):
    after = {**before, 'PK': f'ORG#{org}', 'SK': f'WORKER-ADVANCE-ACCOUNT#{wid}',
             'orgId': org, 'workerId': wid, 'entityType': 'personal-advance-account',
             'version': before.get('version', 0) + 1, 'updatedAt': now()}
    for field, delta in deltas.items():
        after[field] = before.get(field, 0) + delta
    return versioned_put(table, before, after)


def details(identity, org, wid):
    require_role(identity, OPERATIONS_ADMIN, SUPER_ADMIN)
    table = get_table('WORKFORCE_TABLE')
    person = worker(table, org, wid, active=False)
    saved = account(table, org, wid)
    return {'worker': {key: person[key] for key in ('workerId', 'name', 'gangId', 'gangName') if key in person},
            'given': saved.get('given', 0), 'recovered': saved.get('recovered', 0),
            'outstanding': saved.get('given', 0) - saved.get('recovered', 0), 'reserved': saved.get('reserved', 0),
            'history': [clean(row) for row in rows(table, f'ORG#{org}', f'WORKER-ADVANCE-HISTORY#{wid}#')][::-1]}


def record(identity, body, org):
    require_role(identity, OPERATIONS_ADMIN, SUPER_ADMIN)
    table = get_table('WORKFORCE_TABLE')
    wid = body.get('workerId') or body.get('labourAttendanceId')
    person = worker(table, org, wid)
    identifier = model.new_id('record', body['requestId'])
    key = {'PK': f'ORG#{org}', 'SK': f'WORKER-ADVANCE-REQUEST#{identifier}'}
    action = {'workerId': wid, 'date': body['date'], 'amount': body['amount'], 'description': body['description'].strip()}
    previous = table.get_item(Key=key, ConsistentRead=True).get('Item')
    if previous:
        if previous['action'] != action:
            raise ValueError('Request ID already used for a different personal advance')
        return clean(previous['result'])
    if person.get('gangId'):
        raise ValueError('Record this advance for the whole gang through its assigned leader')
    if body['amount'] <= 0 or not action['description']:
        raise ValueError('Enter a positive advance amount and a reason')
    saved = account(table, org, wid)
    item = {**action, 'PK': f'ORG#{org}', 'SK': f'WORKER-ADVANCE-HISTORY#{wid}#{body["date"]}#{identifier}',
            'orgId': org, 'entityType': 'personal-advance', 'advanceId': identifier,
            'createdAt': now(), 'createdBy': identity.user_id}
    storage.transact(table, [
        {'Put': {'TableName': table.name, 'Item': item, 'ConditionExpression': 'attribute_not_exists(PK)'}},
        {'Put': {'TableName': table.name, 'Item': {**key, 'action': action, 'result': item}, 'ConditionExpression': 'attribute_not_exists(PK)'}},
        change(table, org, wid, saved, given=body['amount']),
        {'ConditionCheck': {'TableName': table.name, 'Key': {'PK': person['PK'], 'SK': person['SK']},
                            'ConditionExpression': 'attribute_not_exists(gangId) AND orgId = :org',
                            'ExpressionAttributeValues': {':org': org}}},
        audit.operation(identity, 'worker.personal-advance-recorded', after=item),
    ])
    return clean(item)


def reserve(table, org, staff, month):
    snapshots, operations = {}, []
    for member in staff:
        if member.get('salary'):
            continue
        wid = member['labourId']
        saved = account(table, org, wid)
        if not saved:
            continue
        history = rows(table, f'ORG#{org}', f'WORKER-ADVANCE-HISTORY#{wid}#')
        eligible = sum(row['amount'] for row in history if row['date'][:7] <= month)
        available = max(0, min(saved.get('given', 0), eligible) - saved.get('recovered', 0) - saved.get('reserved', 0))
        recovery = min(available, member['net'])
        snapshots[wid] = {'amount': recovery, 'carryForward': available - recovery, 'group': member.get('gangId') or 'ungrouped'}
        member['net'] -= recovery
        member['deductions'] += recovery
        member['advanceRecovery'] = member.get('advanceRecovery', 0) + recovery
        member['personalAdvanceRecovery'] = recovery
        operations.append(change(table, org, wid, saved, reserved=recovery))
    return snapshots, operations


def payroll_operations(table, cycle, groups, settling):
    operations = []
    for wid, snapshot in cycle.get('workerAdvanceRecoveries', {}).items():
        if snapshot['group'] not in groups:
            continue
        saved = account(table, cycle['orgId'], wid)
        amount = snapshot['amount']
        if saved.get('reserved', 0) < amount:
            raise ValueError('Personal advance reservation changed. Refresh payroll before continuing.')
        operations.append(change(table, cycle['orgId'], wid, saved, reserved=-amount,
                                 **({'recovered': amount} if settling else {})))
    return operations
