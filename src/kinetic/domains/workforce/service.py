"""Workforce endpoint orchestration."""

from kinetic.shared.auth import SUPER_ADMIN, OPERATIONS_ADMIN, SUPERVISOR, require_role
from kinetic.shared.http import _response
from kinetic.shared.serialization import _clean
from kinetic.shared import values as workflow_helpers
from kinetic.shared import pagination
from kinetic.records import validation as workflow_validation

from kinetic.domains.workforce import workers as workforce
from kinetic.shared.validation import _validate_data
from kinetic.domains.workforce.attendance import _attendance
def before_collection(r):
    identity = r.identity
    method = r.method
    path = r.path
    query = r.query
    resource = r.resource
    table = r.table
    pk = r.pk
    project_id = r.project_id
    org_id = r.org_id
    record_id = r.record_id
    if (method == 'GET' and resource == 'labour-attendance'):
        from kinetic.domains.workforce import views as worker_views
        if query.get('workerAdvances') == 'true':
            from kinetic.domains.workforce.personal_advances import details
            return _response(200, {'success': True, 'data': details(identity, org_id, query.get('workerId'))})
        if query.get('gangAdvances') == 'true':
            from kinetic.domains.workforce.gang_advances import details
            return _response(200, {'success': True, 'data': details(identity, org_id, query.get('gangId'))})
        if query.get('gangRoster') == 'true':
            raise ValueError('Headcount attendance has been removed. Use named labour gang attendance.')
        if query.get('gangs') == 'true':
            require_role(identity, OPERATIONS_ADMIN, SUPER_ADMIN)
            if project_id or record_id:
                raise ValueError('Manage gangs from the organization Workers page')
            items, meta = pagination.page(table, query, [identity.user_id, org_id, path, 'gangs'], pk='ORG#' + org_id, prefix='GANG#')
            return _response(200, {'success': True, 'data': [_clean(item) for item in items if item.get('attendanceMode') != 'headcount'], 'pagination': meta})
        if record_id:
            return _response(200, {'success': True, 'data': worker_views.profile(identity, table, org_id, project_id, record_id, query)})
        day = str(query.get('date') or workflow_helpers.now()[:10])
        items, meta = pagination.page(table, query, [identity.user_id, org_id, path, project_id, day, query.get('roster')], pk='ORG#' + org_id, prefix='WORKER#')
        if project_id:
            roster = query.get('roster') == 'true'
            if roster:
                require_role(identity, OPERATIONS_ADMIN, SUPER_ADMIN)
            items = workforce.labour_list(table, pk, day, roster, selected_workers=items)
            if SUPERVISOR in identity.roles:
                items = [worker for worker in items if worker['allocatedProjectId'] == project_id]
        else:
            require_role(identity, OPERATIONS_ADMIN, SUPER_ADMIN)
        if project_id and query.get('photos') == 'true':
            from kinetic.domains.workforce.identity import photo_url
            items = [{**item, 'photoUrl': photo_url(org_id, item)} for item in items]
        return _response(200, {'success': True, 'data': [_clean(worker_views.attendance_safe(item)) for item in items], 'pagination': meta})
    return None

def execute(r):
    identity = r.identity
    method = r.method
    path = r.path
    data = r.data
    query = r.query
    resource = r.resource
    table = r.table
    pk = r.pk
    project_id = r.project_id
    org_id = r.org_id

    if resource == 'labour-attendance':
        return _response(200, {'success': True, 'data': workforce.labour(identity, method, data, query, pk, org_id, project_id)})
    if resource == 'attendance':
        workflow_validation.validate(identity, resource, method, path, data)
        _validate_data(resource, data)
        return _attendance(identity, table, pk, project_id, org_id, path, method, data)

    return None
