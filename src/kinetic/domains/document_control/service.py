"""Private document and drawing endpoint workflows."""

from kinetic.shared.http import _response

from kinetic.domains.document_control.files import files
def execute(r):
    identity = r.identity
    method = r.method
    path = r.path
    data = r.data
    resource = r.resource
    pk = r.pk
    project_id = r.project_id
    org_id = r.org_id
    record_id = r.record_id
    result = files(identity, method, path, data, pk, org_id, project_id, resource, record_id)
    if result is not None:
        return _response(200, {'success': True, 'data': result})

    return None
