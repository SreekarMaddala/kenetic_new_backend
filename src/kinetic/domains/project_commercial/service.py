"""Subcontractor assignments, procurement and analytics endpoints."""

import re
from kinetic.shared.auth import AuthorizationError, SUPER_ADMIN, OPERATIONS_ADMIN, SUPERVISOR, require_role
from kinetic.shared.http import _response, _error
from kinetic.shared.serialization import _clean
from kinetic.records import validation as workflow_validation

def authorize(identity, method, path, data):
    if SUPERVISOR in identity.roles:
        from kinetic.shared.routing import _item_id
        if not re.fullmatch(r'/projects/[^/]+/subcontractors(?:/[^/]+)?', path) or method not in {'GET', 'POST'}:
            raise AuthorizationError('Supervisors can only view project subcontractors and submit procurement requests')
        if method == 'POST' and (data.get('type') != 'Procurement' or _item_id(path, 'subcontractor')):
            raise AuthorizationError('Supervisors can only submit procurement requests')
def before_collection(r):
    identity = r.identity
    method = r.method
    path = r.path
    data = r.data
    resource = r.resource
    table = r.table
    pk = r.pk
    project_id = r.project_id
    org_id = r.org_id
    record_id = r.record_id
    if path == '/subcontractors/analytics' and method == 'GET':
        require_role(identity, OPERATIONS_ADMIN, SUPER_ADMIN)
        if project_id:
            raise ValueError('Open subcontractor analytics outside a project')
        from kinetic.domains.project_commercial.analytics import report
        directory = r.query.get('view') == 'payment-directory'
        return _response(200, {'success': True, 'data': report(
            org_id, payment_directory=directory, project_id=r.query.get('project') if directory else None)})
    if resource == 'subcontractor' and path.endswith('/reverse') and project_id:
        if method != 'POST':
            return _error(405, 'METHOD_NOT_ALLOWED', 'Use POST to reverse a procurement request')
        from kinetic.domains.project_commercial.procurement import reverse_request
        return _response(200, {'success': True, 'data': _clean(reverse_request(table, identity, pk, org_id, record_id, data))})
    return None

def execute(r):
    identity = r.identity
    method = r.method
    path = r.path
    data = r.data
    resource = r.resource
    pk = r.pk
    project_id = r.project_id
    org_id = r.org_id
    if resource != 'subcontractor':
        return None
    if not path.startswith('/projects/') and project_id:
        raise ValueError('Use the project subcontractors route for assignments')
    if method == 'DELETE':
        raise ValueError('Deactivate subcontractors to preserve project history')
    if method == 'POST':
        if data.get('type') == 'Procurement':
            require_role(identity, OPERATIONS_ADMIN, SUPERVISOR)
            data.setdefault('status', 'Pending')
        workflow_validation.validate_subcontractor(data, org_id, pk, project_id)

    return None


def prepare_update(r, existing):
    data = r.data
    resource = r.resource
    pk = r.pk
    project_id = r.project_id
    org_id = r.org_id
    if resource == "subcontractor":
        workflow_validation.validate_subcontractor(data, org_id, pk, project_id, existing)
