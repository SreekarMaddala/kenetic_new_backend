"""Lambda entry point for governance."""
from kinetic.application import handle
from kinetic.shared.http import boundary
from kinetic.domains.governance import service


@boundary
def handler(event, context):
    return handle('governance', event, context, service)
