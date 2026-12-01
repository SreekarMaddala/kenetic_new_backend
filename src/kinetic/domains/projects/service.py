"""Project endpoint workflows."""

from kinetic.shared.auth import AuthorizationError, SUPER_ADMIN, OPERATIONS_ADMIN, SUPERVISOR, require_role
from kinetic.shared.http import _response
from kinetic.shared import values as workflow_helpers

from kinetic.domains.governance import reporting
from kinetic.domains.projects.assignments import _validate_assignments

def authorize(identity, method, path, data):
    if method != 'GET':
        require_role(identity, OPERATIONS_ADMIN, SUPER_ADMIN)
def before_collection(r):
    identity = r.identity
    domain = r.domain
    path = r.path
    project_id = r.project_id
    org_id = r.org_id
    if domain == "projects" and path.endswith("/spending"):
        return _response(200, {"success": True, "data": reporting.spending_ledger(identity, org_id, project_id)})
    return None


def before_create(r):
    data = r.data
    resource = r.resource
    org_id = r.org_id
    if resource == "project":
        _validate_assignments(data, org_id)
        if "supervisorIds" in data:
            data["supervisor"] = workflow_helpers.assignment_names(data["supervisorIds"], org_id)


def initialize_item(r, item):
    resource = r.resource
    if resource == "project":
        item.setdefault("supervisorIds", [])
        item.setdefault("spent", 0)
        item['openingSpent'] = item['spent']


def check_record(r, existing):
    identity = r.identity
    resource = r.resource
    if SUPERVISOR in identity.roles and resource == "project" and identity.user_id not in existing.get("supervisorIds", []):
        raise AuthorizationError("You are not assigned to this project")


def read_record(r, existing):
    resource = r.resource
    org_id = r.org_id
    if resource == "project":
        existing = reporting.project_totals([existing], org_id)[0]
    return existing


def before_update(r, existing):
    data = r.data
    resource = r.resource
    if (resource == 'project' and 'spent' in data):
        raise ValueError('Spending is derived from posted transactions; record an expense or payment')


def prepare_update(r, existing):
    data = r.data
    resource = r.resource
    org_id = r.org_id
    if resource == "project":
        _validate_assignments(data, org_id)
        if "supervisorIds" in data:
            data["supervisor"] = workflow_helpers.assignment_names(data["supervisorIds"], org_id)
