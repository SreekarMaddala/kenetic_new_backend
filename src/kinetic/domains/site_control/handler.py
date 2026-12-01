"""Lambda entry point for site control."""
from kinetic.application import handle
from kinetic.shared.http import boundary
from kinetic.domains.site_control import service


@boundary
def handler(event, context):
    return handle('site-control', event, context, service)
