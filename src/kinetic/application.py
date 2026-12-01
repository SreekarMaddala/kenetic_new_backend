"""HTTP application pipeline. Domain services supply explicit workflow hooks."""
from dataclasses import dataclass
import re
from kinetic.shared.auth import Identity, active_identity, AuthorizationError, SUPERVISOR, SUPER_ADMIN, require_role
from kinetic.shared.http import _event_parts, _error
from kinetic.shared.routing import DOMAIN_CONFIG, _check_route, _resource, _item_id
from kinetic.shared.scope import _table_for, _pk
from kinetic import contracts
from kinetic.records import collections, validation, service as records


@dataclass
class Request:
    identity: Identity
    domain: str
    method: str
    path: str
    data: dict
    query: dict
    resource: str
    table: object
    pk: str
    project_id: str | None
    org_id: str
    record_id: str | None
    request_data: dict

COLLECTIONS = frozenset({'organization', 'user', 'project', 'boq', 'milestone', 'subcontractor',
                       'dpr', 'material', 'logistics-trip', 'issue', 'inspection', 'equipment',
                       'document', 'drawing', 'vendor', 'inventory-item', 'warehouse-event',
                       'bill', 'expense', 'payment'})


def handle(domain, event, context, service):
    identity = active_identity(event)
    method, path, data = _event_parts(event)
    personal_salary = domain == 'governance' and method == 'GET' and re.fullmatch(r'/projects/[^/]+/payroll/me', path)
    if not personal_salary:
        require_role(identity, *DOMAIN_CONFIG[domain][1])
    if not _check_route(domain, path, method):
        return _error(404, 'NOT_FOUND', 'Unknown operation')
    if path.startswith('/super-admin/'):
        require_role(identity, SUPER_ADMIN)
    if SUPERVISOR in identity.roles and method == 'DELETE':
        raise AuthorizationError('Supervisors cannot delete records')
    authorize = getattr(service, 'authorize', None)
    if authorize:
        authorize(identity, method, path, data)
    resource = _resource(path)
    if resource == 'organization':
        require_role(identity, SUPER_ADMIN)
    table = _table_for(domain, resource)
    query = event.get('queryStringParameters') or {}
    contracts.validate(resource, path, method, data)
    request_data = dict(data)
    resolve_scope = getattr(service, 'resolve_scope', None)
    if resolve_scope:
        query = resolve_scope(identity, method, path, data, query, resource)
    pk, project_id = _pk(identity, path, resource, data, query)
    org_id = query.get('orgId') or data.get('orgId') or identity.organization_id
    record_id = _item_id(path, resource)
    request = Request(identity, domain, method, path, data, query, resource, table,
                      pk, project_id, org_id, record_id, request_data)
    before_collection = getattr(service, 'before_collection', None)
    if before_collection:
        response = before_collection(request)
        if response is not None:
            return response
    if method == 'GET' and not record_id and resource in COLLECTIONS:
        return collections._collection_page(identity, table, resource, path, query, pk, org_id)
    execute = getattr(service, 'execute', None)
    if execute:
        response = execute(request)
        if response is not None:
            return response
    validation.validate(identity, resource, method, path, data)
    return records.execute(request, service)
