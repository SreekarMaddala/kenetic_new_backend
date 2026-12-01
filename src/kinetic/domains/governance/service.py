"""Executive reporting, settings and payroll endpoint orchestration."""

from datetime import datetime, timezone
from boto3.dynamodb.conditions import Key
from kinetic.shared.database import get_table
from kinetic.shared.http import _response
from kinetic.shared.serialization import _clean
from kinetic.shared.queries import _all_items

from kinetic.domains.governance import reporting
from kinetic.domains.payroll.service import payroll
def before_collection(r):
    method = r.method
    path = r.path
    query = r.query
    org_id = r.org_id
    if method == "GET" and path in {"/dashboard/analytics", "/reports/executive"}:
        period = reporting.report_period(query) if path == "/reports/executive" else None
        projects = _all_items(get_table("PROJECTS_TABLE"), KeyConditionExpression=Key("PK").eq(f"ORG#{org_id}") & Key("SK").begins_with("PROJECT#"))
        projects = reporting.project_totals(projects, org_id, period)
        if path.endswith("analytics"):
            approvals = reporting.approval_queue(org_id)
            result = {"totalProjects": len(projects), "activeProjects": sum(p.get("status") not in {"Completed", "Archived"} for p in projects),
                      "totalBudget": sum(p.get("budget", 0) for p in projects), "totalSpent": sum(p.get("spent", 0) for p in projects),
                      "pendingApprovals": len(approvals), "approvals": approvals}
            count = get_table('REPORTING_TABLE').get_item(Key={'PK': 'ORG#' + org_id, 'SK': 'SUMMARY#APPROVALS'}, ConsistentRead=True).get('Item', {}).get('amount', 0)
            result.update(pendingApprovals=count, approvalsLimited=count > len(approvals))
        else:
            result = {"projectSummaries": [_clean(p) for p in projects],
                      "totalExpenses": (reporting.expense_total(org_id, period)),
                      "generatedAt": datetime.now(timezone.utc).isoformat()}
        return _response(200, {"success": True, "data": result})
    return None

def execute(r):
    identity = r.identity
    method = r.method
    path = r.path
    data = r.data
    query = r.query
    resource = r.resource
    pk = r.pk
    project_id = r.project_id
    org_id = r.org_id
    if resource == 'payroll':
        return _response(200, {'success': True, 'data': payroll(identity, method, path, data, pk, project_id, org_id, query)})

    return None
