"""Versioned record CRUD used after domain-specific workflows."""

from datetime import datetime, timezone
from decimal import Decimal
from kinetic.shared.auth import AuthorizationError, SUPERVISOR, require_organization
from kinetic.shared.http import _response, _error
from kinetic.shared.serialization import _clean
from kinetic.shared import values as workflow_helpers
from kinetic.shared import model
from kinetic.accounting import audit
from kinetic import contracts
from kinetic.records import validation as workflow_validation

from kinetic.shared.routing import _id_field
from kinetic.shared.validation import _validate_data
def _hook(service, name, *args):
    callback = getattr(service, name, None)
    return callback(*args) if callback else None


def execute(r, service):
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
    request_data = r.request_data
    if resource == "setting":
        record_id = "global"
    if method == "POST":
        if record_id:
            return _error(405, "METHOD_NOT_ALLOWED", "Create records using the collection URL")
        _validate_data(resource, data)
        workflow_validation.validate_record(resource, data)
        if resource in {"bill", "expense", "payment", "dpr"}:
            data.setdefault("status", "Pending")
        _hook(service, 'before_create', r)
        id_field = _id_field(resource)
        if data.get('requestId') and not workflow_helpers.re_id(str(data['requestId'])):
            raise ValueError('Invalid requestId')
        supplied_id = data.get(id_field)
        record_id = model.validate_id(resource, supplied_id) if supplied_id else model.new_id(resource, data.get('requestId'))
        if resource == 'organization':
            org_id = record_id
            pk = f'ORG#{org_id}'
        now = datetime.now(timezone.utc).isoformat()
        item = {**data, 'PK': pk, 'SK': f'{resource.upper()}#{record_id}', 'entityType': resource,
                'orgId': org_id, 'createdAt': now, 'updatedAt': now, 'createdBy': identity.user_id, 'version': 1}
        if resource not in {'project', 'organization'} and project_id:
            item['projectId'] = project_id
        if SUPERVISOR in identity.roles:
            item['supervisorId'] = identity.user_id
        item.setdefault(id_field, record_id)
        if resource in {'organization', 'project'}:
            item.setdefault('status', 'Active')
        _hook(service, 'initialize_item', r, item)
        if data.get('requestId'):
            digest_data = request_data
            if resource == 'inventory-item':
                digest_data = dict(request_data, name=data['name'].casefold(), unit=data['unit'].casefold())
            item['requestDigest'] = contracts.fingerprint(digest_data)
            prior = table.get_item(Key={'PK': pk, 'SK': item['SK']}, ConsistentRead=True).get('Item')
            if prior:
                mismatched = prior['requestDigest'] != item['requestDigest'] if prior.get('requestDigest') else any(prior.get(k) != v for k, v in data.items() if k != 'status')
                if mismatched:
                    raise ValueError('Request ID already used for different data')
                return _response(200, {'success': True, 'data': _clean(prior)})
        audit.put(table, identity, item, ConditionExpression='attribute_not_exists(PK) AND attribute_not_exists(SK)')
        _hook(service, 'after_create', r, item)
        return _response(201, {'success': True, 'data': _clean(item)})
    if not record_id:
        return _error(400, 'MISSING_ID', 'A record identifier is required')
    key = {'PK': pk, 'SK': f'{resource.upper()}#{record_id}'}
    existing = table.get_item(Key=key, ConsistentRead=True).get('Item')
    if not existing and resource == 'setting' and method in {'GET', 'PUT'}:
        existing = {**key, 'orgId': org_id, 'entityType': 'setting', 'settingKey': 'global'}
    if not existing:
        return _error(404, 'NOT_FOUND', 'Record not found')
    require_organization(identity, existing.get('orgId', ''))
    if existing.get('orgId') != org_id and resource != 'organization':
        raise AuthorizationError('Record is not in the selected organization')
    response = _hook(service, 'check_record', r, existing)
    if response is not None:
        return response
    if method == 'GET':
        transformed = _hook(service, 'read_record', r, existing)
        return _response(200, {'success': True, 'data': _clean(existing if transformed is None else transformed)})
    if method == "DELETE":
        return _error(405, 'METHOD_NOT_ALLOWED', 'Archive or deactivate records to preserve references and history')
    if method in {"PUT", "PATCH"}:
        expected_version = data.pop("expectedVersion", None)
        if expected_version is not None and (isinstance(expected_version, bool) or not isinstance(expected_version, (int, Decimal)) or expected_version != existing.get("version", 0)):
            return _error(409, "CONFLICT", "The record changed. Refresh before saving your changes.")
        if SUPERVISOR in identity.roles and resource in {"dpr", "labour-attendance"} and existing.get("createdBy") != identity.user_id:
            raise AuthorizationError("You can only edit your own submissions")
        response = _hook(service, "update_record", r, existing)
        if response is not None:
            return response
        _validate_data(resource, data, updating=True)
        _hook(service, "before_update", r, existing)
        contracts.validate(resource, path, method, request_data, existing)
        workflow_validation.validate_record(resource, data, existing)
        _hook(service, "prepare_update", r, existing)
        workflow_validation.validate_transition(identity, resource, existing, data)
        response = _hook(service, "commit_update", r, existing)
        if response is not None:
            return response
        previous_version = existing.get("version")
        before = dict(existing)
        existing.update(data)
        existing["updatedAt"] = datetime.now(timezone.utc).isoformat()
        existing["version"] = (previous_version or 0) + 1
        condition = "attribute_not_exists(#v)" if previous_version is None else "#v = :version"
        options = {"ConditionExpression": condition, "ExpressionAttributeNames": {"#v": "version"}}
        if previous_version is not None:
            options["ExpressionAttributeValues"] = {":version": previous_version}
        audit.put(table, identity, existing, before=before, **options)
        return _response(200, {"success": True, "data": _clean(existing)})
    return _error(405, "METHOD_NOT_ALLOWED", "Unsupported request method")
