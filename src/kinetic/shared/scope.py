"""Resolve and authorize the tenant/project partition before domain access."""
from kinetic.shared.auth import AuthorizationError, SUPERVISOR, require_organization
from kinetic.shared.database import get_table
from kinetic.shared import model
from kinetic.shared.routing import DOMAIN_CONFIG, _project_id, _item_id
def _table_for(domain, resource):
    if resource in {'attendance', 'labour-attendance'}:
        return get_table('WORKFORCE_TABLE')
    if resource == 'payroll':
        return get_table('PAYROLL_TABLE')
    if resource == 'logistics-trip':
        return get_table('TRANSPORT_TABLE')
    if resource == 'material':
        return get_table('MATERIALS_TABLE')
    if resource == "user":
        return get_table("USERS_TABLE")
    if domain == "project-commercial" and resource == "subcontractor":
        return get_table("PARTIES_TABLE")
    if domain == "supply-chain" and resource == "vendor":
        return get_table("PARTIES_TABLE")
    return get_table(DOMAIN_CONFIG[domain][0])

def _pk(identity, path, resource, data, query=None):
    query = query or {}
    org_id = query.get("orgId") or data.get("orgId") or identity.organization_id
    require_organization(identity, org_id)
    model.validate_id('organization', org_id)
    project_id = _project_id(path) or data.get("projectId")
    project_id = project_id or query.get("projectId")
    if (project_id):
        model.validate_id('project', project_id)
    if resource == "project":
        return f"ORG#{org_id}", project_id
    if project_id:
        project = get_table("PROJECTS_TABLE").get_item(
            Key={"PK": f"ORG#{org_id}", "SK": f"PROJECT#{project_id}"}, ConsistentRead=True,
        ).get("Item")
        if not project or project.get("orgId") != org_id:
            raise AuthorizationError("Project is not accessible")
        if SUPERVISOR in identity.roles and identity.user_id not in project.get("supervisorIds", []):
            raise AuthorizationError("You are not assigned to this project")
        return f"ORG#{org_id}#PROJECT#{project_id}", project_id
    if resource == "organization":
        org_id = _item_id(path, resource) or data.get("orgId") or identity.organization_id
        return f"ORG#{org_id}", org_id
    if SUPERVISOR in identity.roles:
        raise ValueError("A projectId is required")
    return f"ORG#{org_id}", None
