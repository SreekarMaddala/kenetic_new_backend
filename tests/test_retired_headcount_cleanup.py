"""Retired headcount APIs stay removed; cleanup preserves named-worker data."""
import pytest

from kinetic.accounting import audit
from kinetic.shared import model
from kinetic.domains.payroll import records as payroll_records
from kinetic.shared.auth import AuthorizationError, Identity
from kinetic.shared.database import get_table
from kinetic.domains.workforce.cleanup import cleanup
import lambda_api as api
from test_feature_workflows import call
from test_security_workflows import ADMIN_A, ORG_A, ORG_B, PROJECT_A, database, data

PATH = '/supervisor/labour/attendance'


def identity(org=ORG_A, role='operations_admin'):
    return Identity(ADMIN_A, org, frozenset({role}))


def seed(table_name, item):
    get_table(table_name).put_item(Item=model.index_item(item))
    return item


def retired(org=ORG_A, label='Old headcount'):
    gid = model.new_id('worker-gang', label)
    return seed('WORKFORCE_TABLE', {'PK': f'ORG#{org}', 'SK': f'GANG#{gid}',
        'orgId': org, 'gangId': gid, 'name': label, 'entityType': 'worker-gang',
        'status': 'Active', 'attendanceMode': 'headcount', 'size': 10, 'rate': 1000,
        'headcountFrom': '2026-10-01'})


def test_retired_gangs_are_hidden_and_headcount_operations_rejected(database):
    retired()
    named = data(call(api.workforce_handler, PATH, 'POST', {'operation': 'gang_create', 'name': 'Named gang'}))
    assert [gang['gangId'] for gang in data(call(api.workforce_handler, PATH, query={'gangs': 'true'}))] == [named['gangId']]
    assert call(api.workforce_handler, PATH, query={'gangRoster': 'true'})['statusCode'] == 400
    for operation in ['gang_configure', 'gang_allocate', 'gang_attendance', 'gang_advance', 'gang_advance_return']:
        assert call(api.workforce_handler, PATH, 'POST', {'operation': operation, 'projectId': PROJECT_A})['statusCode'] == 400
    assert call(api.workforce_handler, PATH, 'POST', {'operation': 'gang_create', 'name': 'Another', 'attendanceMode': 'headcount'})['statusCode'] == 400


def test_cleanup_previews_then_deletes_only_retired_data_and_releases_workers(database):
    gang, foreign = retired(), retired(ORG_B, 'Foreign headcount')
    member = data(call(api.workforce_handler, PATH, 'POST', {'operation': 'register', 'name': 'Ravi', 'rate': 800}))
    get_table('WORKFORCE_TABLE').update_item(Key={'PK': f'ORG#{ORG_A}', 'SK': 'WORKER#' + member['workerId']},
        UpdateExpression='SET gangId = :gid, gangName = :name',
        ExpressionAttributeValues={':gid': gang['gangId'], ':name': gang['name']})
    named = data(call(api.workforce_handler, PATH, 'POST', {'operation': 'gang_create', 'name': 'Keep named gang'}))
    pk = f'ORG#{ORG_A}#PROJECT#{PROJECT_A}'
    daily = seed('WORKFORCE_TABLE', {'PK': pk, 'SK': f'DAILY#2026-10-01#{member["workerId"]}',
        'entityType': 'daily-wage', 'orgId': ORG_A, 'projectId': PROJECT_A, 'workerId': member['workerId'],
        'gangId': gang['gangId'], 'date': '2026-10-01', 'wage': 800, 'status': 'Present'})
    seed('WORKFORCE_TABLE', {'PK': pk, 'SK': f'GANG-DAILY#2026-10-02#{gang["gangId"]}',
        'orgId': ORG_A, 'projectId': PROJECT_A, 'gangId': gang['gangId'], 'entityType': 'gang-daily', 'wage': 10000})
    preview = cleanup(identity(), ORG_A)
    assert preview['deletedRecords'] == 2 and preview['releasedLabourers'] == 1
    table = get_table('WORKFORCE_TABLE')
    assert table.get_item(Key={key: gang[key] for key in ('PK', 'SK')}).get('Item')
    assert cleanup(identity(), ORG_A, True)['deletedRecords'] == 2
    assert not table.get_item(Key={key: gang[key] for key in ('PK', 'SK')}).get('Item')
    saved = table.get_item(Key={'PK': f'ORG#{ORG_A}', 'SK': 'WORKER#' + member['workerId']})['Item']
    assert saved['name'] == 'Ravi' and 'gangId' not in saved
    assert table.get_item(Key={key: daily[key] for key in ('PK', 'SK')})['Item'] == daily
    assert table.get_item(Key={key: foreign[key] for key in ('PK', 'SK')}).get('Item')
    assert data(call(api.workforce_handler, PATH, query={'gangs': 'true'}))[0]['gangId'] == named['gangId']
    assert cleanup(identity(), ORG_A, True)['deletedRecords'] == 0


def test_cleanup_reverses_retired_cash_spending_and_removes_retry_receipts(database):
    gang = retired()
    table = get_table('WORKFORCE_TABLE')
    cash = {'PK': f'ORG#{ORG_A}#PROJECT#{PROJECT_A}', 'SK': f'GANG-CASH#{gang["gangId"]}#cash1',
        'orgId': ORG_A, 'projectId': PROJECT_A, 'gangId': gang['gangId'], 'entityType': 'gang-cash',
        'operation': 'gang_advance', 'date': '2026-10-01', 'amount': 500}
    audit.put(table, identity(), cash, ConditionExpression='attribute_not_exists(PK)')
    receipt = seed('WORKFORCE_TABLE', {'PK': f'ORG#{ORG_A}', 'SK': 'GANG-CASH-REQUEST#request1',
        'action': {'gangId': gang['gangId']}, 'result': cash})
    key = {'PK': f'ORG#{ORG_A}', 'SK': f'SPENDING#{PROJECT_A}'}
    assert get_table('REPORTING_TABLE').get_item(Key=key)['Item']['amount'] == 500
    cleanup(identity(), ORG_A, True)
    assert get_table('REPORTING_TABLE').get_item(Key=key)['Item']['amount'] == 0
    assert not table.get_item(Key={key: receipt[key] for key in ('PK', 'SK')}).get('Item')


def test_cleanup_does_not_delete_a_gang_referenced_by_a_shared_payroll(database):
    gang = retired()
    cycle_id = model.new_id('payroll')
    pk = f'ORG#{ORG_A}#PROJECT#{PROJECT_A}'
    member = {'labourId': gang['gangId'], 'gangId': gang['gangId'], 'headcountGang': True, 'gross': 1000, 'net': 1000}
    seed('PAYROLL_TABLE', {'PK': pk, 'SK': f'PAYROLL-ENTRY#{cycle_id}#{gang["gangId"]}',
        'orgId': ORG_A, 'projectId': PROJECT_A, 'entityType': 'payroll-entry', 'member': member})
    seed('PAYROLL_TABLE', {'PK': pk, 'SK': 'PAYROLL#2026-10', 'entityType': 'payroll',
        'orgId': ORG_A, 'projectId': PROJECT_A, 'cycleId': cycle_id, 'entryCount': 1,
        'entriesDigest': payroll_records.digest_members([member])})
    result = cleanup(identity(), ORG_A, True)
    assert result['deletedRecords'] == 0 and result['blocked'][0]['gangId'] == gang['gangId']
    assert get_table('WORKFORCE_TABLE').get_item(Key={key: gang[key] for key in ('PK', 'SK')}).get('Item')


def test_cleanup_cannot_cross_organizations_or_run_as_supervisor(database):
    with pytest.raises(ValueError, match='organization'):
        cleanup(identity(ORG_B), ORG_A, True)
    with pytest.raises(AuthorizationError):
        cleanup(identity(role='supervisor'), ORG_A, True)


def test_paid_payroll_is_retained_when_removing_operational_data(database):
    gang = retired()
    cycle_id = model.new_id('payroll')
    pk = f'ORG#{ORG_A}#PROJECT#{PROJECT_A}'
    member = {'labourId': gang['gangId'], 'gangId': gang['gangId'], 'headcountGang': True, 'gross': 1000, 'net': 0}
    entry = seed('PAYROLL_TABLE', {'PK': pk, 'SK': f'PAYROLL-ENTRY#{cycle_id}#{gang["gangId"]}',
        'orgId': ORG_A, 'projectId': PROJECT_A, 'entityType': 'payroll-entry', 'member': member})
    header = seed('PAYROLL_TABLE', {'PK': pk, 'SK': 'PAYROLL#2026-10', 'entityType': 'payroll',
        'orgId': ORG_A, 'projectId': PROJECT_A, 'cycleId': cycle_id, 'entryCount': 1,
        'entriesDigest': payroll_records.digest_members([member]), 'status': 'Paid'})
    result = cleanup(identity(), ORG_A, True, preserve_paid_payroll=True)
    assert not result['blocked'] and result['deletedRecords'] == 1
    assert result['retainedPaidPayrollGangIds'] == [gang['gangId']]
    assert get_table('PAYROLL_TABLE').get_item(Key={key: header[key] for key in ('PK', 'SK')})['Item'] == header
    assert get_table('PAYROLL_TABLE').get_item(Key={key: entry[key] for key in ('PK', 'SK')})['Item'] == entry


def test_existing_payroll_account_bookkeeping_still_releases_reserved_advances(database):
    from kinetic.domains.workforce.legacy_gang_payroll import payroll_account_operations
    gang = retired()
    key = {'PK': f'ORG#{ORG_A}', 'SK': f'GANG-ACCOUNT#{gang["gangId"]}'}
    seed('WORKFORCE_TABLE', {**key, 'orgId': ORG_A, 'gangId': gang['gangId'],
        'entityType': 'gang-account', 'version': 1, 'reserved': 200, 'given': 200})
    member = {'gangId': gang['gangId'], 'headcountGang': True, 'advanceRecovery': 200, 'net': 600}
    cycle = {'orgId': ORG_A, 'projectId': PROJECT_A, 'cycleId': model.new_id('payroll'), 'month': '2026-10'}
    table = get_table('WORKFORCE_TABLE')
    table.meta.client.transact_write_items(TransactItems=payroll_account_operations(table, identity(), cycle, [member], True))
    saved = table.get_item(Key=key)['Item']
    assert (saved['reserved'], saved['recovered'], saved['paid']) == (0, 200, 600)
