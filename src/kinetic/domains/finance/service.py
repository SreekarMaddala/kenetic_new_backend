"""Payment and expense scope resolution and endpoint workflows."""

from kinetic.shared.auth import require_organization
from kinetic.shared.database import get_table
from kinetic.shared.http import _response, _error
from kinetic.shared.serialization import _clean
from kinetic.shared import model

from kinetic.domains.finance import payments as finance
from kinetic.shared.routing import _item_id, _project_id

def resolve_scope(identity, method, path, data, query, resource):
    """Resolve organization-level record URLs directly, without invoking HTTP again."""
    if resource not in {'payment', 'expense'} or _project_id(path) or data.get('projectId') or query.get('projectId'):
        return query
    rid = _item_id(path, resource)
    if not rid:
        return query
    org = query.get('orgId') or data.get('orgId') or identity.organization_id
    require_organization(identity, org)
    model.validate_id(resource, rid)
    table = get_table('FINANCE_TABLE')
    locator = table.get_item(Key={'PK': f'ORG#{org}', 'SK': f'LOOKUP#{resource}#{rid}'}, ConsistentRead=True).get('Item')
    record = table.get_item(Key={'PK': locator['recordPK'], 'SK': locator['recordSK']}, ConsistentRead=True).get('Item') if locator else None
    if not record or record.get('orgId') != org or record.get('entityType') != resource:
        raise ValueError('Payment not found')
    return dict(query, projectId=record['projectId']) if record.get('projectId') else query
def before_collection(r):
    if r.resource == "subcontractor-payment-workspace":
        from kinetic.domains.finance.subcontractor_payments import dispatch
        return dispatch(r)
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
    if path.endswith('/reverse') and resource in {'expense', 'payment'} and project_id:
        if method != 'POST':
            return _error(405, 'METHOD_NOT_ALLOWED', 'Use POST to reverse an approved transaction')
        existing = table.get_item(Key={'PK': pk, 'SK': f'{resource.upper()}#{record_id}'}, ConsistentRead=True).get('Item')
        if not existing or existing.get('orgId') != org_id:
            return _error(404, 'NOT_FOUND', 'Transaction not found')
        if existing.get('workspaceRecordId'):
            raise ValueError('Reverse this transaction from its subcontractor payment workspace')
        return _response(200, {'success': True, 'data': _clean(finance.reverse_financial(table, identity, resource, existing, data))})
    return None

def execute(r):
    method = r.method
    path = r.path
    data = r.data
    resource = r.resource
    pk = r.pk
    org_id = r.org_id
    if resource == 'bill' and method == 'POST' and 'items' in data:
        from kinetic.domains.finance.vendor_bills import prepare
        prepare(data, org_id, pk)
    if resource == 'expense' and method in {'POST', 'PUT', 'PATCH'} and data.get('paidById'):
        payer = get_table('USERS_TABLE').get_item(Key={'PK': f'ORG#{org_id}', 'SK': 'USER#' + data['paidById']}, ConsistentRead=True).get('Item')
        if not payer or payer.get('orgId') != org_id or payer.get('status') != 'Active':
            raise ValueError('Select an active payment maker from this organization')
        data['submittedBy'] = payer.get('name') or payer.get('email') or data['paidById']
    if resource == 'payment' and method == 'POST' and not path.endswith('/reverse'):
        finance.payment_material(data, org_id, pk)

    return None


def prepare_update(r, existing):
    data = r.data
    resource = r.resource
    pk = r.pk
    org_id = r.org_id
    if resource == "payment":
        if existing.get("workspaceRecordId"):
            raise ValueError("Manage this transaction from its subcontractor payment workspace")
        if "status" in data:
            if set(data) != {"status"}:
                raise ValueError("Review a payment separately from changes to its details")
            data["status"] = str(data["status"]).title()
        elif data:
            merged = {**existing, **data}
            finance.payment_material(merged, org_id, pk)
            data.update({k: merged[k] for k in ("vendorName", "material", "materialUnit", "contractorName") if k in merged})


def before_update(r, existing):
    if r.resource == 'bill' and ('items' in r.data or existing.get('items') and set(r.data) - {'status'}):
        raise ValueError('Itemized invoices cannot be edited after submission; reject and record a corrected invoice')


def commit_update(r, existing):
    identity = r.identity
    data = r.data
    resource = r.resource
    table = r.table
    if resource == "payment" and existing.get("billId") and data.get("status") == "Approved" and existing.get("status") != "Approved":
        updated = finance.approve_linked_payment(table, existing, data, identity)
        return _response(200, {"success": True, "data": _clean(updated)})
