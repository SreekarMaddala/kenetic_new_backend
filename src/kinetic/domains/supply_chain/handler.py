"""Lambda entry point for supply chain."""
from kinetic.application import handle
from kinetic.shared.http import boundary
from kinetic.domains.supply_chain import service


@boundary
def handler(event, context):
    return handle('supply-chain', event, context, service)
