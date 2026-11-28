"""Bookkeeping for existing payroll snapshots from the retired headcount system.

No headcount creation, allocation, attendance or advance endpoints remain.
"""
from common.workflow_helpers import now, versioned_put


def read(table, key):
    return table.get_item(Key=key, ConsistentRead=True).get('Item', {})


def account(table, org, gid):
    return read(table, {'PK': f'ORG#{org}', 'SK': f'GANG-ACCOUNT#{gid}'})


def account_change(table, org, gid, before, **changes):
    updated = {**before, 'PK': f'ORG#{org}', 'SK': f'GANG-ACCOUNT#{gid}',
               'orgId': org, 'gangId': gid, 'entityType': 'gang-account',
               'version': before.get('version', 0) + 1, 'updatedAt': now()}
    for key, delta in changes.items():
        updated[key] = before.get(key, 0) + delta
    return versioned_put(table, before, updated)


def payroll_account_operations(table, identity, cycle, members, settling):
    operations = []
    for member in members:
        if not member.get('headcountGang'):
            continue
        gid = member['gangId']
        saved = account(table, cycle['orgId'], gid)
        recovery = member.get('advanceRecovery', 0)
        if saved.get('reserved', 0) < recovery:
            raise ValueError('Gang advance reservation is missing. Refresh and review payroll.')
        changes = {'reserved': -recovery}
        if settling:
            changes.update(recovered=recovery, paid=member['net'])
        operations.append(account_change(table, cycle['orgId'], gid, saved, **changes))
        if settling:
            stamp = now()
            history = {'PK': f'ORG#{cycle["orgId"]}', 'SK': f'GANG-HISTORY#{gid}#{stamp}#{cycle["cycleId"]}',
                       'entityType': 'gang-history', 'orgId': cycle['orgId'], 'projectId': cycle['projectId'], 'gangId': gid,
                       'date': stamp[:10], 'cashType': 'Wages paid', 'amount': member['net'], 'advanceRecovery': recovery,
                       'description': f'{cycle["month"]} payroll · {cycle.get("paidGroups", {}).get(gid, {}).get("reference", "")}',
                       'createdAt': stamp, 'createdBy': identity.user_id}
            operations.append({'Put': {'TableName': table.name, 'Item': history, 'ConditionExpression': 'attribute_not_exists(PK)'}})
    return operations
