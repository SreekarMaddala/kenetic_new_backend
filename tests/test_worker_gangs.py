import pytest

from kinetic.shared import model
from kinetic.shared.database import get_table
import lambda_api as api
from test_feature_workflows import SITE, call
from test_security_workflows import ADMIN_B, ORG_A, ORG_B, PROJECT_A, database, data

PATH = '/supervisor/labour/attendance'


def create_gang(name='Masonry gang', **identity):
    return data(call(api.workforce_handler, PATH, 'POST', {'operation': 'gang_create', 'name': name}, **identity))


def test_create_empty_gang_then_create_workers_inside_it(database):
    gang = create_gang()
    assert gang['gangId'].startswith('gng_')
    assert data(call(api.workforce_handler, PATH)) == []
    assert data(call(api.workforce_handler, PATH, query={'gangs': 'true'}))[0]['gangId'] == gang['gangId']
    body = {'operation': 'register', 'gangId': gang['gangId'], 'name': 'Ravi', 'rate': 800, 'requestId': 'gang-worker-ravi'}
    first = data(call(api.workforce_handler, PATH, 'POST', body))
    assert (first['gangId'], first['gangName']) == (gang['gangId'], gang['name'])
    assert data(call(api.workforce_handler, PATH, 'POST', body))['workerId'] == first['workerId']
    second = data(call(api.workforce_handler, PATH, 'POST', {**body, 'name': 'Suresh', 'requestId': 'gang-worker-suresh'}))
    workers = data(call(api.workforce_handler, PATH))
    assert {worker['workerId'] for worker in workers} == {first['workerId'], second['workerId']}
    assert all(worker['gangId'] == gang['gangId'] for worker in workers)
    # A gang is a registry grouping; allocations and attendance remain dated.
    allocation = {'projectId': PROJECT_A, 'workerId': first['workerId'], 'date': '2026-10-11'}
    data(call(api.workforce_handler, PATH, 'POST', dict(allocation, operation='allocate')))
    assert call(api.workforce_handler, PATH, 'POST', dict(allocation, status='Present'))['statusCode'] == 403
    data(call(api.workforce_handler, PATH, 'POST', dict(allocation, status='Present'), **SITE))


def test_gang_names_are_normalized_and_creation_retries_do_not_duplicate(database):
    first = create_gang('  Masonry   gang  ')
    assert first['name'] == 'Masonry gang'
    assert create_gang('masonry GANG')['gangId'] == first['gangId']
    assert len(data(call(api.workforce_handler, PATH, query={'gangs': 'true'}))) == 1
    assert create_gang('Steel gang')['gangId'] != first['gangId']


def test_gangs_and_members_are_organization_scoped_and_admin_only(database):
    gang = create_gang()
    assert data(call(api.workforce_handler, PATH, query={'gangs': 'true'}, sub=ADMIN_B, org=ORG_B)) == []
    assert call(api.workforce_handler, PATH, query={'gangs': 'true', 'projectId': PROJECT_A}, **SITE)['statusCode'] == 403
    assert call(api.workforce_handler, PATH, 'POST', {'operation': 'gang_create', 'name': 'Forbidden', 'projectId': PROJECT_A}, **SITE)['statusCode'] == 403
    assert call(api.workforce_handler, PATH, 'POST', {'operation': 'gang_create', 'name': 'Wrong scope', 'projectId': PROJECT_A})['statusCode'] == 400
    body = {'operation': 'register', 'name': 'Worker', 'rate': 800, 'gangId': gang['gangId']}
    assert call(api.workforce_handler, PATH, 'POST', body, sub=ADMIN_B, org=ORG_B)['statusCode'] == 400
    assert call(api.workforce_handler, PATH, 'POST', {**body, 'gangId': model.new_id('worker-gang')})['statusCode'] == 400
    assert call(api.workforce_handler, PATH, 'POST', {**body, 'gangId': 'forged'})['statusCode'] == 400
    assert get_table('WORKFORCE_TABLE').get_item(Key={'PK': f'ORG#{ORG_A}', 'SK': 'GANG#' + gang['gangId']})['Item']['name'] == gang['name']


@pytest.mark.parametrize('name', ['', '  ', 'x' * 129, 123])
def test_invalid_gang_names_are_rejected(database, name):
    assert call(api.workforce_handler, PATH, 'POST', {'operation': 'gang_create', 'name': name})['statusCode'] == 400


def onboard(call_api, name, **identity):
    return data(call_api(api.workforce_handler, PATH, 'POST', {
        'operation': 'register', 'name': name, 'rate': 800,
    }, **identity))


def test_onboard_then_form_gang_then_assign_and_change_leader(database):
    ravi, suresh = onboard(call, 'Ravi'), onboard(call, 'Suresh')
    body = {'operation': 'gang_create', 'name': 'Named masonry',
            'memberIds': [ravi['workerId'], suresh['workerId']]}
    gang = data(call(api.workforce_handler, PATH, 'POST', body))
    assert gang['size'] == 2
    assert 'leaderId' not in gang
    assert data(call(api.workforce_handler, PATH, 'POST', body))['gangId'] == gang['gangId']
    members = data(call(api.workforce_handler, PATH))
    assert all(member['gangId'] == gang['gangId'] for member in members)
    assign = {'operation': 'gang_leader', 'gangId': gang['gangId'],
              'leaderId': ravi['workerId'], 'expectedVersion': 0}
    saved = data(call(api.workforce_handler, PATH, 'POST', assign))
    assert (saved['leaderId'], saved['leaderName'], saved['version']) == (ravi['workerId'], 'Ravi', 1)
    assert call(api.workforce_handler, PATH, 'POST', {**assign, 'leaderId': suresh['workerId']})['statusCode'] == 400
    changed = data(call(api.workforce_handler, PATH, 'POST', {**assign, 'leaderId': suresh['workerId'], 'expectedVersion': 1}))
    assert changed['leaderName'] == 'Suresh'


def test_membership_is_validated_atomically_and_cannot_join_two_gangs(database):
    worker = onboard(call, 'Ravi')
    body = {'operation': 'gang_create', 'name': 'Invalid gang',
            'memberIds': [worker['workerId'], model.new_id('worker')]}
    assert call(api.workforce_handler, PATH, 'POST', body)['statusCode'] == 400
    assert data(call(api.workforce_handler, PATH, query={'gangs': 'true'})) == []
    assert 'gangId' not in data(call(api.workforce_handler, PATH))[0]
    for member_ids in [[], [worker['workerId'], worker['workerId']], [model.new_id('worker')] * 81]:
        assert call(api.workforce_handler, PATH, 'POST', {**body, 'memberIds': member_ids})['statusCode'] == 400
    data(call(api.workforce_handler, PATH, 'POST', {**body, 'name': 'First gang', 'memberIds': [worker['workerId']]}))
    assert call(api.workforce_handler, PATH, 'POST', {**body, 'name': 'Second gang', 'memberIds': [worker['workerId']]})['statusCode'] == 400


def test_members_and_leaders_are_scoped_to_gang_organization_and_admin(database):
    member, outsider = onboard(call, 'Member'), onboard(call, 'Outsider')
    foreign = onboard(call, 'Foreign', sub=ADMIN_B, org=ORG_B)
    create = {'operation': 'gang_create', 'name': 'Scoped gang', 'memberIds': [member['workerId']]}
    assert call(api.workforce_handler, PATH, 'POST', {**create, 'memberIds': [foreign['workerId']]})['statusCode'] == 400
    gang = data(call(api.workforce_handler, PATH, 'POST', create))
    assign = {'operation': 'gang_leader', 'gangId': gang['gangId'], 'expectedVersion': 0}
    for invalid in [outsider, foreign]:
        assert call(api.workforce_handler, PATH, 'POST', {**assign, 'leaderId': invalid['workerId']})['statusCode'] == 400
    valid = {**assign, 'leaderId': member['workerId']}
    assert call(api.workforce_handler, PATH, 'POST', dict(valid, projectId=PROJECT_A), **SITE)['statusCode'] == 403
    assert call(api.workforce_handler, PATH, 'POST', valid, sub=ADMIN_B, org=ORG_B)['statusCode'] == 400
    assert call(api.workforce_handler, PATH, 'POST', dict(valid, projectId=PROJECT_A))['statusCode'] == 400
