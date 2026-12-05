"""Bounded worker detail reads and attendance-safe response fields."""
import calendar
import re
import time
from datetime import date
from decimal import Decimal
from boto3.dynamodb.conditions import Key
from kinetic.shared import model
from kinetic.domains.payroll import records as payroll_records
from kinetic.domains.payroll import settlement as payroll_settlement
from kinetic.shared.auth import AuthorizationError, SUPERVISOR
from kinetic.shared.database import get_table


def batch_rows(table, keys):
    found = {}
    for start in range(0, len(keys), 100):
        pending = {table.name: {'Keys': keys[start:start + 100], 'ConsistentRead': True}}
        for attempt in range(6):
            response = table.meta.client.batch_get_item(RequestItems=pending)
            found.update({(row['PK'], row['SK']): row for row in response.get('Responses', {}).get(table.name, [])})
            pending = response.get('UnprocessedKeys', {})
            if not pending:
                break
            if attempt == 5:
                raise ValueError('Worker history is temporarily unavailable; retry shortly')
            time.sleep(0.025 * 2 ** attempt)
    return found


def attendance_safe(row):
    return {key: value for key, value in row.items() if key not in {'bankName', 'accNo', 'aadhaarNumber'}}


def profile(identity, table, org, pid, worker_id, query):
    model.validate_id('worker', worker_id)
    worker = table.get_item(Key={'PK': 'ORG#' + org, 'SK': 'WORKER#' + worker_id}, ConsistentRead=True).get('Item')
    if not worker or worker.get('orgId') != org:
        raise AuthorizationError('Worker is not accessible')
    month = str(query.get('month') or date.today().strftime('%Y-%m'))
    if not re.fullmatch(r'\d{4}-(0[1-9]|1[0-2])', month):
        raise ValueError('Choose a month using YYYY-MM')
    first = date.fromisoformat(month + '-01')
    last = calendar.monthrange(first.year, first.month)[1]
    result = {'worker': {key: worker[key] for key in ('workerId', 'name', 'rate', 'type', 'createdAt', 'gangId', 'gangName', 'status', 'statusReason', 'statusChangedAt', 'aadhaarTemporary') if key in worker},
              'month': month, 'projectId': pid, 'attendance': [], 'summary': None, 'recordedAdvances': 0, 'advances': [], 'advancesHasMore': False}
    if not pid:
        from kinetic.domains.workforce.identity import photo_url
        result['worker'].update(aadhaarLast4=worker.get('aadhaarLast4'), photoUrl=photo_url(org, worker))
        # _pk has already rejected project-less supervisor requests.
        return result
    pk = f'ORG#{org}#PROJECT#{pid}'
    keys = [{'PK': pk, 'SK': model.daily_key(worker_id, f'{month}-{day:02}')} for day in range(1, last + 1)]
    rows = sorted(batch_rows(table, keys).values(), key=lambda row: row['date'])
    allocation_prefix = 'ALLOCATION#' + worker_id + '#'
    allocations = table.query(KeyConditionExpression=Key('PK').eq('ORG#' + org) & Key('SK').between(allocation_prefix, allocation_prefix + f'{month}-{last:02}'),
                              ScanIndexForward=False, Limit=1, ConsistentRead=True).get('Items', [])
    if SUPERVISOR in identity.roles and not rows and (not allocations or allocations[0].get('projectId') != pid):
        raise AuthorizationError('Worker is not assigned to this project in the selected period')
    from kinetic.domains.workforce.identity import photo_url
    result['worker'].update(aadhaarLast4=worker.get('aadhaarLast4'), photoUrl=photo_url(org, worker))
    advance_total = table.get_item(Key={'PK': pk, 'SK': f'WORKER-ADVANCE-MONTH#{worker_id}#{month}'}, ConsistentRead=True).get('Item', {})
    result['recordedAdvances'] = advance_total.get('amount', 0)
    advances = table.query(KeyConditionExpression=Key('PK').eq(pk) & Key('SK').begins_with(f'WORKER-ADVANCE#{worker_id}#{month}-'),
                           ScanIndexForward=False, Limit=100, ConsistentRead=True)
    result['advances'] = [{**{key: row[key] for key in ('advanceId', 'date', 'amount', 'description')},
                           'remainingAmount': row.get('remainingAmount', row['amount']), 'clearedAmount': row.get('clearedAmount', 0),
                           'version': row.get('version', 0)} for row in advances.get('Items', []) if row.get('status') not in {'Deleted', 'Cleared'}]
    result['advancesHasMore'] = bool(advances.get('LastEvaluatedKey'))
    result['attendance'] = [{key: row[key] for key in ('date', 'status', 'nightShift', 'extraHalfDay', 'rate', 'wage', 'paymentStatus') if key in row} for row in rows]
    totals = table.get_item(Key={'PK': pk, 'SK': f'WORKER-MONTH#{month}#{worker_id}'}, ConsistentRead=True).get('Item', {})
    gross = sum(row['wage'] for row in rows)
    daily_paid = sum(row['wage'] for row in rows if row.get('paymentStatus') == 'Paid')
    deductions = totals.get('advanceDeductions', 0)
    payroll_paid = 0
    payroll = get_table('PAYROLL_TABLE')
    cycle = payroll.get_item(Key={'PK': pk, 'SK': 'PAYROLL#' + month}, ConsistentRead=True).get('Item')
    entry = payroll_records.employee_entry(payroll, cycle, worker_id) if cycle else None
    result['advancesLocked'] = bool(cycle)
    recovery = (entry or {}).get('advanceRecovery', 0) if cycle else result['recordedAdvances']
    deductions += recovery
    if entry and cycle.get('groupPayments'):
        expanded = payroll_records.expand(payroll, cycle)
        detail = expanded['memberPayments'][worker_id]
        payroll_paid = detail['payrollPaid']
        deductions += entry['net'] - detail['settlementNet']
    if entry and payroll_settlement.member_paid(cycle, entry):
        if not cycle.get('groupPayments'):
            payroll_paid = entry.get('net', 0)
        if cycle.get('advanceRecoveryVersion'):
            # New advances are excluded from this immutable payroll snapshot.
            excluded = {row['advanceId'] for row in advances.get('Items', [])
                        if row.get('excludedPayrollCycleId') == cycle['cycleId']}
            result['recordedAdvances'] = max(0, result['recordedAdvances'] - recovery)
            result['advances'] = [row for row in result['advances'] if row['advanceId'] in excluded]
            result['advancesHasMore'] = result['recordedAdvances'] > sum(row['remainingAmount'] for row in result['advances'])
    result['summary'] = {'daysPresent': sum({'Present': 1, 'Half Day': Decimal('0.5')}.get(row['status'], 0) for row in rows),
                         'grossWages': gross, 'dailyPaid': daily_paid, 'payrollPaid': payroll_paid, 'deductions': deductions,
                         'advanceRecovery': recovery,
                         'outstanding': max(0, gross - daily_paid - deductions - payroll_paid),
                         'payrollStatus': cycle.get('status') if cycle else 'Not generated'}
    if query.get('muster') == 'true':
        from kinetic.shared.values import rows as query_rows
        organization = get_table('ORGANIZATIONS_TABLE').get_item(Key={'PK': f'ORG#{org}', 'SK': f'ORGANIZATION#{org}'}, ConsistentRead=True).get('Item', {})
        project = get_table('PROJECTS_TABLE').get_item(Key={'PK': f'ORG#{org}', 'SK': f'PROJECT#{pid}'}, ConsistentRead=True).get('Item', {})
        # Read original cash amounts, including advances already recovered by
        # payroll. The editable advances list intentionally hides those rows.
        project_advances = query_rows(table, pk, f'WORKER-ADVANCE#{worker_id}#{month}-')
        personal = [] if SUPERVISOR in identity.roles else query_rows(table, f'ORG#{org}', f'WORKER-ADVANCE-HISTORY#{worker_id}#{month}-')
        result['muster'] = {
            'organizationName': organization.get('name', ''), 'projectName': project.get('name', ''),
            'address': project.get('location', ''),
            'advances': [{'date': row['date'], 'amount': row['amount'], 'scope': 'project'}
                         for row in project_advances if row.get('status') != 'Deleted']
                      + [{'date': row['date'], 'amount': row['amount'], 'scope': 'organization'} for row in personal],
            'organizationAdvancesIncluded': SUPERVISOR not in identity.roles,
        }
    return result
