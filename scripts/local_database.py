"""DynamoDB definitions for the in-memory API and workflow tests."""
from kinetic.shared.resource_names import table_names

INDEXES = {"OrgIndex": "Org", "ApprovalIndex": "Approval", "DirectoryIndex": "Directory"}


def key_schema(prefix):
    return [{"AttributeName": prefix + suffix, "KeyType": kind}
            for suffix, kind in (("PK", "HASH"), ("SK", "RANGE"))]


def table_definitions():
    for variable, name in table_names().items():
        yield ({
            "TableName": name,
            "KeySchema": key_schema(""),
            "AttributeDefinitions": [
                {"AttributeName": key["AttributeName"], "AttributeType": "S"}
                for prefix in ("", *INDEXES.values()) for key in key_schema(prefix)
            ],
            "GlobalSecondaryIndexes": [
                {"IndexName": index, "KeySchema": key_schema(prefix), "Projection": {"ProjectionType": "ALL"}}
                for index, prefix in INDEXES.items()
            ],
            "BillingMode": "PAY_PER_REQUEST",
        }, variable)
