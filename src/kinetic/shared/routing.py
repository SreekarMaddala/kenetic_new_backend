"""Public route recognition and stable entity identifiers."""
import re
from kinetic.shared.auth import SUPER_ADMIN, OPERATIONS_ADMIN, SUPERVISOR
DOMAIN_CONFIG = {
    "platform-admin": ("ORGANIZATIONS_TABLE", (SUPER_ADMIN, OPERATIONS_ADMIN)),
    "projects": ("PROJECTS_TABLE", (SUPERVISOR, OPERATIONS_ADMIN, SUPER_ADMIN)),
    "project-commercial": ("PROJECTS_TABLE", (SUPERVISOR, OPERATIONS_ADMIN, SUPER_ADMIN)),
    "workforce": ("FIELD_OPERATIONS_TABLE", (SUPERVISOR, OPERATIONS_ADMIN, SUPER_ADMIN)),
    "field-operations": ("FIELD_OPERATIONS_TABLE", (SUPERVISOR, OPERATIONS_ADMIN, SUPER_ADMIN)),
    "site-control": ("SITE_CONTROL_TABLE", (SUPERVISOR, OPERATIONS_ADMIN, SUPER_ADMIN)),
    "document-control": ("DOCUMENT_CONTROL_TABLE", (OPERATIONS_ADMIN, SUPER_ADMIN)),
    "supply-chain": ("INVENTORY_TABLE", (OPERATIONS_ADMIN, SUPER_ADMIN)),
    "finance": ("FINANCE_TABLE", (OPERATIONS_ADMIN, SUPER_ADMIN)),
    "governance": ("SETTINGS_TABLE", (OPERATIONS_ADMIN, SUPER_ADMIN)),
}

PAYMENT_WORKSPACE = re.compile(
    r'/projects/[^/]+/payments/subcontractor/(bills|advances)'
    r'(?:/models(?:/([a-f0-9]{32})(?:/records(?:/([a-f0-9]{32})(?:/(transactions))?)?)?)?)?'
)
ID_FIELDS = {
    "organization": "orgId",
    "user": "employeeId",
    "project": "projectId",
    "milestone": "milestoneId",
    "boq": "boqId",
    "subcontractor": "subcontractorId",
    "attendance": "attendanceId",
    "labour-attendance": "labourAttendanceId",
    "dpr": "dprId",
    "material": "materialId",
    "logistics-trip": "tripId",
    "issue": "issueId",
    "inspection": "inspectionId",
    "equipment": "equipmentId",
    "drawing": "drawingId",
    "document": "documentId",
    "vendor": "vendorId",
    "inventory-item": "itemId",
    "warehouse-event": "warehouseEventId",
    "bill": "billId",
    "expense": "expenseId",
    "payment": "paymentId",
    "payroll": "cycleId",
    "setting": "settingKey",
    "record": "recordId",
}

def _resource(path):
    """Return a stable entity name from every supported frontend route."""
    if PAYMENT_WORKSPACE.fullmatch(path):
        return "subcontractor-payment-workspace"
    segments = path.strip("/").split("/")
    # Identify the collection, never a user-controlled record ID later in the URL.
    if segments[0] == "super-admin":
        return {"organizations": "organization", "employees": "user"}.get(segments[1], "record")
    if segments[0] == "employees":
        return "user"
    if segments[0] == "projects":
        if len(segments) <= 2 or segments[2] in {"status", "invitation"}:
            return "project"
        path = "/" + segments[2]
    elif segments[0] == "supervisor":
        path = "/" + "/".join(segments[1:3] if segments[1] == "materials" else segments[1:2])
    elif segments[0] == "warehouse":
        path = "/" + "/".join(segments[:2])
    else:
        path = "/" + segments[0]
    rules = (
        (r"/organizations", "organization"), (r"/employees", "user"),
        (r"/milestones", "milestone"), (r"/boq", "boq"),
        (r"/subcontractors", "subcontractor"), (r"/labour", "labour-attendance"),
        (r"/attendance", "attendance"), (r"/dpr", "dpr"),
        (r"/materials/(grn|indents|stock)", "material"), (r"/logistics", "logistics-trip"),
        (r"/issues", "issue"), (r"/inspections", "inspection"), (r"/equipment", "equipment"),
        (r"/drawings", "drawing"), (r"/documents", "document"),
        (r"/vendors", "vendor"), (r"/inventory", "inventory-item"),
        (r"/warehouse/(grn|issue-vouchers|adjustments)", "warehouse-event"),
        (r"/bills", "bill"), (r"/expenses", "expense"), (r"/payments", "payment"),
        (r"/payroll", "payroll"), (r"/settings", "setting"), (r"/projects", "project"),
    )
    for pattern, name in rules:
        if re.search(pattern, path):
            return name
    return "record"

def _project_id(path):
    match = re.search(r"/projects/([^/]+)", path)
    return match.group(1) if match else None

def _item_id(path, resource):
    segments = [part for part in path.split("/") if part]
    resource_markers = {
        "project": "projects", "organization": "organizations", "user": "employees",
        "vendor": "vendors", "inventory-item": "inventory", "payment": "payments",
        "boq": "boq", "subcontractor": "subcontractors", "drawing": "drawings",
        "milestone": "milestones", "document": "documents", "bill": "bills", "expense": "expenses",
        "issue": "issues", "inspection": "inspections", "equipment": "equipment",
        "payroll": "payroll", "dpr": "dpr",
    }
    marker = resource_markers.get(resource)
    if marker:
        index = 2 if segments[0] == "projects" and resource != "project" else 1 if segments[0] in {"super-admin", "supervisor"} else 0
        if index < len(segments) and segments[index] == marker and index + 1 < len(segments):
            return segments[index + 1]
    if resource == "material" and len(segments) >= 4 and segments[0] == "supervisor" and segments[1] == "materials" and segments[2] in {"grn", "indents", "stock"}:
        return segments[3]
    if resource == "logistics-trip" and len(segments) >= 4 and segments[0] == "supervisor" and segments[1] == "logistics" and segments[2] == "trips":
        return segments[3]
    if resource == "labour-attendance" and len(segments) >= 4 and segments[0] == "supervisor" and segments[1] == "labour" and segments[2] == "attendance":
        return segments[3]
    if resource == "warehouse-event" and len(segments) >= 3 and segments[0] == "warehouse" and segments[1] in {"grn", "issue-vouchers", "adjustments"}:
        return segments[2]
    return None

def _id_field(resource):
    return ID_FIELDS.get(resource, "recordId")

def _check_route(domain, path, method):
    """Greedy API Gateway routes must not turn unknown URLs into arbitrary CRUD."""
    if domain == "finance" and "/payments/subcontractor/" in path:
        return bool(PAYMENT_WORKSPACE.fullmatch(path)) and method in {"GET", "POST", "PATCH"}
    if domain == 'governance' and re.match(r'/projects/[^/]+/payroll(?:/|$)', path):
        match = re.fullmatch(r'/projects/[^/]+/payroll(?:/(me|staff|disburse|\d{4}-(?:0[1-9]|1[0-2])))?', path)
        if not match:
            return False
        operation = match.group(1)
        methods = {None: {'GET', 'POST'}, 'me': {'GET'}, 'staff': {'GET', 'POST'}, 'disburse': {'POST'}}
        return method in methods.get(operation, {'DELETE'})
    if domain == "projects" and method == "GET" and re.fullmatch(r"/projects/[^/]+/spending", path):
        return True
    roots = {
        "platform-admin": r"/(?:super-admin/(?:organizations|employees)|employees)",
        "projects": r"/projects",
        "project-commercial": r"/(?:subcontractors|projects/[^/]+/(?:boq|milestones|subcontractors))",
        "workforce": r"/supervisor/(?:attendance/(?:check-in|check-out|history)|labour/attendance)",
        "field-operations": r"/supervisor/(?:dpr|materials/(?:grn|indents|stock)|logistics/trips)",
        "site-control": r"/projects/[^/]+/(?:issues|inspections|equipment)",
        "document-control": r"/projects/[^/]+/(?:drawings|documents)",
        "supply-chain": r"/(?:vendors|inventory|warehouse/(?:grn|issue-vouchers|adjustments))",
        "finance": r"/(?:payments|expenses|projects/[^/]+/(?:payments|bills|expenses))",
        "governance": r"/(?:settings|projects/[^/]+/payroll)",
    }
    if (domain, path, method) in {
        ("governance", "/dashboard/analytics", "GET"),
        ("governance", "/reports/executive", "GET"),
        ("platform-admin", "/super-admin/metrics", "GET"),
    }:
        return True
    suffix = r"(?:/[^/]+(?:/(?:status|invitation|download|extract|reverse))?)?"
    return bool(re.fullmatch(roots[domain] + suffix, path)) and method in {"GET", "POST", "PUT", "PATCH", "DELETE"}
