"""Advances follow people; payroll allocates recovery without a project at payment time."""
from kinetic.accounting import reconciliation
from kinetic.shared.auth import Identity
import lambda_api as api
from test_model import app_database, data
from test_named_gang_advances import PATH, setup, attend, advance, balance, payroll, settle


def personal(db, wid, amount=1000, request='personal-global-001', **changes):
    return db[0](api.workforce_handler, PATH, 'POST', {'operation': 'advance', 'workerId': wid,
        'date': '2026-10-04', 'amount': amount, 'description': 'Personal cash', 'requestId': request, **changes})


def worker_balance(db, wid):
    return data(db[0](api.workforce_handler, PATH, query={'workerAdvances': 'true', 'workerId': wid}))


def test_personal_advance_needs_no_project_and_retries_do_not_duplicate(app_database):
    db = app_database
    worker = data(db[0](api.workforce_handler, PATH, 'POST', {'operation': 'register', 'name': 'Independent', 'rate': 800}))
    first = data(personal(db, worker['workerId']))
    assert 'projectId' not in first
    assert data(personal(db, worker['workerId']))['advanceId'] == first['advanceId']
    assert worker_balance(db, worker['workerId'])['outstanding'] == 1000
    assert len(worker_balance(db, worker['workerId'])['history']) == 1
    assert personal(db, worker['workerId'], 999)['statusCode'] == 400


def test_projectless_gang_advance_recovers_once_and_reconciles_project_cost(app_database):
    db = app_database
    pid, gang, members = setup(db)
    first = data(advance(db, None, gang, 2000))
    assert 'projectId' not in first
    cycle = payroll(db, pid)
    assert cycle['amount'] == 0
    assert cycle['gangAdvanceRecoveries'][gang['gangId']]['allocationAmount'] == 1400
    other = data(db[0](api.projects_handler, '/projects', 'POST', {'name': 'Other', 'budget': 10000}))['projectId']
    attend(db, other, members, '2026-10-05')
    second = payroll(db, other)
    assert second['amount'] == 800
    assert second['gangAdvanceRecoveries'][gang['gangId']]['allocationAmount'] == 600
    settle(db, pid, cycle)
    settle(db, other, second)
    assert balance(db, gang)['outstanding'] == 0
    actor = Identity(db[2], db[1], frozenset({'operations_admin'}))
    for project in (pid, other):
        assert data(db[0](api.projects_handler, '/projects/' + project))['spent'] == 1400
        assert reconciliation.reconcile(actor, db[1], project)['changes'] == []


def test_personal_balance_carries_and_reopen_releases_reservations(app_database):
    db = app_database
    pid, gang, members = setup(db)
    worker = data(db[0](api.workforce_handler, PATH, 'POST', {'operation': 'register', 'name': 'Independent', 'rate': 900}))
    wid = worker['workerId']
    data(personal(db, wid, 1200))
    attend(db, pid, [worker])
    cycle = payroll(db, pid)
    assert cycle['workerAdvanceRecoveries'][wid]['amount'] == 900
    assert worker_balance(db, wid)['reserved'] == 900
    data(db[0](api.governance_handler, f'/projects/{pid}/payroll/2026-10', 'DELETE'))
    assert worker_balance(db, wid)['reserved'] == 0
    regenerated = payroll(db, pid)
    settle(db, pid, regenerated, 'ungrouped')
    assert worker_balance(db, wid)['outstanding'] == 300
    assert worker_balance(db, wid)['reserved'] == 0
    other = data(db[0](api.projects_handler, '/projects', 'POST', {'name': 'Other', 'budget': 10000}))['projectId']
    attend(db, other, [worker], '2026-11-04')
    second = payroll(db, other, '2026-11')
    assert second['amount'] == 600
    settle(db, other, second)
    assert worker_balance(db, wid)['outstanding'] == 0
    assert data(db[0](api.projects_handler, '/projects/' + other))['spent'] == 900


def test_gang_members_cannot_take_new_personal_advances_without_project(app_database):
    db = app_database
    pid, gang, members = setup(db)
    for member in members:
        assert personal(db, member['workerId'])['statusCode'] == 400
    assert advance(db, None, gang, leaderId=members[1]['workerId'])['statusCode'] == 400


def test_personal_advance_future_date_and_prepared_payroll_are_respected(app_database):
    db = app_database
    pid, gang, members = setup(db)
    worker = data(db[0](api.workforce_handler, PATH, 'POST', {'operation': 'register', 'name': 'Independent', 'rate': 900}))
    wid = worker['workerId']
    attend(db, pid, [worker])
    data(personal(db, wid, 300, date='2026-11-04'))
    first = payroll(db, pid)
    assert first['workerAdvanceRecoveries'][wid]['amount'] == 0
    data(personal(db, wid, 200, request='after-generation-001'))
    assert payroll(db, pid)['amount'] == first['amount']
    settle(db, pid, first)
    assert worker_balance(db, wid)['outstanding'] == 500
