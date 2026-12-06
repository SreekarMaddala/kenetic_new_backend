"""Worker registration, allocations, attendance and deductions."""
from kinetic.shared.auth import AuthorizationError, OPERATIONS_ADMIN, SUPERVISOR, SUPER_ADMIN, require_role
from collections import defaultdict
from decimal import Decimal
from boto3.dynamodb.conditions import Key
from kinetic.accounting import audit
from kinetic.shared import model
from kinetic.accounting import transactions as storage
from kinetic.domains.workforce import views as worker_views
from datetime import date
from kinetic.shared.database import get_table
from kinetic.shared.values import clean, daily_wage, now, number, re_id, rows


def advance_lock(table, pk, month):
    payroll = get_table('PAYROLL_TABLE')
    key = {'PK': pk, 'SK': 'PAYROLL#' + month}
    if payroll.get_item(Key=key, ConsistentRead=True).get('Item'):
        raise ValueError('Advances are locked by the payroll register. Reopen the unpaid cycle before changing advances.')
    return [
        {'ConditionCheck': {'TableName': payroll.name, 'Key': key, 'ConditionExpression': 'attribute_not_exists(PK)'}},
        {'Update': {'TableName': table.name, 'Key': {'PK': pk, 'SK': 'MONTH#' + month},
                    'UpdateExpression': 'ADD revision :one', 'ExpressionAttributeValues': {':one': 1}}},
    ]


def labour_list(table, pk, day, roster=False, selected_workers=None):
    date.fromisoformat(day)
    org, pid = pk.removeprefix("ORG#").split("#PROJECT#", 1)
    if (selected_workers is not None):
        result = []
        keys = [key for worker in selected_workers for key in ({'PK': pk, 'SK': model.daily_key(worker['workerId'], day)}, {'PK': pk, 'SK': f"WORKER-MONTH#{day[:7]}#{worker['workerId']}"})]
        snapshots = worker_views.batch_rows(table, keys)
        for worker in selected_workers:
            wid = worker['workerId']
            current = snapshots.get((pk, model.daily_key(wid, day)), {})
            if worker.get('status', 'Active') != 'Active' and not current:
                continue
            month = snapshots.get((pk, f'WORKER-MONTH#{day[:7]}#{wid}'), {})
            prefix = f'ALLOCATION#{wid}#'
            allocations = table.query(KeyConditionExpression=Key('PK').eq(f'ORG#{org}') & Key('SK').between(prefix, prefix + day),
                                      ScanIndexForward=False, Limit=1, ConsistentRead=True).get('Items', [])
            allocation = allocations[0] if allocations else {}
            allocated_project = allocation.get('projectId', worker.get('projectId'))
            if not roster and allocated_project != pid and not month:
                continue
            gross, paid = month.get('grossWages', 0), month.get('dailyPaid', 0)
            result.append(dict(clean(worker), workerStatus=worker.get('status', 'Active'), status=current.get('status', 'Absent'), nightShift=current.get('nightShift', False), extraHalfDay=current.get('extraHalfDay', False),
                               attendanceRecorded=bool(current), paymentStatus=current.get('paymentStatus', 'Not paid'),
                               allocatedProjectId=allocated_project, allocationDate=allocation.get('date'),
                               allocationConfirmed=allocation.get('date') == day and allocated_project == pid,
                               allocationStarted=allocation.get('date') == day and allocation.get('attendanceStarted', False),
                               allocationVersion=allocation.get('version', 0) if allocation.get('date') == day else 0,
                               dailyWage=current.get('wage', 0), grossWages=gross, dailyPaid=paid, unpaidWages=max(0, gross - paid),
                               date=day, attendanceVersion=current.get('version', 0), daysPresent=month.get('daysPresent', 0),
                               nightShifts=month.get('nightShifts', 0), advanceDeductions=month.get('advanceDeductions', 0), deductions=[]))
        return result
    workers = (rows(table, f'ORG#{org}', 'WORKER#'))
    allocations = rows(table, f"ORG#{org}", "ALLOCATION#")
    daily = rows(table, pk, (f"DAILY#{day[:7]}"))
    debits = rows(table, pk, (f"DEBIT#{day[:7]}"))
    logs_by_worker = defaultdict(list)
    deductions_by_worker = defaultdict(list)
    latest_allocation = {}
    for record in daily:
        logs_by_worker[record['labourId']].append(record)
    for record in debits:
        deductions_by_worker[record['labourId']].append(record)
    for allocation in allocations:
        worker_id = allocation['labourId']
        if allocation['date'] <= day and allocation['date'] > latest_allocation.get(worker_id, {}).get('date', ''):
            latest_allocation[worker_id] = allocation
    result = []
    for w in workers:
        wid = w["labourAttendanceId"]
        logs = logs_by_worker[wid]
        if w.get('status', 'Active') != 'Active' and not logs:
            continue
        current = next((r for r in logs if r["date"] == day), {})
        allocation = latest_allocation.get(wid, {})
        allocated_project = allocation.get("projectId", w.get("projectId"))
        if not roster and allocated_project != pid and not logs:
            continue
        deductions = deductions_by_worker[wid]
        gross = sum(r.get("wage", daily_wage(r.get("rate", w["rate"]), r["status"], bool(r.get("nightShift")), bool(r.get("extraHalfDay")))) for r in logs)
        paid = sum(r.get("wage", 0) for r in logs if r.get("paymentStatus") == "Paid")
        result.append(dict(clean(w), workerStatus=w.get('status', 'Active'), status=current.get("status", "Absent"), nightShift=current.get("nightShift", False), extraHalfDay=current.get("extraHalfDay", False),
                           attendanceRecorded=bool(current), paymentStatus=current.get("paymentStatus", "Not paid"),
                           allocatedProjectId=allocated_project, allocationDate=allocation.get("date"),
                           allocationConfirmed=allocation.get("date") == day and allocated_project == pid,
                           allocationStarted=allocation.get("date") == day and allocation.get("attendanceStarted", False),
                           dailyWage=current.get("wage", w["rate"] if current.get("status") == "Present" else 0),
                           grossWages=gross, dailyPaid=paid, unpaidWages=max(0, gross - paid),
                           date=day, attendanceVersion=current.get("version", 0), daysPresent=sum({"Present": 1, "Half Day": Decimal("0.5")}.get(r["status"], 0) for r in logs),
                           nightShifts=sum(bool(r.get("nightShift")) for r in logs),
                           advanceDeductions=sum(r["amount"] for r in deductions), deductions=[clean(r) for r in deductions]))
    return result


def labour(identity, method, body, query, pk, org, pid):
    table = get_table(("WORKFORCE_TABLE"))
    day = str(body.get("date") or query.get("date") or now()[:10])
    date.fromisoformat(day)
    if not pid:
        require_role(identity, OPERATIONS_ADMIN, SUPER_ADMIN)
        if method == "GET":
            workers = (rows(table, f'ORG#{org}', 'WORKER#'))
            return [clean(w) for w in workers]
        operation = body.get("operation", "attendance" if body.get("workerId") or body.get("labourAttendanceId") else "register")
        if method != "POST" or operation not in {"register", "photo_upload", "gang_create", "gang_leader", "advance", "gang_advance_record", "worker_update", "worker_status", "worker_membership", "gang_update", "gang_status"}:
            raise ValueError("A projectId is required for allocation and attendance")
    if method == "GET":
        roster = query.get("roster") == "true"
        if roster:
            require_role(identity, OPERATIONS_ADMIN, SUPER_ADMIN)
        result = labour_list(table, pk, day, roster)
        if SUPERVISOR in identity.roles:
            result = [w for w in result if w["allocatedProjectId"] == pid]
        return result
    if method != "POST":
        raise ValueError("Use dated attendance submissions")
    from kinetic.shared.validation import _validate_data
    _validate_data("labour-attendance", body)
    if body.get('workerId') and body.get('labourAttendanceId') and body['workerId'] != body['labourAttendanceId']:
        raise ValueError('Conflicting worker identifiers')
    if body.get('requestId') and not re_id(str(body['requestId'])):
        raise ValueError('Invalid requestId')
    operation = body.get("operation", "attendance" if body.get("workerId") or body.get("labourAttendanceId") else "register")
    if operation == 'photo_upload':
        from kinetic.domains.workforce.identity import upload
        return upload(identity, body, org)
    if operation in {'worker_update', 'worker_status', 'worker_membership', 'gang_update', 'gang_status'}:
        from kinetic.domains.workforce.management import manage
        return manage(identity, table, body, org, pid)
    if operation == 'gang_advance_record':
        from kinetic.domains.workforce.gang_advances import record
        return record(identity, body, org, pid)
    if operation == 'advance' and not pid:
        from kinetic.domains.workforce.personal_advances import record
        return record(identity, body, org)
    if operation == 'gang_leader':
        require_role(identity, OPERATIONS_ADMIN, SUPER_ADMIN)
        if pid:
            raise ValueError('Assign gang leaders from the organization Workers page')
        gang_key = {'PK': f'ORG#{org}', 'SK': 'GANG#' + body['gangId']}
        gang = table.get_item(Key=gang_key, ConsistentRead=True).get('Item')
        leader_key = {'PK': f'ORG#{org}', 'SK': 'WORKER#' + body['leaderId']}
        leader = table.get_item(Key=leader_key, ConsistentRead=True).get('Item')
        if not gang or gang.get('status') != 'Active' or gang.get('orgId') != org:
            raise ValueError('Choose an active gang in this organization')
        if not leader or leader.get('orgId') != org or leader.get('gangId') != gang['gangId'] or leader.get('status', 'Active') != 'Active':
            raise ValueError('Choose a gang leader from this gang\'s members')
        if body['expectedVersion'] != gang.get('version', 0):
            raise ValueError('Gang changed. Refresh before assigning its leader.')
        updated = {**gang, 'leaderId': leader['workerId'], 'leaderName': leader['name'],
                   'version': gang.get('version', 0) + 1, 'updatedAt': now()}
        from kinetic.shared.values import versioned_put
        leader_check = {'TableName': table.name, 'Key': leader_key,
                        'ConditionExpression': 'gangId = :gid AND #name = :name AND (attribute_not_exists(#s) OR #s = :active)',
                        'ExpressionAttributeNames': {'#s': 'status', '#name': 'name'},
                        'ExpressionAttributeValues': {':gid': gang['gangId'], ':active': 'Active', ':name': leader['name']}}
        storage.transact(table, [versioned_put(table, gang, updated),
            {'ConditionCheck': leader_check},
            audit.operation(identity, 'gang.leader-assigned', gang, updated)])
        return clean(updated)
    if operation == 'gang_create':
        require_role(identity, OPERATIONS_ADMIN, SUPER_ADMIN)
        if pid:
            raise ValueError('Create gangs from the organization Workers page')
        name = ' '.join(str(body.get('name', '')).split())
        if not name or len(name) > 128:
            raise ValueError('Enter a gang name of up to 128 characters')
        gang_id = model.new_id('worker-gang', name.casefold())
        gang_key = {'PK': f'ORG#{org}', 'SK': 'GANG#' + gang_id}
        existing = next((row for row in rows(table, f'ORG#{org}', 'GANG#')
                         if row.get('name', '').casefold() == name.casefold()), None)
        if existing:
            if existing.get('attendanceMode') == 'headcount':
                raise ValueError('This name belongs to a retired headcount gang. Remove its old records before reusing the name.')
            if existing.get('status', 'Active') != 'Active':
                raise ValueError('This gang already exists. Reactivate it from Workforce management.')
            if 'memberIds' in body and set(existing.get('memberIds', [])) != set(body['memberIds']):
                raise ValueError('A gang with this name already exists with different members')
            return clean(existing)
        if table.get_item(Key=gang_key, ConsistentRead=True).get('Item'):
            # A renamed gang retains its identity; its former name can be reused.
            gang_id = model.new_id('worker-gang')
            gang_key = {'PK': f'ORG#{org}', 'SK': 'GANG#' + gang_id}
        gang = {**gang_key, 'gangId': gang_id, 'name': name, 'entityType': 'worker-gang',
                'orgId': org, 'status': 'Active', 'createdAt': now(), 'createdBy': identity.user_id}
        from kinetic.domains.workforce.management import claim_name
        name_claim = claim_name(table, org, gang_id, name)
        if 'memberIds' in body:
            member_ids = body['memberIds']
            if not member_ids or len(set(member_ids)) != len(member_ids):
                raise ValueError('Select onboarded labourers without duplicates')
            members = []
            for member_id in member_ids:
                member = table.get_item(Key={'PK': f'ORG#{org}', 'SK': 'WORKER#' + member_id}, ConsistentRead=True).get('Item')
                if not member or member.get('orgId') != org or member.get('gangId') or member.get('status') in {'Inactive', 'Archived'}:
                    raise ValueError('Select available onboarded labourers in this organization')
                members.append(member)
            gang.update(memberIds=member_ids, size=len(member_ids))
            operations = [{'Put': {'TableName': table.name, 'Item': gang, 'ConditionExpression': 'attribute_not_exists(PK)'}}, name_claim]
            for member in members:
                operations.append({'Update': {'TableName': table.name,
                    'Key': {'PK': member['PK'], 'SK': member['SK']},
                    'UpdateExpression': 'SET gangId = :gid, gangName = :name ADD #v :one',
                    'ExpressionAttributeNames': {'#v': 'version', '#s': 'status'},
                    'ConditionExpression': 'attribute_exists(PK) AND attribute_not_exists(gangId) AND (attribute_not_exists(#s) OR #s = :active)',
                    'ExpressionAttributeValues': {':gid': gang_id, ':name': name, ':one': 1, ':active': 'Active'}}})
            operations.append(audit.operation(identity, 'gang.created', after=gang))
            storage.transact(table, operations)
            return clean(gang)
        storage.transact(table, [{'Put': {'TableName': table.name, 'Item': gang, 'ConditionExpression': 'attribute_not_exists(PK)'}},
                                 name_claim, audit.operation(identity, 'gang.created', after=gang)])
        return clean(gang)
    if operation == "attendance":
        require_role(identity, OPERATIONS_ADMIN, SUPERVISOR)
    wid = body.get('workerId') or body.get('labourAttendanceId') or ((model.new_id('worker', body.get('requestId'))))
    model.validate_id('worker', wid)
    key = {"PK": (f'ORG#{org}'), "SK": (f'WORKER#{wid}')}
    worker = table.get_item(Key=key, ConsistentRead=True).get("Item")
    if operation in {"register", "register_allocate"}:
        require_role(identity, OPERATIONS_ADMIN, SUPER_ADMIN)
        if not str(body.get("name", "")).strip():
            raise ValueError("Worker name is required")
        rate = number(body.get("rate"), "Daily rate", True)
        from kinetic.domains.workforce.identity import validate as validate_identity
        identity_fields = validate_identity(body, org, wid)
        item = {**key, "labourAttendanceId": wid, "workerId": wid, "name": body["name"], "rate": rate, "type": body.get("type", "Skilled"),
                "bankName": body.get("bankName", ""), "accNo": body.get("accNo", ""), "entityType": "worker", "orgId": org,
                "projectId": pid, "createdAt": now(), "createdBy": identity.user_id}
        item.update(identity_fields)
        gang_operations = []
        if body.get('gangId'):
            gang = table.get_item(Key={'PK': f'ORG#{org}', 'SK': 'GANG#' + body['gangId']}, ConsistentRead=True).get('Item')
            if not gang or gang.get('orgId') != org or gang.get('status') != 'Active' or gang.get('attendanceMode') == 'headcount':
                raise ValueError('Choose an active gang in this organization')
            item.update(gangId=gang['gangId'], gangName=gang['name'])
        if operation == 'register_allocate':
            item['onboardedDate'] = day
            item['requestId'] = body['requestId']
        if (worker):
            if any(worker.get(field) != item.get(field) for field in ('name', 'rate', 'type', 'bankName', 'accNo', 'projectId', 'gangId', 'onboardedDate', 'aadhaarNumber', 'photoKey')):
                raise ValueError('Worker ID already used for different data')
            return clean(worker)
        if body.get('gangId'):
            from kinetic.domains.workforce.management import revised
            from kinetic.shared.values import versioned_put
            member_ids = [row['workerId'] for row in rows(table, f'ORG#{org}', 'WORKER#') if row.get('gangId') == gang['gangId']]
            if len(member_ids) >= 80:
                raise ValueError('A gang can have at most 80 members')
            member_ids.append(wid)
            gang_operations.append(versioned_put(table, gang, revised(gang, memberIds=member_ids, size=len(member_ids))))
        if operation == 'register_allocate':
            payroll = get_table('PAYROLL_TABLE')
            cycle_key = {'PK': pk, 'SK': f'PAYROLL#{day[:7]}'}
            if payroll.get_item(Key=cycle_key, ConsistentRead=True).get('Item'):
                raise ValueError('Payroll is already generated for this month. Reopen the unpaid cycle before onboarding to this date.')
            allocation = {'PK': f'ORG#{org}', 'SK': f'ALLOCATION#{wid}#{day}',
                          'entityType': 'worker-allocation', 'workerId': wid, 'labourId': wid,
                          'projectId': pid, 'orgId': org, 'date': day, 'version': 1,
                          'confirmedBy': identity.user_id, 'confirmedAt': now()}
            storage.transact(table, gang_operations + [
                {'Put': {'TableName': table.name, 'Item': item, 'ConditionExpression': 'attribute_not_exists(PK)'}},
                {'Put': {'TableName': table.name, 'Item': allocation, 'ConditionExpression': 'attribute_not_exists(PK)'}},
                {'ConditionCheck': {'TableName': payroll.name, 'Key': cycle_key, 'ConditionExpression': 'attribute_not_exists(PK)'}},
                {'Update': {'TableName': table.name, 'Key': {'PK': pk, 'SK': 'MONTH#' + day[:7]},
                            'UpdateExpression': 'ADD revision :one', 'ExpressionAttributeValues': {':one': 1}}},
                audit.operation(identity, 'worker.created', after=item),
                audit.operation(identity, 'worker.allocated', after=allocation),
            ])
            return clean(item)
        storage.transact(table, gang_operations + [
            {'Put': {'TableName': table.name, 'Item': item, 'ConditionExpression': 'attribute_not_exists(PK)'}},
            audit.operation(identity, 'worker.created', after=item),
        ])
        return clean(item)
    if not worker or worker.get("orgId") != org:
        raise ValueError("Worker does not exist in this organization")
    if worker.get('status', 'Active') != 'Active' and operation in {'allocate', 'attendance', 'advance'}:
        raise ValueError('Reactivate this labourer before recording new attendance, allocations or advances')
    if operation == 'advance' and worker.get('gangId'):
        raise ValueError('Record this advance for the whole gang through its assigned leader')
    allocation_key = {"PK": f"ORG#{org}", "SK": f"ALLOCATION#{wid}#{day}"}
    if operation == "allocate":
        require_role(identity, OPERATIONS_ADMIN, SUPER_ADMIN)
        target = str(body.get("targetProjectId") or pid)
        project = get_table("PROJECTS_TABLE").get_item(Key={"PK": f"ORG#{org}", "SK": f"PROJECT#{target}"}, ConsistentRead=True).get("Item")
        if not project or project.get("orgId") != org:
            raise AuthorizationError("Choose a project in this organization")
        item = {**allocation_key, "entityType": "worker-allocation", "labourId": wid, "projectId": target,
                "orgId": org, "date": day, "confirmedBy": identity.user_id, "confirmedAt": now()}
        allocation_put = {"TableName": table.name, "Item": item, "ConditionExpression": "attribute_not_exists(attendanceStarted)"}
        prior = table.get_item(Key=allocation_key, ConsistentRead=True).get('Item', {})
        version = prior.get('version', 0)
        if prior.get('attendanceStarted'):
            raise ValueError('Attendance has already started for this worker and date; the allocation is locked')
        if body.get('expectedVersion') is not None and body['expectedVersion'] != version:
            raise ValueError('Allocation changed. Refresh the worker list before confirming.')
        item['version'] = version + 1
        allocation_put['ExpressionAttributeNames'] = {'#version': 'version'}
        if 'version' in prior:
            allocation_put['ConditionExpression'] += ' AND #version = :version'
            allocation_put['ExpressionAttributeValues'] = {':version': version}
        else:
            allocation_put['ConditionExpression'] += ' AND attribute_not_exists(#version)'
        storage.transact(table, [
            {"Put": allocation_put},
            audit.operation(identity, "worker.allocated", before=(prior), after=item),
        ])
        return clean(item)
    if operation in {'advance_clear', 'advance_delete'}:
        require_role(identity, OPERATIONS_ADMIN, SUPER_ADMIN)
        model.validate_id('record', body['advanceId'])
        key = {'PK': pk, 'SK': f"WORKER-ADVANCE#{wid}#{day}#{body['advanceId']}"}
        receipt_key = {'PK': pk, 'SK': 'WORKER-ADVANCE-ACTION#' + model.new_id('record', body['requestId'])}
        action = {'operation': operation, 'workerId': wid, 'advanceId': body['advanceId'],
                  'date': day, 'expectedVersion': body['expectedVersion']}
        if operation == 'advance_clear':
            action['amount'] = number(body.get('amount'), 'Amount to clear', True)
        receipt = table.get_item(Key=receipt_key, ConsistentRead=True).get('Item')
        if receipt:
            if receipt['action'] != action:
                raise ValueError('Request ID already used for a different advance action')
            return clean(receipt['result'])
        prior = table.get_item(Key=key, ConsistentRead=True).get('Item')
        if not prior or prior.get('workerId') != wid or prior.get('entityType') != 'worker-advance':
            raise ValueError('Advance does not exist for this worker and project')
        if prior.get('status') in {'Deleted', 'Cleared'}:
            raise ValueError('This advance has already been removed or cleared')
        version = prior.get('version', 0)
        if body['expectedVersion'] != version:
            raise ValueError('Advance changed. Refresh the worker profile and try again.')
        remaining = prior.get('remainingAmount', prior['amount'])
        reduction = action['amount'] if operation == 'advance_clear' else remaining
        if reduction > remaining:
            raise ValueError('Amount to clear cannot exceed the remaining advance')
        item = {**prior, 'remainingAmount': remaining - reduction, 'version': version + 1,
                'updatedAt': now(), 'updatedBy': identity.user_id}
        if operation == 'advance_delete':
            item['status'] = 'Deleted'
        else:
            item['clearedAmount'] = prior.get('clearedAmount', 0) + reduction
            item['status'] = 'Cleared' if item['remainingAmount'] == 0 else 'Active'
        condition = 'attribute_exists(PK) AND ' + ('#version = :version' if 'version' in prior else 'attribute_not_exists(#version)')
        put = {'TableName': table.name, 'Item': item, 'ConditionExpression': condition,
               'ExpressionAttributeNames': {'#version': 'version'}}
        if 'version' in prior:
            put['ExpressionAttributeValues'] = {':version': version}
        storage.transact(table, advance_lock(table, pk, day[:7]) + [
            {'Put': put},
            {'Put': {'TableName': table.name, 'Item': {**receipt_key, 'action': action, 'result': item},
                     'ConditionExpression': 'attribute_not_exists(PK)'}},
            {'Update': {'TableName': table.name, 'Key': {'PK': pk, 'SK': f'WORKER-ADVANCE-MONTH#{wid}#{day[:7]}'},
                        'UpdateExpression': 'ADD amount :delta', 'ExpressionAttributeValues': {':delta': -reduction}}},
            audit.operation(identity, 'worker.advance-cleared' if operation == 'advance_clear' else 'worker.advance-deleted', before=prior, after=item),
        ])
        return clean(item)
    if operation == "advance":
        require_role(identity, OPERATIONS_ADMIN, SUPER_ADMIN)
        amount = number(body.get('amount'), 'Advance amount', True)
        description = str(body.get('description', '')).strip()
        if not description:
            raise ValueError('Advance description is required')
        advance_id = model.new_id('record', body['requestId'])
        item = {'PK': pk, 'SK': f'WORKER-ADVANCE#{wid}#{day}#{advance_id}',
                'entityType': 'worker-advance', 'advanceId': advance_id, 'projectId': pid,
                'workerId': wid, 'amount': amount, 'remainingAmount': amount, 'clearedAmount': 0, 'version': 0, 'status': 'Active', 'description': description, 'date': day,
                'orgId': org, 'createdBy': identity.user_id, 'createdAt': now(), 'requestId': body['requestId']}
        prior = table.get_item(Key={'PK': pk, 'SK': item['SK']}, ConsistentRead=True).get('Item')
        if prior:
            if any(prior.get(field) != item.get(field) for field in ('workerId', 'amount', 'description', 'date')):
                raise ValueError('Request ID already used for a different advance')
            return clean(prior)
        # Advances remain separate cash records; payroll snapshots recover them.
        payroll = get_table('PAYROLL_TABLE')
        cycle_key = {'PK': pk, 'SK': 'PAYROLL#' + day[:7]}
        cycle = payroll.get_item(Key=cycle_key, ConsistentRead=True).get('Item')
        cycle_check = {'TableName': payroll.name, 'Key': cycle_key,
                       'ConditionExpression': 'attribute_not_exists(PK)'}
        if cycle:
            item['excludedPayrollCycleId'] = cycle['cycleId']
            cycle_check.update(ConditionExpression='cycleId = :cycle',
                               ExpressionAttributeValues={':cycle': cycle['cycleId']})
        storage.transact(table, [
            {'ConditionCheck': cycle_check},
            {'Update': {'TableName': table.name, 'Key': {'PK': pk, 'SK': 'MONTH#' + day[:7]},
                        'UpdateExpression': 'ADD revision :one', 'ExpressionAttributeValues': {':one': 1}}},
            {'Put': {'TableName': table.name, 'Item': item, 'ConditionExpression': 'attribute_not_exists(PK)'}},
            {'Update': {'TableName': table.name, 'Key': {'PK': pk, 'SK': f'WORKER-ADVANCE-MONTH#{wid}#{day[:7]}'},
                        'UpdateExpression': 'ADD amount :amount', 'ExpressionAttributeValues': {':amount': amount}}},
            audit.operation(identity, 'worker.advance-recorded', after=item),
        ])
        return clean(item)
    cycle = get_table(("PAYROLL_TABLE")).get_item(Key={"PK": pk, "SK": f"PAYROLL#{day[:7]}"}, ConsistentRead=True).get("Item")
    if cycle:
        raise ValueError("Attendance and deductions are locked after the payroll cycle is generated")
    if operation == "debit":
        require_role(identity, OPERATIONS_ADMIN, SUPER_ADMIN)
        amount = number(body.get("amount"), "Deduction", True)
        if not str(body.get("description", "")).strip():
            raise ValueError("Deduction description is required")
        deduction_id = (model.new_id("deduction", body.get("requestId")))
        item = {"PK": pk, "SK": model.deduction_key(day, deduction_id), "entityType": "deduction", "deductionId": deduction_id, "projectId": pid, "workerId": wid, "labourId": wid, "amount": amount,
                "description": body["description"], "date": day, "orgId": org, "createdBy": identity.user_id, "requestId": body.get('requestId')}
        prior = table.get_item(Key={'PK': pk, 'SK': item['SK']}, ConsistentRead=True).get('Item')
        if prior:
            if any(prior.get(field) != item.get(field) for field in ('workerId', 'amount', 'description', 'date')):
                raise ValueError('Request ID already used for a different deduction')
            return clean(prior)
        storage.transact(table, [
            {"ConditionCheck": {"TableName": get_table(("PAYROLL_TABLE")).name, "Key": {"PK": pk, "SK": f"PAYROLL#{day[:7]}"}, "ConditionExpression": "attribute_not_exists(PK)"}},
            {"Put": {"TableName": table.name, "Item": item, "ConditionExpression": "attribute_not_exists(PK)"}},
            {"Update": {"TableName": table.name, "Key": {"PK": pk, "SK": f"MONTH#{day[:7]}"}, "UpdateExpression": "ADD revision :one", "ExpressionAttributeValues": {":one": 1}}},
            audit.operation(identity, "worker.deduction-created", after=item),
        ])
        return clean(item)
    if operation != "attendance" or body.get("status") not in {"Present", "Half Day", "Absent"}:
        raise ValueError("Select Present, Half Day, or Absent")
    night_shift = body.get("nightShift", False)
    if not isinstance(night_shift, bool):
        raise ValueError("Night shift must be true or false")
    if body["status"] == "Absent" and night_shift:
        raise ValueError("An absent worker cannot have a night shift")
    extra_half_day = body.get("extraHalfDay", False)
    if not isinstance(extra_half_day, bool):
        raise ValueError("Extra half day must be true or false")
    if extra_half_day and (body["status"] != "Present" or night_shift):
        raise ValueError("Extra half day requires Present attendance without a night shift")
    payment_status = body.get("paymentStatus", "Not paid")
    if payment_status not in {"Paid", "Not paid"}:
        raise ValueError("Select Paid or Not paid")
    if body["status"] == "Absent" and payment_status == "Paid":
        raise ValueError("An absent worker has no daily wage to mark paid")
    allocation = table.get_item(Key=allocation_key, ConsistentRead=True).get("Item")
    if not allocation or allocation.get("projectId") != pid:
        raise AuthorizationError("The admin must confirm this worker's project allocation for this date first")
    existing = table.get_item(Key={"PK": pk, "SK": model.daily_key(wid, day)}, ConsistentRead=True).get("Item", {})
    version = existing.get("version", 0)
    expected = body.get("expectedVersion")
    if expected is not None and (isinstance(expected, bool) or not isinstance(expected, (int, Decimal))):
        raise ValueError("Attendance changed. Refresh before saving your correction.")
    rate = existing.get("rate", worker["rate"])
    item = {"PK": pk, "SK": model.daily_key(wid, day), "labourId": wid, "date": day, "status": body["status"],
            "entityType": "daily-wage", "workerId": wid, "attendanceId": (model.new_id("attendance", f"{org}|{wid}|{day}")), "paymentStatus": payment_status, "rate": rate,
            "wage": daily_wage(rate, body["status"], night_shift, extra_half_day),
            "nightShift": night_shift, "extraHalfDay": extra_half_day, "orgId": org, "projectId": pid, "updatedAt": now(),
            "createdAt": existing.get("createdAt", now()), "createdBy": existing.get("createdBy", identity.user_id),
            "updatedBy": identity.user_id, "version": version + 1}
    # Corrections retain the gang recorded when these wages were first earned.
    source = existing if existing else worker
    if source.get('gangId'):
        item.update(gangId=source['gangId'], gangName=source.get('gangName', ''))
    if existing and all(existing.get(field, False if field in {"nightShift", "extraHalfDay"} else None) == item[field]
                        for field in ("status", "paymentStatus", "wage", "nightShift", "extraHalfDay")):
        return clean(existing)
    if expected is not None and expected != version:
        raise ValueError("Attendance changed. Refresh before saving your correction.")
    reason = body.get("correctionReason")
    if existing.get("paymentStatus") == "Paid":
        if expected is None or not isinstance(reason, str) or not reason.strip():
            raise ValueError("A reason and current attendance version are required to correct a paid wage")
        if len(reason.strip()) > 500:
            raise ValueError("Correction reason must be at most 500 characters")
    put_operation = {"TableName": table.name, "Item": item,
                     "ConditionExpression": "attribute_not_exists(#v)" if "version" not in existing else "#v = :v",
                     "ExpressionAttributeNames": {"#v": "version"}}
    if "version" in existing:
        put_operation["ExpressionAttributeValues"] = {":v": version}
    storage.transact(table, [
        {"Update": {"TableName": table.name, "Key": allocation_key, "UpdateExpression": "SET attendanceStarted = :yes", "ConditionExpression": "projectId = :pid", "ExpressionAttributeValues": {":yes": True, ":pid": pid}}},
        {"ConditionCheck": {"TableName": get_table(("PAYROLL_TABLE")).name, "Key": {"PK": pk, "SK": f"PAYROLL#{day[:7]}"}, "ConditionExpression": "attribute_not_exists(PK)"}},
        {"Put": put_operation},
        {"Update": {"TableName": table.name, "Key": {"PK": pk, "SK": f"MONTH#{day[:7]}"}, "UpdateExpression": "ADD revision :one", "ExpressionAttributeValues": {":one": 1}}},
        audit.operation(identity, "daily-wage.corrected" if existing else "daily-wage.created", existing or None, item, reason.strip() if isinstance(reason, str) else None),
    ])
    return clean(item)
