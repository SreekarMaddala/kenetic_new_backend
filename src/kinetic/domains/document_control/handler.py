"""Lambda entry point for document control."""
from kinetic.application import handle
from kinetic.shared.http import boundary
from kinetic.domains.document_control import service


@boundary
def handler(event, context):
    return handle('document-control', event, context, service)
