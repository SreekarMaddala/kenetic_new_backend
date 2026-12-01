"""Salary configuration, immutable payroll generation and settlement."""
from kinetic.shared.auth import AuthorizationError, OPERATIONS_ADMIN, SUPER_ADMIN, require_role
from kinetic.accounting import audit
from kinetic.domains.workforce import gang_advances
from kinetic.domains.workforce import personal_advances
from kinetic.domains.workforce import legacy_gang_payroll
from kinetic.shared import model
from kinetic.domains.payroll import records as payroll_records
from kinetic.domains.payroll import settlement as payroll_settlement
from kinetic.accounting import transactions as storage
from kinetic.domains.workforce import views as worker_views
from datetime import date
from kinetic.shared.database import get_table
import uuid
from kinetic.shared.values import _batch_get, clean, now, number, rows
from kinetic.domains.workforce.workers import labour_list


def payroll(identity, method, path, body, pk, pid, org, query=None):
    query = query or {}
    table = get_table(("PAYROLL_TABLE"))
    if path.endswith("/me"):
        if method != "GET":
            raise AuthorizationError("Personal salary is read-only")
        profile = table.get_item(Key={"PK": pk, "SK": f"SALARY#{identity.user_id}"}, ConsistentRead=True).get("Item")
        history = []
        for saved_cycle in rows(table, pk, "PAYROLL#"):
            cycle = dict(saved_cycle)
            member = payroll_records.employee_entry(table, cycle, identity.user_id)
            cycle['staff'] = [member] if member else []
            for member in cycle.get("staff", []):
                if member.get("labourId") == identity.user_id and member.get("salary"):
                    history.append({"month": cycle["month"], "status": 'Paid' if payroll_settlement.member_paid(cycle, member) else 'Pending',
                                    "gross": member["gross"], "deductions": member["deductions"],
                                    "net": member["net"], "paidAt": cycle.get('paidGroups', {}).get('staff', {}).get('paidAt', cycle.get("paidAt"))})
        return {"profile": clean(profile) if profile else None, "history": sorted(history, key=lambda item: item["month"], reverse=True)}
    if method == "DELETE":
        require_role(identity, OPERATIONS_ADMIN, SUPER_ADMIN)
        month = path.rsplit("/", 1)[-1]
        date.fromisoformat(month + "-01")
        key = {"PK": pk, "SK": f"PAYROLL#{month}"}
        old = table.get_item(Key=key, ConsistentRead=True).get("Item")
        if not old or old.get("status") != "Pending" or old.get('paidGroups'):
            raise ValueError("Only unpaid payroll cycles can be reopened")
        archived = dict(old, SK=f"PAYROLL-HISTORY#{month}#{uuid.uuid4().hex}", entityType="payroll-history", reopenedAt=now(), reopenedBy=identity.user_id)
        storage.transact(table, [
            {"Put": {"TableName": table.name, "Item": archived}},
            {"Delete": {"TableName": table.name, "Key": key, "ConditionExpression": "#s = :pending AND createdAt = :created", "ExpressionAttributeNames": {"#s": "status"}, "ExpressionAttributeValues": {":pending": "Pending", ":created": old["createdAt"]}}},
            audit.operation(identity, "payroll.reopened", old, archived),
        ] + legacy_gang_payroll.payroll_account_operations(get_table('WORKFORCE_TABLE'), identity, old,
                                                     payroll_records.expand(table, old)['staff'], False)
          + gang_advances.payroll_operations(get_table('WORKFORCE_TABLE'), old, set(old.get('gangAdvanceRecoveries', {})), False)
          + personal_advances.payroll_operations(get_table('WORKFORCE_TABLE'), old,
                {entry['group'] for entry in old.get('workerAdvanceRecoveries', {}).values()}, False))
        return {"reopened": True}
    if path.endswith("/staff"):
        if method == "GET":
            return [clean(i) for i in rows(table, pk, "SALARY#")]
        require_role(identity, OPERATIONS_ADMIN, SUPER_ADMIN)
        if method != "POST":
            raise ValueError("Use POST to configure a salary")
        employee_id = str(body.get("employeeId", ""))
        employee = get_table("USERS_TABLE").get_item(Key={"PK": f"ORG#{org}", "SK": f"USER#{employee_id}"}, ConsistentRead=True).get("Item")
        if not employee or employee.get("orgId") != org or employee.get("status") != "Active":
            raise ValueError("Choose an active employee in this organization")
        amounts = {field: number(body.get(field, 0), field) for field in ["basic", "hra", "conveyance", "medical", "pf", "esi", "tds"]}
        if amounts["basic"] <= 0:
            raise ValueError("Basic salary must be positive")
        if sum(amounts[f] for f in ["pf", "esi", "tds"]) > sum(amounts[f] for f in ["basic", "hra", "conveyance", "medical"]):
            raise ValueError("Salary deductions exceed gross salary")
        item = {"PK": pk, "SK": f"SALARY#{employee_id}", "employeeId": employee_id, "name": employee.get("name", employee_id),
                "orgId": org, "projectId": pid, "entityType": "salary", "updatedAt": now(), **amounts}
        before = table.get_item(Key={"PK": pk, "SK": item["SK"]}, ConsistentRead=True).get("Item")
        version = (before or {}).get("version")
        item["version"] = (version or 0) + 1
        salary_put = {"TableName": table.name, "Item": item,
                      "ConditionExpression": "attribute_not_exists(#v)" if version is None else "#v = :v",
                      "ExpressionAttributeNames": {"#v": "version"}}
        if version is not None:
            salary_put["ExpressionAttributeValues"] = {":v": version}
        storage.transact(table, [
            {"Put": salary_put},
            {"Update": {"TableName": table.name, "Key": {"PK": pk, "SK": "SALARY-REVISION"}, "UpdateExpression": "ADD revision :one", "ExpressionAttributeValues": {":one": 1}}},
            audit.operation(identity, "salary.configured", before, item),
        ])
        return clean(item)
    if method == "GET":
        if query.get('month'):
            month = query['month']
            if len(month) != 7:
                raise ValueError('Month must use YYYY-MM')
            date.fromisoformat(month + '-01')
            item = table.get_item(Key={'PK': pk, 'SK': f'PAYROLL#{month}'}, ConsistentRead=True).get('Item')
            if query.get('includeArrears') == 'true':
                result = []
                for older in rows(table, pk, 'PAYROLL#'):
                    if older['month'] >= month or older.get('status') == 'Paid':
                        continue
                    expanded = payroll_records.expand(table, older)
                    if any(not member.get('salary') and expanded['memberPayments'][member['labourId']]['settlementNet'] > expanded['memberPayments'][member['labourId']]['payrollPaid'] for member in expanded['staff']):
                        result.append(clean(expanded))
                if item:
                    result.append(clean(payroll_records.expand(table, item)))
                return sorted(result, key=lambda cycle: cycle['month'])
            return [clean(payroll_records.expand(table, item))] if item else []
        return [clean(payroll_records.expand(table, i)) for i in rows(table, pk, "PAYROLL#")]
    require_role(identity, OPERATIONS_ADMIN, SUPER_ADMIN)
    month = str(body.get("month", ""))
    date.fromisoformat(month + "-01")
    if len(month) != 7:
        raise ValueError("Month must use YYYY-MM")
    key = {"PK": pk, "SK": f"PAYROLL#{month}"}
    old = table.get_item(Key=key, ConsistentRead=True).get("Item")
    if path.endswith("/disburse"):
        if method != "POST":
            raise ValueError("Use POST to record payroll settlement")
        if not old:
            raise ValueError("Generate and review this payroll cycle first")
        return payroll_settlement.settle(table, identity, old, body)
    if method != "POST":
        raise ValueError("Payroll cycles are immutable")
    if old:
        return clean(payroll_records.expand(table, old))
    workforce = get_table(("WORKFORCE_TABLE"))
    revision_key = {"PK": pk, "SK": f"MONTH#{month}"}
    revision = workforce.get_item(Key=revision_key, ConsistentRead=True).get("Item", {}).get("revision")
    salary_revision_key = {"PK": pk, "SK": "SALARY-REVISION"}
    salary_revision = table.get_item(Key=salary_revision_key, ConsistentRead=True).get("Item", {}).get("revision")
    workers = labour_list(workforce, pk, month + "-01")
    advance_totals = worker_views.batch_rows(workforce, [
        {'PK': pk, 'SK': f"WORKER-ADVANCE-MONTH#{worker['workerId']}#{month}"} for worker in workers
    ])
    staff = []
    for w in workers:
        gross = w["grossWages"]
        advances = advance_totals.get((pk, f"WORKER-ADVANCE-MONTH#{w['workerId']}#{month}"), {}).get('amount', 0)
        deductions = w['advanceDeductions'] + advances
        if deductions + w["dailyPaid"] > gross:
            raise ValueError(f"Deductions exceed wages for {w['name']}; correct deductions before generating payroll")
        staff.append({"labourId": w["labourAttendanceId"], "name": w["name"], "type": w.get("type", "Labour"), "rate": w["rate"], "daysPresent": w["daysPresent"],
                      "gangId": w.get('gangId', ''), "gangName": w.get('gangName', 'Individual workers'),
                      "nightShifts": w["nightShifts"], "gross": gross, "deductions": deductions,
                      "advanceRecovery": advances, "otherDeductions": w['advanceDeductions'],
                      "dailyPaid": w["dailyPaid"], "net": gross - deductions - w["dailyPaid"]})
    profiles = rows(table, pk, "SALARY#")
    employees = _batch_get(get_table("USERS_TABLE"), [
        {"PK": f"ORG#{org}", "SK": f"USER#{profile['employeeId']}"} for profile in profiles
    ])
    for profile in profiles:
        employee = employees.get((f"ORG#{org}", f"USER#{profile['employeeId']}"))
        if not employee or employee.get("status") != "Active":
            continue
        gross = sum(profile.get(f, 0) for f in ["basic", "hra", "conveyance", "medical"])
        deductions = sum(profile.get(f, 0) for f in ["pf", "esi", "tds"])
        staff.append({"labourId": profile["employeeId"], "name": profile["name"], "gross": gross, "deductions": deductions, "net": gross - deductions, "salary": clean(profile)})
    if not staff:
        raise ValueError("Register workers or configure staff salaries first")
    worker_recoveries, worker_operations = personal_advances.reserve(workforce, org, staff, month)
    gang_recoveries, gang_operations = gang_advances.reserve(workforce, org, staff, month)
    item = {**key, "cycleId": (model.new_id("payroll")), "month": month, "projectId": pid, "orgId": org, "entityType": "payroll", "status": "Pending",
            "staff": staff, "amount": sum(w["net"] for w in staff) - sum(entry['amount'] for entry in gang_recoveries.values()),
            "gangAdvanceRecoveries": gang_recoveries, "gangAdvanceVersion": 1, "createdAt": now(), "createdBy": identity.user_id,
            "workerAdvanceRecoveries": worker_recoveries,
            "settlementVersion": 1, "advanceRecoveryVersion": 1, "paidAmount": 0, "paidGroups": {}}
    build = (payroll_records.save_entries(table, item))
    check = {"TableName": workforce.name, "Key": revision_key, "ConditionExpression": "attribute_not_exists(revision)" if revision is None else "revision = :revision"}
    if revision is not None:
        check["ExpressionAttributeValues"] = {":revision": revision}
    salary_check = {"TableName": table.name, "Key": salary_revision_key,
                    "ConditionExpression": "attribute_not_exists(revision)" if salary_revision is None else "revision = :revision"}
    if salary_revision is not None:
        salary_check["ExpressionAttributeValues"] = {":revision": salary_revision}
    operations = [
        {"Put": {"TableName": table.name, "Item": item, "ConditionExpression": "attribute_not_exists(PK)"}},
        {"ConditionCheck": check},
        {"ConditionCheck": salary_check},
        audit.operation(identity, "payroll.generated", after=item),
    ]
    if build:
        operations.append(payroll_records.publish_operation(table, build))
    operations.extend(gang_operations)
    operations.extend(worker_operations)
    storage.transact(table, operations)
    return clean(payroll_records.expand(table, item))
