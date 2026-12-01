"""Public record serialization."""
def _clean(item):
    return {key: value for key, value in item.items() if key not in {"PK", "SK", "OrgPK", "OrgSK", "DirectoryPK", "DirectorySK", "ApprovalPK", "ApprovalSK", "entityType", "cognitoUsername", "cognitoSub", "aadhaarNumber"}}
