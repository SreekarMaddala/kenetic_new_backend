"""Lambda entry point for field operations."""
from kinetic.application import handle
from kinetic.shared.http import boundary
from kinetic.domains.field_operations import service


@boundary
def handler(event, context):
    return handle('field-operations', event, context, service)
