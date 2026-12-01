"""Protected record fields and common numeric validation."""
from decimal import Decimal
from kinetic.shared.routing import _id_field
def _validate_data(resource, data, updating=False):
    immutable = {"PK", "SK", "OrgPK", "OrgSK", "DirectoryPK", "DirectorySK", "ApprovalPK", "ApprovalSK", "cognitoSub", "entityType", "createdAt", "updatedAt", "createdBy", "cognitoUsername", "version", "recordKind", "approvedBy", "approvedAt", "paidAmount"}
    if updating:
        immutable |= {"orgId", "projectId", _id_field(resource), "storageKey"}
    if set(data) & immutable:
        raise ValueError("Request contains protected fields")
    if not updating and resource in {"organization", "project", "vendor", "inventory-item"}:
        if not isinstance(data.get("name"), str) or not data["name"].strip():
            raise ValueError("Name is required")
    for field in {"budget", "amount", "grossAmount", "netPayable", "spent"} & data.keys():
        value = data[field]
        if isinstance(value, bool) or not isinstance(value, (int, Decimal)) or not Decimal(value).is_finite() or value < 0:
            raise ValueError(f"{field} must be a non-negative number")
    if "supervisorIds" in data:
        ids = data["supervisorIds"]
        if resource != "project" or not isinstance(ids, list) or any(not isinstance(i, str) for i in ids) or len(ids) > 100:
            raise ValueError("supervisorIds must be a list of at most 100 account IDs")
