"""Monthly muster cash history stays accurate after payroll recovery."""
from kinetic.shared import model
from kinetic.shared.database import get_table
import lambda_api as api
from test_model import app_database, data, record_attendance
from test_worker_profiles import registered, PATH


def test_muster_retains_original_advances_after_payment_and_keeps_months_separate(app_database):
    db = app_database
    call, pid, wid = registered(db)
    day = {'workerId': wid, 'projectId': pid, 'date': '2026-10-04'}
    data(call(api.workforce_handler, PATH, 'POST', dict(day, operation='allocate')))
    data(record_attendance(db, dict(day, operation='attendance', status='Present')))
    data(call(api.workforce_handler, PATH, 'POST', dict(day, operation='advance', amount=100, description='Site cash', requestId='muster-site-cash-001')))
    data(call(api.workforce_handler, PATH, 'POST', {'operation': 'advance', 'workerId': wid, 'date': '2026-10-04',
        'amount': 50, 'description': 'Personal cash', 'requestId': 'muster-personal-cash-001'}))
    endpoint = f'/projects/{pid}/payroll'
    cycle = data(call(api.governance_handler, endpoint, 'POST', {'month': '2026-10'}))
    data(call(api.governance_handler, endpoint + '/disburse', 'POST', {'month': '2026-10',
        'reference': 'muster-payroll-payment', 'expectedCreatedAt': cycle['createdAt']}))
    org_table = get_table('ORGANIZATIONS_TABLE')
    org_table.update_item(Key={'PK': f'ORG#{db[1]}', 'SK': f'ORGANIZATION#{db[1]}'},
        UpdateExpression='SET #n = :name', ExpressionAttributeNames={'#n': 'name'}, ExpressionAttributeValues={':name': 'Example Construction'})
    query = {'projectId': pid, 'month': '2026-10', 'muster': 'true'}
    profile = data(call(api.workforce_handler, PATH + '/' + wid, query=query))
    assert profile['muster']['organizationName'] == 'Example Construction'
    assert profile['muster']['projectName'] == 'Site'
    assert sum(row['amount'] for row in profile['muster']['advances']) == 150
    assert {row['scope'] for row in profile['muster']['advances']} == {'project', 'organization'}
    assert profile['recordedAdvances'] == 0
    assert profile['summary']['outstanding'] == 0
    november = data(call(api.workforce_handler, PATH + '/' + wid, query={**query, 'month': '2026-11'}))
    assert november['muster']['advances'] == []
    assert november['attendance'] == []
    # Fetching the standard profile keeps the additional history read optional.
    plain = data(call(api.workforce_handler, PATH + '/' + wid, query={'projectId': pid, 'month': '2026-10'}))
    assert 'muster' not in plain


def test_supervisor_muster_excludes_organization_wide_personal_cash(app_database):
    db = app_database
    call, pid, wid = registered(db)
    day = {'workerId': wid, 'projectId': pid, 'date': '2026-10-04'}
    data(call(api.workforce_handler, PATH, 'POST', dict(day, operation='allocate')))
    data(record_attendance(db, dict(day, operation='attendance', status='Present')))
    data(call(api.workforce_handler, PATH, 'POST', {'operation': 'advance', 'workerId': wid, 'date': '2026-10-04',
        'amount': 50, 'description': 'Personal cash', 'requestId': 'muster-private-cash-001'}))
    event = {'rawPath': PATH + '/' + wid, 'queryStringParameters': {'projectId': pid, 'month': '2026-10', 'muster': 'true'},
        'requestContext': {'http': {'method': 'GET'}, 'authorizer': {'jwt': {'claims': {
            'sub': '22222222-2222-4222-8222-222222222222', 'custom:org_id': db[1], 'cognito:groups': ['supervisor'],
        }}}}}
    result = data(api.workforce_handler(event, None))
    assert result['muster']['organizationAdvancesIncluded'] is False
    assert result['muster']['advances'] == []


def test_muster_reads_all_advance_pages_and_excludes_deleted_entries(app_database):
    call, pid, wid = registered(app_database)
    table = get_table('WORKFORCE_TABLE')
    pk = f'ORG#{app_database[1]}#PROJECT#{pid}'
    for index in range(105):
        identifier = model.new_id('record', f'muster-advance-{index}')
        table.put_item(Item={'PK': pk, 'SK': f'WORKER-ADVANCE#{wid}#2026-10-04#{identifier}',
            'advanceId': identifier, 'date': '2026-10-04', 'amount': 1, 'description': 'Cash', 'status': 'Deleted' if index == 0 else 'Active'})
    profile = data(call(api.workforce_handler, PATH + '/' + wid, query={'projectId': pid, 'month': '2026-10', 'muster': 'true'}))
    assert len(profile['muster']['advances']) == 104
    assert sum(row['amount'] for row in profile['muster']['advances']) == 104
