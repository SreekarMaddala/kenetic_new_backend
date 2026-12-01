"""Remove retired headcount records without touching named-worker history."""
from kinetic.accounting import audit
from kinetic.shared import model
from kinetic.domains.payroll import records as payroll_records
from kinetic.accounting import transactions as storage
from kinetic.shared.auth import OPERATIONS_ADMIN, SUPER_ADMIN, require_role
from kinetic.shared.database import get_table
from kinetic.shared.values import rows


def snapshot_condition(record):
    names = {f'#f{index}': field for index, field in enumerate(record)}
    values = {f':v{index}': value for index, value in enumerate(record.values())}
    return {'ConditionExpression': ' AND '.join(f'#f{i} = :v{i}' for i in range(len(record))),
            'ExpressionAttributeNames': names, 'ExpressionAttributeValues': values}


def cleanup(identity, org, apply=False, gang_id=None, preserve_paid_payroll=False):
    require_role(identity, OPERATIONS_ADMIN, SUPER_ADMIN)
    model.validate_id('organization', org)
    if identity.organization_id != org:
        raise ValueError('Cleanup organization must match the administrator')
    if gang_id:
        model.validate_id('worker-gang', gang_id)
    workforce = get_table('WORKFORCE_TABLE')
    registry = rows(workforce, f'ORG#{org}')
    gangs = [row for row in registry if row['SK'].startswith('GANG#')
             and row.get('attendanceMode') == 'headcount' and (not gang_id or row.get('gangId') == gang_id)]
    targets = {gang['gangId'] for gang in gangs}
    if not targets:
        return {'applied': apply, 'gangs': [], 'deletedRecords': 0, 'releasedLabourers': 0, 'blocked': []}
    projects = rows(get_table('PROJECTS_TABLE'), f'ORG#{org}', 'PROJECT#')
    partitions = [f'ORG#{org}#PROJECT#{project["projectId"]}' for project in projects]
    # Existing payroll snapshots remain immutable. Their accounting is retained
    # until those cycles are explicitly reviewed; cleanup never deletes a shared payroll.
    blocked = set()
    retained_payroll = set()
    payroll = get_table('PAYROLL_TABLE')
    for partition in partitions:
        for cycle in rows(payroll, partition, 'PAYROLL#') + rows(payroll, partition, 'PAYROLL-HISTORY#'):
            members = payroll_records.expand(payroll, cycle).get('staff', [])
            linked = {member['gangId'] for member in members
                      if member.get('headcountGang') and member.get('gangId') in targets}
            if preserve_paid_payroll and cycle.get('status') == 'Paid':
                retained_payroll.update(linked)
            else:
                blocked.update(linked)
    blocked.update(record['gangId'] for record in registry
                   if record['SK'].startswith('GANG-ACCOUNT#') and record.get('gangId') in targets
                   and record.get('reserved', 0) > 0)
    removable = targets - blocked
    records = registry + [row for partition in partitions for row in rows(workforce, partition)]
    deleted = []
    released = []
    for record in records:
        linked = record.get('gangId') or record.get('action', {}).get('gangId') or record.get('result', {}).get('gangId')
        if linked not in removable:
            continue
        if record['SK'].startswith(('GANG#', 'GANG-')):
            deleted.append(record)
        elif record['SK'].startswith('WORKER#'):
            released.append(record)
    # Keep the gang registry until its dependents are removed, so interrupted
    # cleanup remains discoverable and can be retried.
    deleted.sort(key=lambda record: record['SK'].startswith('GANG#'))
    if apply:
        for before in released:
            after = {key: value for key, value in before.items() if key not in {'gangId', 'gangName'}}
            storage.transact(workforce, [
                {'Put': {'TableName': workforce.name, 'Item': after, **snapshot_condition(before)}},
                audit.operation(identity, 'worker.retired-gang-removed', before, after),
            ])
        for before in deleted:
            # Audited deletion reverses any posted gang advance in spending summaries.
            storage.transact(workforce, [
                {'Delete': {'TableName': workforce.name, 'Key': {key: before[key] for key in ('PK', 'SK')},
                            **snapshot_condition(before)}},
                audit.operation(identity, 'headcount.removed', before={**before, 'orgId': org}),
            ])
    return {'applied': apply, 'gangs': [{'gangId': gang['gangId'], 'name': gang['name']} for gang in gangs if gang['gangId'] in removable],
            'deletedRecords': len(deleted), 'releasedLabourers': len(released),
            'retainedPaidPayrollGangIds': sorted(retained_payroll),
            'blocked': [{'gangId': gid, 'reason': 'Referenced by an existing payroll snapshot; review that payroll before removal.'}
                        for gid in sorted(blocked)]}
