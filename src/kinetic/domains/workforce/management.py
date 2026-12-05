"""History-preserving worker lifecycle and atomic gang membership changes."""
from hashlib import sha256
import re
from decimal import Decimal

from kinetic.accounting import audit

from kinetic.shared import model

from kinetic.accounting import transactions as storage
from kinetic.shared.auth import OPERATIONS_ADMIN, SUPER_ADMIN, require_role
from kinetic.shared.values import clean, now, number, rows, versioned_put


def owned(table, org, prefix, identifier):
    model.validate_id('worker' if prefix == 'WORKER' else 'worker-gang', identifier)
    item = table.get_item(Key={'PK': f'ORG#{org}', 'SK': f'{prefix}#{identifier}'}, ConsistentRead=True).get('Item')
    if not item or item.get('orgId') != org or item.get('attendanceMode') == 'headcount':
        raise ValueError('Choose a labourer or gang in this organization')
    return item


def revised(item, **changes):
    return {**item, **changes, 'version': item.get('version', 0) + 1, 'updatedAt': now()}


def claim_name(table, org, gid, name):
    # Existing installations may not have name claims yet.
    for gang in rows(table, f'ORG#{org}', 'GANG#'):
        if gang['gangId'] != gid and gang['name'].casefold() == name.casefold():
            raise ValueError('A gang with this name already exists')
    item = {'PK': f'ORG#{org}', 'SK': 'GANG-NAME#' + sha256(name.casefold().encode()).hexdigest(),
            'orgId': org, 'gangId': gid, 'name': name}
    return {'Put': {'TableName': table.name, 'Item': item,
                    'ConditionExpression': 'attribute_not_exists(PK) OR gangId = :gid',
                    'ExpressionAttributeValues': {':gid': gid}}}


def manage(identity, table, body, org, pid):
    require_role(identity, OPERATIONS_ADMIN, SUPER_ADMIN)
    if pid:
        raise ValueError('Manage labourers and gangs outside a project')
    operation = body['operation']
    is_worker = operation.startswith('worker_')
    before = owned(table, org, 'WORKER' if is_worker else 'GANG', body['workerId' if is_worker else 'gangId'])
    if body['expectedVersion'] != before.get('version', 0):
        raise ValueError('This record changed. Refresh before saving.')
    after = revised(before)
    operations = []
    reason = str(body.get('description', '')).strip()
    if operation == 'worker_update':
        if before.get('status') == 'Archived':
            raise ValueError('Restore this labourer before editing')
        name = ' '.join(body['name'].split())
        if not name or len(name) > 128:
            raise ValueError('Enter a name of up to 128 characters')
        rate = Decimal(number(body['rate'], 'Daily rate', True))
        if rate.as_tuple().exponent < -2:
            raise ValueError('Daily rate must have at most two decimal places')
        after.update(name=name, rate=rate)
        if 'photoKey' in body:
            from kinetic.domains.workforce.identity import validate_photo
            after['photoKey'] = validate_photo(body['photoKey'], org, before['workerId'])
        if 'aadhaarNumber' in body:
            aadhaar = body['aadhaarNumber']
            if not isinstance(aadhaar, str) or not re.fullmatch(r'[2-9][0-9]{11}', aadhaar):
                raise ValueError('Enter a 12-digit Aadhaar number starting with 2–9')
            after.update(aadhaarNumber=aadhaar, aadhaarLast4=aadhaar[-4:])
            after.pop('aadhaarTemporary', None)
        for field in ('type', 'bankName', 'accNo'):
            if field in body:
                after[field] = body[field].strip()
        if before.get('gangId') and name != before['name']:
            gang = owned(table, org, 'GANG', before['gangId'])
            if gang.get('leaderId') == before['workerId']:
                updated = revised(gang, leaderName=name)
                operations.append(versioned_put(table, gang, updated))
    elif operation == 'worker_membership':
        if before.get('status', 'Active') != 'Active':
            raise ValueError('Reactivate this labourer before changing gang membership')
        target = body.get('gangId')
        old = before.get('gangId')
        if target == old:
            return clean(before)
        for gid in filter(None, (old, target)):
            gang = owned(table, org, 'GANG', gid)
            members = [row['workerId'] for row in rows(table, f'ORG#{org}', 'WORKER#') if row.get('gangId') == gid]
            if gid == target:
                if gang.get('status', 'Active') != 'Active':
                    raise ValueError('Choose an active gang')
                if len(members) >= 80:
                    raise ValueError('A gang can have at most 80 members')
                members.append(before['workerId'])
                after.update(gangId=gid, gangName=gang['name'])
            else:
                members = [wid for wid in members if wid != before['workerId']]
            updated = revised(gang, memberIds=members, size=len(members))
            if gid == old and gang.get('leaderId') == before['workerId']:
                updated.pop('leaderId', None)
                updated.pop('leaderName', None)
            operations.extend([versioned_put(table, gang, updated),
                               audit.operation(identity, 'gang.membership-changed', gang, updated)])
        if not target:
            after.pop('gangId', None)
            after.pop('gangName', None)
        after['membershipChangedAt'] = now()
    elif operation in {'worker_status', 'gang_status'}:
        status = body['lifecycleStatus']
        if not reason:
            raise ValueError('Enter a reason for this status change')
        if before.get('status', 'Active') == status:
            return clean(before)
        if status != 'Active':
            if is_worker and before.get('gangId'):
                raise ValueError('Remove this labourer from the gang first; they will become an individual worker')
            if not is_worker:
                if any(row.get('gangId') == before['gangId'] for row in rows(table, f'ORG#{org}', 'WORKER#')):
                    raise ValueError('Remove or transfer all members before deactivating or archiving the gang')
                from kinetic.domains.workforce.gang_advances import account
                balance = account(table, org, before['gangId'])
                if balance.get('given', 0) != balance.get('recovered', 0) or balance.get('reserved', 0):
                    raise ValueError('Settle outstanding gang advances before deactivating or archiving the gang')
                # Serialize against advance recording and payroll reservations.
                from kinetic.shared.database import get_table
                key = {'PK': f'ORG#{org}', 'SK': 'GANG-ADVANCE-ACCOUNT#' + before['gangId']}
                check = {'TableName': get_table('WORKFORCE_TABLE').name, 'Key': key,
                         'ConditionExpression': '#v = :v' if 'version' in balance else 'attribute_not_exists(#v)',
                         'ExpressionAttributeNames': {'#v': 'version'}}
                if 'version' in balance:
                    check['ExpressionAttributeValues'] = {':v': balance['version']}
                operations.append({'ConditionCheck': check})
        after.update(status=status, statusReason=reason, statusChangedAt=now(), statusChangedBy=identity.user_id)
    elif operation == 'gang_update':
        if before.get('status') == 'Archived':
            raise ValueError('Restore this gang before editing')
        name = ' '.join(body['name'].split())
        if not name or len(name) > 128:
            raise ValueError('Enter a gang name of up to 128 characters')
        after['name'] = name
        operations.append(claim_name(table, org, before['gangId'], name))
        if before['name'].casefold() != name.casefold():
            operations.append({'Delete': {'TableName': table.name,
                'Key': {'PK': f'ORG#{org}', 'SK': 'GANG-NAME#' + sha256(before['name'].casefold().encode()).hexdigest()},
                'ConditionExpression': 'attribute_not_exists(PK) OR gangId = :gid',
                'ExpressionAttributeValues': {':gid': before['gangId']}}})
        members = [row for row in rows(table, f'ORG#{org}', 'WORKER#') if row.get('gangId') == before['gangId']]
        if len(members) > 80:
            raise ValueError('This gang exceeds the supported member limit')
        after.update(memberIds=[row['workerId'] for row in members], size=len(members))
        for worker in members:
            operations.append(versioned_put(table, worker, revised(worker, gangName=name)))
    else:
        raise ValueError('Unsupported workforce management action')
    operations.extend([versioned_put(table, before, after),
                       audit.operation(identity, operation.replace('_', '.', 1), before, after, reason or None)])
    storage.transact(table, operations)
    return clean(after)
