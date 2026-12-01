"""Lambda entry point for project commercial."""
from kinetic.application import handle
from kinetic.shared.http import boundary
from kinetic.domains.project_commercial import service


@boundary
def handler(event, context):
    return handle('project-commercial', event, context, service)
