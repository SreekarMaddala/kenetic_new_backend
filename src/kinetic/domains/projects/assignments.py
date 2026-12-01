"""Project supervisor assignment validation."""
from kinetic.shared.database import get_table
from kinetic.shared.auth import SUPERVISOR
from kinetic.shared import values as workflow_helpers
def _validate_assignments(data, org_id):
    users_table = get_table("USERS_TABLE")
    ids = [user_id for user_id in data.get("supervisorIds", []) if user_id]
    lookup = workflow_helpers._batch_get(users_table, [{"PK": f"ORG#{org_id}", "SK": f"USER#{user_id}"} for user_id in ids])
    for user_id in ids:
        key = (f"ORG#{org_id}", f"USER#{user_id}")
        profile = lookup.get(key)


        if not profile:
            raise ValueError("Assignments must reference active supervisors in this organization")

        if str(profile.get("orgId", "")).lower() != str(org_id).lower():
            raise ValueError("Assignments must reference active supervisors in this organization")
        if str(profile.get("role", "")).lower() != SUPERVISOR:
            raise ValueError("Assignments must reference active supervisors in this organization")
        if str(profile.get("status", "")).lower() != "active":
            raise ValueError("Assignments must reference active supervisors in this organization")
