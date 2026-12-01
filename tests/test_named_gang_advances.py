"""A leader receives the advance; recovery belongs to the complete gang."""
from kinetic.domains.workforce import gang_advances
from kinetic.shared import model
from kinetic.accounting import transactions as storage
from kinetic.accounting import reconciliation
from kinetic.shared.auth import Identity
from kinetic.shared.database import get_table
import lambda_api as api
from test_model import app_database, data, record_attendance

PATH = '/supervisor/labour/attendance'


def setup(db):
    call = db[0]
    pid = data(call(api.projects_handler, '/projects', 'POST', {'name': 'Site', 'budget': 100000}))['projectId']
    members = [data(call(api.workforce_handler, PATH, 'POST', {'operation': 'register', 'name': name, 'rate': rate}))
               for name, rate in [('Leader', 800), ('Member', 600)]]
    gang = data(call(api.workforce_handler, PATH, 'POST', {'operation': 'gang_create', 'name': 'Masonry', 'memberIds': [m['workerId'] for m in members]}))
    gang = data(call(api.workforce_handler, PATH, 'POST', {'operation': 'gang_leader', 'gangId': gang['gangId'], 'leaderId': members[0]['workerId'], 'expectedVersion': 0}))
    attend(db, pid, members)
    return pid, gang, members


def attend(db, pid, members, day='2026-10-04'):
    for member in members:
        body = {'workerId': member['workerId'], 'projectId': pid, 'date': day}
        data(db[0](api.workforce_handler, PATH, 'POST', dict(body, operation='allocate')))
        data(record_attendance(db, dict(body, operation='attendance', status='Present')))


def advance(db, pid, gang, amount=1000, request='gang-advance-001', **changes):
    return db[0](api.workforce_handler, PATH, 'POST', {'operation': 'gang_advance_record',
        **({'projectId': pid} if pid else {}), 'gangId': gang['gangId'], 'leaderId': gang['leaderId'], 'date': '2026-10-04',
        'amount': amount, 'description': 'Received by leader for whole gang', 'requestId': request, **changes})


def balance(db, gang):
    return data(db[0](api.workforce_handler, PATH, query={'gangAdvances': 'true', 'gangId': gang['gangId']}))


def payroll(db, pid, month='2026-10'):
    return data(db[0](api.governance_handler, f'/projects/{pid}/payroll', 'POST', {'month': month}))


def settle(db, pid, cycle, group='all'):
    return data(db[0](api.governance_handler, f'/projects/{pid}/payroll/disburse', 'POST', {
        'month': cycle['month'], 'expectedCreatedAt': cycle['createdAt'], 'reference': 'receipt-001', 'settlementGroup': group}))


def test_leader_receives_one_gang_advance_and_payroll_deducts_once(app_database):
    pid, gang, members = setup(app_database)
    first = data(advance(app_database, pid, gang))
    assert first['leaderName'] == 'Leader' and first['gangId'] == gang['gangId']
    assert data(advance(app_database, pid, gang))['advanceId'] == first['advanceId']
    assert balance(app_database, gang)['outstanding'] == 1000
    assert len(balance(app_database, gang)['history']) == 1
    for member in members:
        assert app_database[0](api.workforce_handler, PATH, 'POST', {'operation': 'advance', 'workerId': member['workerId'],
            'projectId': pid, 'date': '2026-10-04', 'amount': 100, 'description': 'Personal', 'requestId': 'blocked-personal'})['statusCode'] == 400
    cycle = payroll(app_database, pid)
    assert sum(member['gross'] for member in cycle['staff']) == 1400
    assert cycle['amount'] == 400 and cycle['gangAdvanceRecoveries'][gang['gangId']]['amount'] == 1000
    assert balance(app_database, gang)['reserved'] == 1000
    paid = settle(app_database, pid, cycle, gang['gangId'])
    assert paid['paidAmount'] == 400 and paid['paidGroups'][gang['gangId']]['amount'] == 400
    assert balance(app_database, gang)['outstanding'] == 0
    assert settle(app_database, pid, cycle, gang['gangId'])['paidAmount'] == 400
    assert data(app_database[0](api.projects_handler, '/projects/' + pid))['spent'] == 1400
    actor = Identity(app_database[2], app_database[1], frozenset({'operations_admin'}))
    assert reconciliation.reconcile(actor, app_database[1], pid)['changes'] == []


def test_individual_and_gang_advances_keep_separate_payroll_deductions(app_database):
    pid, gang, members = setup(app_database)
    call = app_database[0]
    worker = data(call(api.workforce_handler, PATH, 'POST', {
        'operation': 'register', 'name': 'Independent', 'rate': 900}))
    attend(app_database, pid, [worker])
    data(call(api.workforce_handler, PATH, 'POST', {'operation': 'advance',
        'workerId': worker['workerId'], 'projectId': pid, 'date': '2026-10-04',
        'amount': 200, 'description': 'Personal advance', 'requestId': 'individual-advance-001'}))
    data(advance(app_database, pid, gang, 500))
    cycle = payroll(app_database, pid)
    individual = next(row for row in cycle['staff'] if row['labourId'] == worker['workerId'])
    assert individual['net'] == 700
    assert sum(row['net'] for row in cycle['staff'] if row.get('gangId') == gang['gangId']) == 1400
    assert cycle['gangAdvanceRecoveries'][gang['gangId']]['amount'] == 500
    assert cycle['amount'] == 1600


def test_whole_gang_balance_carries_between_projects_and_months_without_double_recovery(app_database):
    pid, gang, members = setup(app_database)
    data(advance(app_database, pid, gang, 2000))
    first = payroll(app_database, pid)
    assert first['amount'] == 0 and first['gangAdvanceRecoveries'][gang['gangId']]['carryForward'] == 600
    other = data(app_database[0](api.projects_handler, '/projects', 'POST', {'name': 'Other site', 'budget': 10000}))['projectId']
    attend(app_database, other, members, '2026-11-04')
    second = payroll(app_database, other, '2026-11')
    assert second['amount'] == 800 and second['gangAdvanceRecoveries'][gang['gangId']]['amount'] == 600
    settle(app_database, other, second)
    settle(app_database, pid, first)
    assert balance(app_database, gang)['outstanding'] == 0


def test_reopening_releases_reservation_and_later_advances_do_not_rewrite_snapshot(app_database):
    pid, gang, members = setup(app_database)
    data(advance(app_database, pid, gang, 500))
    cycle = payroll(app_database, pid)
    data(advance(app_database, pid, gang, 300, request='after-payroll-001'))
    assert payroll(app_database, pid)['amount'] == 900
    data(app_database[0](api.governance_handler, f'/projects/{pid}/payroll/2026-10', 'DELETE'))
    assert balance(app_database, gang)['reserved'] == 0
    regenerated = payroll(app_database, pid)
    assert regenerated['amount'] == 600


def test_wrong_leader_and_conflicting_retries_are_rejected(app_database):
    pid, gang, members = setup(app_database)
    assert advance(app_database, pid, gang, leaderId=members[1]['workerId'])['statusCode'] == 400
    data(advance(app_database, pid, gang))
    assert advance(app_database, pid, gang, 999)['statusCode'] == 400
    new_gang = data(app_database[0](api.workforce_handler, PATH, 'POST', {'operation': 'gang_leader', 'gangId': gang['gangId'],
        'leaderId': members[1]['workerId'], 'expectedVersion': gang['version']}))
    assert balance(app_database, new_gang)['outstanding'] == 1000
    data(advance(app_database, pid, new_gang, 100, request='new-leader-001'))
    assert balance(app_database, new_gang)['outstanding'] == 1100
    assert {row['leaderName'] for row in balance(app_database, new_gang)['history']} == {'Leader', 'Member'}


def test_racing_advance_cannot_double_post_balance_or_cash(app_database, monkeypatch):
    pid, gang, members = setup(app_database)
    data(advance(app_database, pid, gang))
    original = storage.transact
    def race(table, operations):
        if any(op.get('Put', {}).get('Item', {}).get('operation') == 'gang_advance_record' for op in operations):
            table.update_item(Key={'PK': f'ORG#{app_database[1]}', 'SK': f'GANG-ADVANCE-ACCOUNT#{gang["gangId"]}'},
                UpdateExpression='ADD #v :one', ExpressionAttributeNames={'#v': 'version'}, ExpressionAttributeValues={':one': 1})
        return original(table, operations)
    monkeypatch.setattr(storage, 'transact', race)
    assert advance(app_database, pid, gang, 100, request='racing-advance-001')['statusCode'] == 409
    assert balance(app_database, gang)['outstanding'] == 1000


def test_supervisors_and_foreign_gangs_cannot_record_advances(app_database):
    pid, gang, members = setup(app_database)
    body = {'operation': 'gang_advance_record', 'gangId': gang['gangId'], 'leaderId': gang['leaderId'],
        'projectId': pid, 'date': '2026-10-04', 'amount': 100, 'description': 'Not permitted', 'requestId': 'supervisor-advance-001'}
    assert record_attendance(app_database, body)['statusCode'] == 403
    assert advance(app_database, pid, {**gang, 'gangId': model.new_id('worker-gang')})['statusCode'] == 400
    assert advance(app_database, pid, gang, 0)['statusCode'] == 400
    assert advance(app_database, pid, gang, 1.001)['statusCode'] == 400
    assert balance(app_database, gang)['outstanding'] == 0


def test_a_future_months_advance_is_not_deducted_from_earlier_payroll(app_database):
    pid, gang, members = setup(app_database)
    data(advance(app_database, pid, gang, 1000, date='2026-11-04'))
    assert payroll(app_database, pid)['amount'] == 1400
    assert balance(app_database, gang)['reserved'] == 0
