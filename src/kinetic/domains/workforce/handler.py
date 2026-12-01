"""Lambda entry point for workforce."""
from kinetic.application import handle
from kinetic.shared.http import boundary
from kinetic.domains.workforce import service


@boundary
def handler(event, context):
    return handle('workforce', event, context, service)
