"""Lambda entry point for projects."""
from kinetic.application import handle
from kinetic.shared.http import boundary
from kinetic.domains.projects import service


@boundary
def handler(event, context):
    return handle('projects', event, context, service)
