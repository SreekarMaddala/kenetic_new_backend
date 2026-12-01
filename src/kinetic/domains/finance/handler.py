"""Lambda entry point for finance."""
from kinetic.application import handle
from kinetic.shared.http import boundary
from kinetic.domains.finance import service


@boundary
def handler(event, context):
    return handle('finance', event, context, service)
