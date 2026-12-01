"""Platform metrics and organization/account endpoints."""

import logging
from kinetic.shared.auth import OPERATIONS_ADMIN
from kinetic.shared.database import get_table
from kinetic.shared.http import _response, _error
from kinetic.shared.serialization import _clean

from kinetic.records.collections import _directory_rows
from kinetic.domains.platform_admin.accounts import create_account, resend_invitation, update_account
def before_collection(r):
    method = r.method
    path = r.path
    if method == "GET" and path == "/super-admin/metrics":
        organizations = (_directory_rows(get_table('ORGANIZATIONS_TABLE'), 'organization'))
        users = (_directory_rows(get_table('USERS_TABLE'), 'user'))
        return _response(200, {"success": True, "data": {"totalOrganizations": len(organizations), "activeOrganizations": sum(o.get("status") == "Active" for o in organizations), "totalEmployees": len(users), "activeEmployees": sum(u.get("status") == "Active" for u in users)}})
    return None


def after_create(r, item):
    identity = r.identity
    data = r.data
    resource = r.resource
    org_id = item["orgId"]
    if resource == "organization" and data.get("adminEmail"):
        admin_email = str(data["adminEmail"]).strip().lower()
        admin_name = str(data.get("adminName") or f"{item['name']} Admin").strip()
        try:
            admin_user = create_account(identity, {
                "name": admin_name,
                "email": admin_email,
                "role": OPERATIONS_ADMIN,
                "orgId": org_id,
            })
            resend_invitation(identity, admin_user)
        except Exception as exc:
            logging.exception("Failed to create admin user for organization %s: %s", org_id, exc)
            item["provisioningWarning"] = "Organization saved, but administrator setup failed. Create or resend the administrator invitation from Employees."


def prepare_update(r, existing):
    identity = r.identity
    data = r.data
    resource = r.resource
    if resource == "organization" and "status" in data:
        if existing["orgId"] == identity.organization_id or data["status"] not in {"Active", "Suspended", "Archived"}:
            raise ValueError("Cannot suspend your own organization; use Active, Suspended or Archived")


def execute(r):
    identity = r.identity
    method = r.method
    path = r.path
    data = r.data
    resource = r.resource
    table = r.table
    pk = r.pk
    record_id = r.record_id
    if method == "POST":
        if resource == "user":
            if record_id:
                item = table.get_item(Key={"PK": pk, "SK": f"USER#{record_id}"}, ConsistentRead=True).get("Item")
                if not item:
                    return _error(404, "NOT_FOUND", "Account not found")
                if not path.endswith("/invitation"):
                    return _error(405, "METHOD_NOT_ALLOWED", "Unsupported account operation")
                item = resend_invitation(identity, item)
            else:
                item = create_account(identity, data)
            return _response(201, {"success": True, "data": _clean(item)})
    return None


def update_record(r, existing):
    identity = r.identity
    data = r.data
    resource = r.resource
    if resource == "user":
        return _response(200, {"success": True, "data": _clean(update_account(identity, existing, data))})
    return None
