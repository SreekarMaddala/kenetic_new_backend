"""Collection views shared by domain HTTP endpoints."""
from kinetic.shared.auth import SUPER_ADMIN, SUPERVISOR
from kinetic.shared.database import get_table
from kinetic.shared import pagination
from kinetic.shared import values as workflow_helpers
from kinetic.shared.http import _response
from kinetic.shared.serialization import _clean
def _collection_page(identity, table, resource, path, query, pk, org):
    prefix = resource.upper() + '#'
    directory = None
    query_pk = pk
    if resource in {'organization', 'user'} and SUPER_ADMIN in identity.roles and not query.get('orgId'):
        directory, query_pk = 'DIRECTORY#' + resource, None
    elif resource in {'expense', 'payment'} and '#PROJECT#' not in pk:
        query_pk, prefix = None, resource + '#'
    elif resource == 'logistics-trip':
        query_pk, prefix = None, resource + '#'
    elif resource == 'warehouse-event' or (resource == 'material' and ('/grn' in path or '/stock' in path)):
        table = get_table('INVENTORY_TABLE')
        if path.endswith('/stock'):
            if query.get('catalog') == 'true':
                query_pk, prefix = 'ORG#' + org, 'INVENTORY-ITEM#'
            else:
                prefix = 'BALANCE#'
        else:
            query_pk = 'ORG#' + org
            prefix = 'WAREHOUSE-ADJUSTMENTS#' if '/adjustments' in path else 'WAREHOUSE-ISSUE-VOUCHERS#' if 'issue-vouchers' in path else 'WAREHOUSE-GRN#'
    scope = [identity.user_id, org, path, sorted((k, v) for k, v in query.items() if k not in {'cursor', 'limit'})]
    items, meta = pagination.page(table, query, scope, pk=query_pk, prefix=prefix, org=None if directory else org, directory=directory)
    if not directory:
        items = [item for item in items if item.get('orgId') == org]
    if resource == 'material' and '/indents' in path:
        items = [item for item in items if workflow_helpers.material_kind(item) == 'indents']
    if resource == 'logistics-trip':
        items = [item for item in items if workflow_helpers.logistics_visible(identity, item) and (not query.get('projectId') or item.get('tripType') == 'vehicle_registration' or item.get('projectId') == query['projectId'])]
    if resource == 'project':
        from kinetic.domains.governance import reporting
        if SUPERVISOR in identity.roles:
            items = [item for item in items if identity.user_id in item.get('supervisorIds', [])]
        items = reporting.project_totals(items, org)
    if path.endswith('/stock') and query.get('catalog') != 'true':
        from kinetic.domains.supply_chain import inventory
        items = [inventory.project_material_summary(table, item, org) for item in items]
    if path.startswith('/supervisor/') and resource in {'warehouse-event', 'material'} and '/grn' in path:
        items = [item for item in items if item.get('targetProjectId') == pk.split('#PROJECT#')[-1]]
    if resource == 'inventory-item' and query.get('catalog') != 'true':
        balances = workflow_helpers.rows(table, org=org, prefix='stock-balance#')
        transit_balances = workflow_helpers.rows(table, org=org, prefix='material-transit#')
        for item in items:
            key = item['itemId']
            central = table.get_item(Key={'PK': pk, 'SK': 'BALANCE#' + key}, ConsistentRead=True).get('Item', {}).get('quantity', 0)
            total = table.get_item(Key={'PK': pk, 'SK': 'TOTAL#' + key}, ConsistentRead=True).get('Item', {}).get('quantity', 0)
            transit = sum(row.get('quantity', 0) for row in transit_balances if row.get('itemId') == key)
            item.update(centralStock=central, totalStock=total, deployedStock=total - central - transit, inTransitStock=transit)
            item['projectBalances'] = [dict(projectId=b['PK'].split('#PROJECT#', 1)[1], quantity=b.get('quantity', 0),
                usedQty=b.get('usedQty', 0), returnedQty=b.get('returnedQty', 0),
                receivedQty=b.get('quantity', 0) + b.get('usedQty', 0) + b.get('returnedQty', 0) + b.get('heldQty', 0) + b.get('damagedQty', 0),
                **{field: b[field] for field in ('heldQty', 'companyHeldQty', 'subcontractorHeldQty', 'damagedQty') if field in b})
                for b in balances if b.get('itemId') == key and '#PROJECT#' in b['PK']]
    return _response(200, {'success': True, 'data': [_clean(item) for item in items], 'pagination': meta})

def _directory_rows(table, resource):
    cursor = None
    result = []
    while True:
        query = {'limit': '100'}
        if cursor:
            query['cursor'] = cursor
        items, meta = pagination.page(table, query, ['platform-metrics', resource], directory='DIRECTORY#' + resource)
        result.extend(items)
        cursor = meta['nextCursor']
        if not cursor:
            return result
