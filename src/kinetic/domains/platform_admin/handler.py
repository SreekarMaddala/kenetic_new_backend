"""Lambda entry point for platform admin."""
from kinetic.application import handle
from kinetic.shared.http import boundary
from kinetic.domains.platform_admin import service


@boundary
def handler(event, context):
    return handle('platform-admin', event, context, service)
