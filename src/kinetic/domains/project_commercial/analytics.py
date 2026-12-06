"""Company-wide subcontractor records joined by registry and project IDs."""
from decimal import Decimal
from kinetic.shared.database import get_table
from kinetic.shared.values import rows


def totals():
    return dict(contractValue=Decimal(0), advancesPaid=Decimal(0), workPayments=Decimal(0),
                unclassifiedPaid=Decimal(0), totalPaid=Decimal(0), pendingPayments=Decimal(0),
                approvedMaterialRecovery=Decimal(0), pendingMaterialRecovery=Decimal(0))


def report(org, payment_directory=False, project_id=None):
    central = f'ORG#{org}'
    contractors = [row for row in rows(get_table('PARTIES_TABLE'), org=org, prefix='subcontractor#')
                   if row.get('orgId') == org and row.get('type') != 'Procurement']
    projects = {row['projectId']: row for row in rows(get_table('PROJECTS_TABLE'), central, 'PROJECT#')}
    profiles = {}
    for row in contractors:
        if row.get('projectId'):
            continue
        identifier = row['subcontractorId']
        profiles[identifier] = dict(subcontractorId=identifier, name=row.get('name', ''),
            contactPerson=row.get('contactPerson', ''), phone=row.get('phone', ''), address=row.get('address', ''),
            trade=row.get('trade', ''), status=row.get('status', ''),
            projects=[], **totals())
    assignments = {}
    for row in contractors:
        pid = row.get('projectId')
        if not pid:
            continue
        identifier = row.get('registryId') or row['subcontractorId']
        if identifier not in profiles:
            profiles[identifier] = dict(subcontractorId=identifier, name=row.get('name', ''),
                contactPerson=row.get('contactPerson', ''), phone=row.get('phone', ''), address=row.get('address', ''),
                trade=row.get('trade', ''), status=row.get('status', ''),
                projects=[], **totals())
        detail = dict(projectId=pid, projectName=projects.get(pid, {}).get('name', pid),
            assignmentId=row['subcontractorId'],
            scopeOfWork=row.get('scopeOfWork', ''), startDate=row.get('startDate', ''), endDate=row.get('endDate', ''),
            assignmentStatus=row.get('status', ''), payments=[], **totals())
        detail['contractValue'] = row.get('contractValue', Decimal(0))
        profiles[identifier]['projects'].append(detail)
        # The same contractor ID can be assigned in several projects.
        assignments[(pid, row['subcontractorId'])] = detail
    if payment_directory:
        return directory(central, profiles, assignments, project_id)
    for payment in rows(get_table('FINANCE_TABLE'), org=org, prefix='payment#'):
        if payment.get('orgId') != org or not payment.get('contractorId'):
            continue
        detail = assignments.get((payment.get('projectId'), payment['contractorId']))
        if detail is None:
            continue
        amount = payment.get('amount', Decimal(0))
        status = str(payment.get('status', '')).lower()
        category = payment.get('paymentType')
        history = {key: payment.get(key, '') for key in
            ('paymentId', 'date', 'amount', 'paymentType', 'status', 'mode', 'reference', 'description')}
        history['date'] = history['date'] or ''
        detail['payments'].append(history)
        if status == 'approved':
            detail['totalPaid'] += amount
            field = 'advancesPaid' if category == 'Advance' else 'workPayments' if category == 'Payment' else 'unclassifiedPaid'
            detail[field] += amount
        elif status in {'draft', 'pending'}:
            detail['pendingPayments'] += amount
    for holding in rows(get_table('INVENTORY_TABLE'), org=org, prefix='material-holding#'):
        detail = assignments.get((holding.get('projectId'), holding.get('contractorId')))
        if detail is None or holding.get('recoveryMode') != 'Recoverable':
            continue
        rate = holding.get('recoveryRate', Decimal(0))
        approved = holding.get('approvedRecoveryQty', 0)
        eligible = holding.get('consumedQty', 0) + holding.get('damagedQty', 0)
        detail['approvedMaterialRecovery'] += approved * rate
        detail['pendingMaterialRecovery'] += (eligible - approved) * rate
    for profile in profiles.values():
        for detail in profile['projects']:
            for field in totals():
                profile[field] += detail[field]
            detail['payments'].sort(key=lambda p: str(p.get('date') or ''), reverse=True)
        profile['projects'].sort(key=lambda p: p['projectName'].casefold())
        profile['projectCount'] = len(profile['projects'])
    return sorted(profiles.values(), key=lambda profile: profile['name'].casefold())


def directory(central, profiles, assignments, project_id):
    from kinetic.domains.finance.subcontractor_payments import totals as finance_totals, accumulate

    table = get_table('FINANCE_TABLE')
    project_ids = {pid for pid, _ in assignments if not project_id or project_id == pid}
    for pid in project_ids:
        for kind in ('bills', 'advances'):
            scope = f'{central}#PROJECT#{pid}'
            records = {}
            for row in rows(table, scope, f'SCP-RECORD#{kind}#'):
                detail = assignments.get((pid, row['contractorId']))
                if detail is None:
                    continue
                records[row['recordId']] = detail
                if row['status'] != 'Archived':
                    accumulate(detail.setdefault(kind, finance_totals()), row, kind == 'bills')
            if records:
                for movement in rows(table, scope, f'SCP-TRANSACTION#{kind}#'):
                    detail = records.get(movement['workspaceRecordId'])
                    if detail is not None and movement['status'] == 'Approved':
                        detail['transactionCount'] = detail.get('transactionCount', 0) + 1
    return sorted(
        ({**profile, 'projects': [p for p in profile['projects'] if not project_id or p['projectId'] == project_id]}
         for profile in profiles.values()
         if not project_id or any(p['projectId'] == project_id for p in profile['projects'])),
        key=lambda profile: profile['name'].casefold(),
    )
