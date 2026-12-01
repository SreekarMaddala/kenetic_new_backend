"""Lifecycle, membership and historical wage behavior through the public API."""
from kinetic.shared import model
from kinetic.shared.database import get_table
import lambda_api as api
from test_feature_workflows import SITE, call
from test_security_workflows import ADMIN_B, ORG_A, ORG_B, PROJECT_A, database, data

PATH = '/supervisor/labour/attendance'


def post(body, **identity):
    return call(api.workforce_handler, PATH, 'POST', body, **identity)


def worker(name='Ravi'):
    return data(post({'operation': 'register', 'name': name, 'rate': 800}))


def gang(name='Masonry', members=None):
    body = {'operation': 'gang_create', 'name': name}
    if members:
        body['memberIds'] = [member['workerId'] for member in members]
    return data(post(body))


def latest(record):
    prefix, identifier = ('WORKER', record['workerId']) if 'workerId' in record else ('GANG', record['gangId'])
    return get_table('WORKFORCE_TABLE').get_item(Key={'PK': 'ORG#' + ORG_A, 'SK': prefix + '#' + identifier}, ConsistentRead=True)['Item']


def action(record, operation, **fields):
    record = latest(record)
    key = 'workerId' if 'workerId' in record else 'gangId'
    return {key: record[key], 'operation': operation, 'expectedVersion': int(record.get('version', 0)), **fields}


def membership(member, target=None):
    return data(post(action(member, 'worker_membership', **({'gangId': target['gangId']} if target else {}))))


def test_remove_member_becomes_individual_then_deactivate_and_restore(database):
    member = worker()
    team = gang(members=[member])
    assert post(action(member, 'worker_status', lifecycleStatus='Inactive', description='Left'))['statusCode'] == 400
    membership(member)
    assert 'gangId' not in latest(member)
    assert latest(team)['memberIds'] == []
    inactive = data(post(action(member, 'worker_status', lifecycleStatus='Inactive', description='Left the site')))
    assert inactive['status'] == 'Inactive'
    assert data(call(api.workforce_handler, PATH))[0]['workerId'] == member['workerId']
    assert post(action(member, 'worker_membership', gangId=team['gangId']))['statusCode'] == 400
    assert post({'operation': 'allocate', 'projectId': PROJECT_A, 'workerId': member['workerId'], 'date': '2026-10-01'})['statusCode'] == 400
    restored = data(post(action(member, 'worker_status', lifecycleStatus='Active', description='Returned')))
    assert restored['workerId'] == member['workerId']
    membership(member, team)
    assert latest(member)['gangId'] == team['gangId']


def test_transfer_leader_updates_both_gangs_and_clears_old_leader(database):
    member = worker()
    old = gang('First', [member])
    new = gang('Second')
    data(post(action(old, 'gang_leader', leaderId=member['workerId'])))
    membership(member, new)
    assert latest(old)['size'] == 0
    assert 'leaderId' not in latest(old)
    assert latest(new)['memberIds'] == [member['workerId']]
    assert latest(member)['gangId'] == new['gangId']


def test_archive_is_reversible_and_keeps_identity(database):
    member = worker()
    saved = data(post(action(member, 'worker_status', lifecycleStatus='Archived', description='Employment ended')))
    assert saved['status'] == 'Archived'
    assert post(action(member, 'worker_update', name='Changed', rate=900))['statusCode'] == 400
    data(post(action(member, 'worker_status', lifecycleStatus='Active', description='Rejoined')))
    assert latest(member)['name'] == 'Ravi'


def test_edits_and_stale_versions_are_checked_and_leader_name_stays_current(database):
    member = worker()
    team = gang(members=[member])
    data(post(action(team, 'gang_leader', leaderId=member['workerId'])))
    update = action(member, 'worker_update', name='Ravi Kumar', rate=850.50, type='Mason')
    changed = data(post(update))
    assert changed['name'] == latest(team)['leaderName'] == 'Ravi Kumar'
    assert changed['rate'] == 850.5
    assert post(update)['statusCode'] == 400
    assert post(action(member, 'worker_update', name='Ravi', rate=0))['statusCode'] == 400
    assert post(action(member, 'worker_update', name='Ravi', rate=1.234))['statusCode'] == 400


def test_gang_rename_updates_roster_and_prevents_duplicate_names(database):
    member = worker()
    team = gang(members=[member])
    data(post(action(team, 'gang_update', name='  New   Masonry  ')))
    assert latest(team)['name'] == latest(member)['gangName'] == 'New Masonry'
    assert data(post({'operation': 'gang_create', 'name': 'New Masonry'}))['gangId'] == team['gangId']
    reused = gang('Masonry')
    assert reused['gangId'] != team['gangId']
    assert gang('Masonry')['gangId'] == reused['gangId']
    other = gang('Other')
    assert post(action(other, 'gang_update', name='new MASONRY'))['statusCode'] == 400
    assert latest(other)['name'] == 'Other'


def test_empty_gangs_can_be_archived_and_restored(database):
    member = worker()
    team = gang(members=[member])
    assert post(action(team, 'gang_status', lifecycleStatus='Archived', description='Closed'))['statusCode'] == 400
    membership(member)
    data(post(action(team, 'gang_status', lifecycleStatus='Archived', description='Closed')))
    assert post(action(member, 'worker_membership', gangId=team['gangId']))['statusCode'] == 400
    data(post(action(team, 'gang_status', lifecycleStatus='Active', description='Reopened')))
    membership(member, team)
    assert latest(team)['size'] == 1


def test_gang_with_outstanding_advances_cannot_be_archived(database):
    team = gang()
    get_table('WORKFORCE_TABLE').put_item(Item={'PK': 'ORG#' + ORG_A, 'SK': 'GANG-ADVANCE-ACCOUNT#' + team['gangId'],
        'orgId': ORG_A, 'gangId': team['gangId'], 'given': 1000, 'recovered': 0, 'version': 1})
    assert post(action(team, 'gang_status', lifecycleStatus='Inactive', description='Closed'))['statusCode'] == 400
    assert latest(team)['status'] == 'Active'


def test_management_cannot_cross_tenants_or_be_used_by_supervisors(database):
    member = worker()
    team = gang()
    bodies = [action(member, 'worker_update', name='Attack', rate=100),
              action(member, 'worker_status', lifecycleStatus='Inactive', description='Attack'),
              action(member, 'worker_membership', gangId=team['gangId']),
              action(team, 'gang_update', name='Attack'),
              action(team, 'gang_status', lifecycleStatus='Archived', description='Attack')]
    for body in bodies:
        assert post(body, sub=ADMIN_B, org=ORG_B)['statusCode'] == 400
        assert post({**body, 'projectId': PROJECT_A}, **SITE)['statusCode'] == 403
        assert post({**body, 'projectId': PROJECT_A})['statusCode'] == 400
    assert latest(member)['name'] == 'Ravi'
    assert 'gangId' not in latest(member)


def test_new_rates_and_membership_do_not_rewrite_saved_wages(database):
    member = worker()
    team = gang(members=[member])
    base = {'workerId': member['workerId'], 'projectId': PROJECT_A, 'date': '2026-10-01'}
    data(post({**base, 'operation': 'allocate'}))
    daily = data(post({**base, 'operation': 'attendance', 'status': 'Present'}, **SITE))
    data(post(action(member, 'worker_update', name='Ravi', rate=1000)))
    membership(member)
    corrected = data(post({**base, 'operation': 'attendance', 'status': 'Half Day', 'expectedVersion': daily['version']}, **SITE))
    assert corrected['rate'] == 800
    assert corrected['wage'] == 400
    assert corrected['gangId'] == team['gangId']
    data(post(action(member, 'worker_status', lifecycleStatus='Inactive', description='Left')))
    key = {'PK': 'ORG#' + ORG_A + '#PROJECT#' + PROJECT_A, 'SK': model.daily_key(member['workerId'], base['date'])}
    stored = get_table('WORKFORCE_TABLE').get_item(Key=key)['Item']
    assert stored['wage'] == 400
    assert stored['gangId'] == team['gangId']
    # Inactive workers remain available in historical payroll and profile reads.
    profile = data(call(api.workforce_handler, PATH + '/' + member['workerId'], query={'projectId': PROJECT_A, 'month': '2026-10'}))
    assert profile['summary']['grossWages'] == 400
    from kinetic.domains.workforce.workers import labour_list
    assert labour_list(get_table('WORKFORCE_TABLE'), key['PK'], '2026-10-01')[0]['grossWages'] == 400


def test_inactive_workers_are_not_in_new_project_rosters(database):
    member = worker()
    data(post(action(member, 'worker_status', lifecycleStatus='Inactive', description='Left')))
    roster = data(call(api.workforce_handler, PATH, query={'projectId': PROJECT_A, 'date': '2026-11-01', 'roster': 'true'}))
    assert roster == []


def test_inactive_and_archived_advance_history_remains_readable(database):
    member = worker()
    data(post({'operation': 'advance', 'workerId': member['workerId'], 'date': '2026-10-01',
               'amount': 500, 'description': 'Personal advance', 'requestId': 'history-advance-001'}))
    data(post(action(member, 'worker_status', lifecycleStatus='Inactive', description='Left')))
    history = data(call(api.workforce_handler, PATH, query={'workerAdvances': 'true', 'workerId': member['workerId']}))
    assert history['outstanding'] == 500
    assert len(history['history']) == 1
    assert post({'operation': 'advance', 'workerId': member['workerId'], 'date': '2026-11-01',
                 'amount': 500, 'description': 'Blocked', 'requestId': 'history-advance-002'})['statusCode'] == 400
    team = gang()
    data(post(action(team, 'gang_status', lifecycleStatus='Archived', description='Closed')))
    details = data(call(api.workforce_handler, PATH, query={'gangAdvances': 'true', 'gangId': team['gangId']}))
    assert details['gangId'] == team['gangId']
    assert details['outstanding'] == 0


def test_concurrent_membership_requests_do_not_overwrite_a_new_assignment(database):
    member = worker()
    first, second = gang('First'), gang('Second')
    stale = action(member, 'worker_membership', gangId=second['gangId'])
    membership(member, first)
    assert post(stale)['statusCode'] == 400
    assert latest(member)['gangId'] == first['gangId']
    assert latest(second).get('size', 0) == 0
