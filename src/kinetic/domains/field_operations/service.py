"""Field reports, material requests and logistics endpoint workflows."""

from kinetic.shared.auth import AuthorizationError, SUPER_ADMIN, OPERATIONS_ADMIN, require_role
from kinetic.shared.http import _response, _error
from kinetic.shared import values as workflow_helpers

from kinetic.domains.supply_chain.inventory import stock, catalog_material

def before_collection(r):
    if r.resource == 'material' and r.path == '/supervisor/materials/stock' and r.method == 'GET' and r.query.get('view') == 'flow':
        from kinetic.domains.supply_chain.project_materials import summary
        return _response(200, {'success': True, 'data': summary(r.org_id, r.project_id)})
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
    if resource == 'material' and data.get('materialOperation') and path == '/supervisor/materials/grn':
        if not project_id:
            raise ValueError('Choose the project before recording material movements')
        from kinetic.domains.supply_chain.project_materials import move
        return _response(200, {'success': True, 'data': move(identity, data, org_id, project_id)})
    if resource == 'logistics-trip' and method == 'POST' and data.get('tripType') != 'vehicle_registration' and not project_id:
        raise ValueError('Record mileage, fuel, and transport entries inside a project')
    if resource == 'material' and '/indents' in path and method == 'POST' and data.get('catalogItemId'):
        item = catalog_material(org_id, data['catalogItemId'])
        if item.get('status') == 'Inactive' or data.get('materialName') != item['name'] or data.get('unit') != item['unit'] or data.get('category') != item.get('category', 'General'):
            raise ValueError('Select an active catalog material from its category')
    if resource == 'material' and ('/stock' in path or '/grn' in path):
        return _response(200, {'success': True, 'data': stock(identity, method, path, data, pk, org_id, project_id)})

    return None


def check_record(r, existing):
    identity = r.identity
    method = r.method
    resource = r.resource
    if resource == "logistics-trip":
        if not workflow_helpers.logistics_visible(identity, existing):
            raise AuthorizationError("Supervisors can only access logistics for the current month")
        if existing.get("tripType") == "vehicle_registration" and method != "GET":
            require_role(identity, OPERATIONS_ADMIN, SUPER_ADMIN)
    return _check_material(r, existing)


def _check_material(r, existing):
    if r.resource == 'material' and workflow_helpers.material_kind(existing) != r.path.split('/')[3]:
        return _error(404, 'NOT_FOUND', 'Record not found in this collection')
    return None


def before_create(r):
    if r.resource == 'material':
        r.data['recordKind'] = r.path.split('/')[3]
        r.data.setdefault('status', 'pending')
