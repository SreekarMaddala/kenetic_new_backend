"""Group settlement receipts against an immutable monthly payroll register."""
from kinetic.accounting import audit
from kinetic.domains.workforce import gang_advances
from kinetic.domains.workforce import personal_advances
from kinetic.domains.workforce import legacy_gang_payroll
from kinetic.domains.payroll import records as payroll_records
from kinetic.accounting import transactions as storage
from kinetic.shared.database import get_table
from kinetic.shared.values import clean, now
from decimal import Decimal, ROUND_DOWN
from collections import defaultdict


def group_due(cycle, members, group):
    return sum(member['net'] for member in members if group_key(member) == group) - cycle.get('gangAdvanceRecoveries', {}).get(group, {}).get('amount', 0)


def apportion(amount, weights):
    """Distribute exact currency cents, with stable largest-remainder rounding."""
    cents = int(Decimal(amount) * 100)
    total = sum(weights.values())
    if not total:
        return {key: Decimal(0) for key in weights}
    raw = {key: Decimal(cents) * weight / total for key, weight in weights.items()}
    allocated = {key: int(value.to_integral_value(rounding=ROUND_DOWN)) for key, value in raw.items()}
    for key in sorted(weights, key=lambda key: (-(raw[key] - allocated[key]), key))[:cents - sum(allocated.values())]:
        allocated[key] += 1
    return {key: Decimal(value) / 100 for key, value in allocated.items()}


def payment_details(cycle, members):
    groups = defaultdict(list)
    for member in members:
        groups[group_key(member)].append(member)
    result = {}
    for group, entries in groups.items():
        due = group_due(cycle, entries, group)
        payable = apportion(due, {member['labourId']: Decimal(member['net']) for member in entries})
        paid = due if cycle.get('status') == 'Paid' or group in cycle.get('paidGroups', {}) else cycle.get('groupPayments', {}).get(group, {}).get('amount', 0)
        amounts = apportion(paid, payable)
        result.update({key: {'settlementNet': value, 'payrollPaid': amounts[key]} for key, value in payable.items()})
    return result


def group_key(member):
    return 'staff' if member.get('salary') else member.get('gangId') or 'ungrouped'


def member_paid(cycle, member):
    return cycle.get('status') == 'Paid' or group_key(member) in cycle.get('paidGroups', {})


def settle(table, identity, cycle, body):
    expanded = payroll_records.expand(table, cycle)
    if body.get('expectedCreatedAt') != cycle['createdAt']:
        raise ValueError('Payroll was regenerated. Refresh and review the current cycle before recording payment.')
    reference = str(body.get('reference', '')).strip()
    if not reference:
        raise ValueError('An external payment reference is required')
    groups = {group_key(member) for member in expanded['staff']}
    selected = body.get('settlementGroup') or 'all'
    if selected != 'all' and selected not in groups:
        raise ValueError('Choose a group in this payroll register')
    partial = 'paymentAmount' in body
    if partial and (selected in {'all', 'staff'} or not body.get('requestId') or 'expectedSettlementRevision' not in body):
        raise ValueError('Select a labour group and provide a payment request ID and current settlement revision')
    receipt_id = 'request#' + body['requestId'] if partial else selected
    receipt_key = {'PK': cycle['PK'], 'SK': f"PAYROLL-SETTLEMENT#{cycle['cycleId']}#{receipt_id}"}
    previous = table.get_item(Key=receipt_key, ConsistentRead=True).get('Item')
    if previous:
        if previous['reference'] != reference or previous['settlementGroup'] != selected or (partial and previous['amount'] != body['paymentAmount']):
            raise ValueError('This settlement has already been recorded with a different reference')
        return clean(expanded)
    if cycle.get('status') == 'Paid':
        if cycle.get('paymentReference') == reference:
            return clean(expanded)
        raise ValueError('This payroll is already settled')
    paid_groups = dict(cycle.get('paidGroups', {}))
    if selected != 'all' and selected in paid_groups:
        raise ValueError('This group is already settled')
    if 'expectedSettlementRevision' in body and body['expectedSettlementRevision'] != cycle.get('settlementRevision', 0):
        raise ValueError('Another payment changed this payroll. Refresh before recording payment.')
    target_groups = groups - set(paid_groups) if selected == 'all' else {selected}
    members = [member for member in expanded['staff'] if group_key(member) in target_groups]
    payments = dict(cycle.get('groupPayments', {}))
    remaining = {group: group_due(cycle, members, group) - payments.get(group, {}).get('amount', 0) for group in target_groups}
    amount = sum(remaining.values())
    if partial:
        from kinetic.shared.values import number
        amount = number(body['paymentAmount'], 'Payment amount', True)
        if Decimal(amount) != Decimal(amount).quantize(Decimal('0.01')) or amount > remaining[selected]:
            raise ValueError('Payment must have at most two decimal places and cannot exceed the remaining wages')
        if any(member.get('headcountGang') for member in members):
            raise ValueError('Partial payments require a named labour group')
    stamp = now()
    completed = set()
    for group in target_groups:
        paid = payments.get(group, {}).get('amount', 0) + (amount if partial else remaining[group])
        payments[group] = {'amount': paid, 'reference': reference, 'paidAt': stamp}
        if paid == group_due(cycle, members, group):
            paid_groups[group] = dict(payments[group])
            completed.add(group)
    allocated_advance = sum(cycle.get('gangAdvanceRecoveries', {}).get(group, {}).get('allocationAmount', 0) for group in completed)
    allocated_advance += sum(entry['amount'] for entry in cycle.get('workerAdvanceRecoveries', {}).values() if entry['group'] in completed)
    updated = dict(cycle, paidGroups=paid_groups, paidAmount=cycle.get('paidAmount', 0) + amount,
                   groupPayments=payments,
                   status='Paid' if set(paid_groups) == groups else 'Partially Paid',
                   settlementVersion=1, settlementRevision=cycle.get('settlementRevision', 0) + 1)
    if updated['status'] == 'Paid':
        updated.update(paymentReference=reference, paidAt=stamp, paidBy=identity.user_id)
    receipt = {**receipt_key, 'entityType': 'payroll-settlement', 'orgId': cycle['orgId'],
               'projectId': cycle['projectId'], 'cycleId': cycle['cycleId'], 'month': cycle['month'],
               'amount': amount, 'allocatedAdvanceAmount': allocated_advance, 'reference': reference, 'status': 'Paid', 'date': stamp[:10],
               'paidAt': stamp, 'paidBy': identity.user_id, 'settlementGroup': selected,
               'description': f"Payroll {cycle['month']} / {selected}", 'createdAt': stamp}
    condition = '#status = :status AND createdAt = :created'
    values = {':status': cycle['status'], ':created': cycle['createdAt']}
    if 'settlementRevision' in cycle:
        condition += ' AND settlementRevision = :revision'
        values[':revision'] = cycle['settlementRevision']
    else:
        condition += ' AND attribute_not_exists(settlementRevision)'
    storage.transact(table, [
        {'Put': {'TableName': table.name, 'Item': updated, 'ConditionExpression': condition,
                 'ExpressionAttributeNames': {'#status': 'status'}, 'ExpressionAttributeValues': values}},
        {'Put': {'TableName': table.name, 'Item': receipt, 'ConditionExpression': 'attribute_not_exists(PK)'}},
        audit.operation(identity, 'payroll.settled', before=cycle, after=updated),
        audit.operation(identity, 'payroll.group-payment-recorded', after=receipt),
    ] + legacy_gang_payroll.payroll_account_operations(get_table('WORKFORCE_TABLE'), identity, updated,
            [member for member in members if group_key(member) in completed], True)
      + gang_advances.payroll_operations(get_table('WORKFORCE_TABLE'), updated, completed, True)
      + personal_advances.payroll_operations(get_table('WORKFORCE_TABLE'), updated, completed, True))
    return clean(payroll_records.expand(table, updated))
