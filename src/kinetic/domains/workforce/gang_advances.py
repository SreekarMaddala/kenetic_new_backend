"""Leader-received advances recovered once against named gangs' combined wages."""
from collections import defaultdict
from kinetic.accounting import audit
from kinetic.shared import model
from kinetic.accounting import transactions as storage
from kinetic.shared.auth import OPERATIONS_ADMIN, SUPER_ADMIN, require_role
from kinetic.shared.database import get_table
from kinetic.shared.values import clean, now, rows, versioned_put


def account(table, org, gid):
    return table.get_item(Key={'PK': f'ORG#{org}', 'SK': f'GANG-ADVANCE-ACCOUNT#{gid}'}, ConsistentRead=True).get('Item', {})


def change(table, org, gid, before, **deltas):
    after = {**before, 'PK': f'ORG#{org}', 'SK': f'GANG-ADVANCE-ACCOUNT#{gid}',
             'orgId': org, 'gangId': gid, 'entityType': 'gang-advance-account',
             'version': before.get('version', 0) + 1, 'updatedAt': now()}
    for field, delta in deltas.items():
        after[field] = before.get(field, 0) + delta
    return versioned_put(table, before, after)


def gang(table, org, gid, active=True):
    model.validate_id('worker-gang', gid)
    saved = table.get_item(Key={'PK': f'ORG#{org}', 'SK': f'GANG#{gid}'}, ConsistentRead=True).get('Item')
    if not saved or saved.get('orgId') != org or (active and saved.get('status') != 'Active') or saved.get('attendanceMode') == 'headcount':
        raise ValueError('Choose an active labour gang in this organization')
    return saved


def details(identity, org, gid):
    require_role(identity, OPERATIONS_ADMIN, SUPER_ADMIN)
    table = get_table('WORKFORCE_TABLE')
    group = gang(table, org, gid, active=False)
    saved = account(table, org, gid)
    outstanding = saved.get('given', 0) - saved.get('recovered', 0)
    return {'gangId': gid, 'gangName': group['name'], 'leaderId': group.get('leaderId'),
            'leaderName': group.get('leaderName'), 'given': saved.get('given', 0),
            'recovered': saved.get('recovered', 0), 'outstanding': outstanding,
            'reserved': saved.get('reserved', 0), 'available': outstanding - saved.get('reserved', 0),
            'history': [clean(row) for row in rows(table, f'ORG#{org}', f'GANG-ADVANCE-HISTORY#{gid}#')][::-1]}


def record(identity, body, org, pid):
    require_role(identity, OPERATIONS_ADMIN, SUPER_ADMIN)
    table = get_table('WORKFORCE_TABLE')
    gid = body['gangId']
    identifier = model.new_id('record', body['requestId'])
    receipt_key = {'PK': f'ORG#{org}', 'SK': f'GANG-ADVANCE-REQUEST#{identifier}'}
    action = {field: body[field] for field in ('gangId', 'leaderId', 'date', 'amount')}
    action.update(description=body['description'].strip())
    if pid:
        action['projectId'] = pid
    if not action['description']:
        raise ValueError('Enter a reason or reference')
    if body['amount'] <= 0:
        raise ValueError('Enter a positive advance amount')
    previous = table.get_item(Key=receipt_key, ConsistentRead=True).get('Item')
    if previous:
        if previous['action'] != action:
            raise ValueError('Request ID already used for a different gang advance')
        return clean(previous['result'])
    group = gang(table, org, gid)
    leader_key = {'PK': f'ORG#{org}', 'SK': f'WORKER#{body["leaderId"]}'}
    leader = table.get_item(Key=leader_key, ConsistentRead=True).get('Item')
    if (group.get('leaderId') != body['leaderId'] or not leader or leader.get('gangId') != gid
            or leader.get('orgId') != org or leader.get('status') in {'Inactive', 'Archived'}):
        raise ValueError('The advance must be received by this gang\'s assigned leader. Refresh the gang.')
    saved = account(table, org, gid)
    item = {'PK': f'ORG#{org}#PROJECT#{pid}' if pid else f'ORG#{org}', 'SK': f'GANG-ADVANCE#{gid}#{body["date"]}#{identifier}',
            'entityType': 'gang-cash', 'orgId': org, **action, 'advanceId': identifier,
            'operation': 'gang_advance_record', 'gangName': group['name'], 'leaderName': leader['name'],
            'createdAt': now(), 'createdBy': identity.user_id}
    history = {**item, 'PK': f'ORG#{org}', 'SK': f'GANG-ADVANCE-HISTORY#{gid}#{body["date"]}#{identifier}',
               'entityType': 'gang-advance-history'}
    storage.transact(table, [
        {'Put': {'TableName': table.name, 'Item': item, 'ConditionExpression': 'attribute_not_exists(PK)'}},
        {'Put': {'TableName': table.name, 'Item': history, 'ConditionExpression': 'attribute_not_exists(PK)'}},
        {'Put': {'TableName': table.name, 'Item': {**receipt_key, 'action': action, 'result': item}, 'ConditionExpression': 'attribute_not_exists(PK)'}},
        change(table, org, gid, saved, given=body['amount']),
        {'ConditionCheck': {'TableName': table.name, 'Key': {'PK': group['PK'], 'SK': group['SK']},
            'ConditionExpression': 'leaderId = :leader AND #s = :active AND orgId = :org',
            'ExpressionAttributeNames': {'#s': 'status'},
            'ExpressionAttributeValues': {':leader': body['leaderId'], ':active': 'Active', ':org': org}}},
        {'ConditionCheck': {'TableName': table.name, 'Key': leader_key, 'ConditionExpression': 'gangId = :gid',
                            'ExpressionAttributeValues': {':gid': gid}}},
        audit.operation(identity, 'gang.advance-recorded', after=item),
    ])
    return clean(item)


def reserve(table, org, staff, month):
    groups = defaultdict(list)
    for member in staff:
        if member.get('gangId') and not member.get('salary'):
            groups[member['gangId']].append(member)
    snapshots, operations = {}, []
    for gid, members in groups.items():
        saved = account(table, org, gid)
        history = rows(table, f'ORG#{org}', f'GANG-ADVANCE-HISTORY#{gid}#')
        eligible = sum(row['amount'] for row in history if row['date'][:7] <= month)
        available = max(0, min(saved.get('given', 0), eligible) - saved.get('recovered', 0) - saved.get('reserved', 0))
        recovery = min(available, sum(member['net'] for member in members))
        unallocated = sum(row['amount'] for row in history if row['date'][:7] <= month and not row.get('projectId'))
        allocation = min(recovery, max(0, unallocated - saved.get('allocated', 0) - saved.get('allocationReserved', 0)))
        group = gang(table, org, gid)
        snapshots[gid] = {'amount': recovery, 'allocationAmount': allocation, 'carryForward': available - recovery,
                          'leaderId': group.get('leaderId'), 'leaderName': group.get('leaderName'), 'gangName': group['name']}
        operations.append(change(table, org, gid, saved, reserved=recovery, allocationReserved=allocation))
    return snapshots, operations


def payroll_operations(table, cycle, groups, settling):
    operations = []
    for gid, snapshot in cycle.get('gangAdvanceRecoveries', {}).items():
        if gid not in groups:
            continue
        saved = account(table, cycle['orgId'], gid)
        amount = snapshot['amount']
        allocation = snapshot.get('allocationAmount', 0)
        if saved.get('reserved', 0) < amount:
            raise ValueError('Gang advance reservation changed. Refresh payroll before continuing.')
        operations.append(change(table, cycle['orgId'], gid, saved, reserved=-amount, allocationReserved=-allocation,
                                 **({'recovered': amount, 'allocated': allocation} if settling else {})))
    return operations
