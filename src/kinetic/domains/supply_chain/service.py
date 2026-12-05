"""Catalog and warehouse endpoint workflows."""

from kinetic.shared.http import _response

from kinetic.domains.supply_chain.inventory import catalog, stock
from kinetic.domains.supply_chain import inventory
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
    record_id = r.record_id
    if resource in {'inventory-item', 'vendor'}:
        result = catalog(identity, resource, method, data, query, pk, org_id, project_id, record_id)
        if result is not None:
            return _response(200, {'success': True, 'data': result})
    if resource == 'warehouse-event':
        if data.get('materialOperation') and path == '/warehouse/issue-vouchers':
            from kinetic.domains.supply_chain.project_materials import move
            return _response(200, {'success': True, 'data': move(identity, data, org_id, project_id)})
        return _response(200, {'success': True, 'data': stock(identity, method, path, data, pk, org_id, project_id)})

    return None


def prepare_update(r, existing):
    data = r.data
    resource = r.resource
    if resource == "inventory-item" and inventory.catalog_identity({**existing, **data}) != inventory.catalog_identity(existing):
        raise ValueError("Material name and unit identify a catalog entry; add a new material instead")
