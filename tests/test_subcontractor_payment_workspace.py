import boto3
from test_security_workflows import ADMIN_B, ORG_A, ORG_B, PROJECT_A, database, data
from test_subcontractors import call as subcontractor, onboard
from test_feature_workflows import call
import lambda_api as api

BASE = f'/projects/{PROJECT_A}/payments/subcontractor'


def finance(path, method='GET', payload=None, **identity):
    return call(api.finance_handler, path, method, payload, **identity)


def configured(kind):
    definition = data(finance(f'{BASE}/{kind}/models', 'POST', {
        'requestId': 'model-creation', 'name': 'Custom work', 'description': 'A configurable work model',
        'fields': [{'key': 'quantity', 'type': 'number', 'label': 'Quantity', 'required': True},
                   {'key': 'rate', 'type': 'currency', 'label': 'Rate', 'required': True},
                   {'key': 'total', 'type': 'formula', 'label': 'Total', 'formula': 'quantity * rate'}],
        'amountField': 'total',
    }))
    company = onboard()
    party = data(subcontractor(f'/projects/{PROJECT_A}/subcontractors', 'POST', {
        'registryId': company['subcontractorId'], 'scopeOfWork': 'Construction',
    }))
    return f'{BASE}/{kind}/models/{definition["modelId"]}', definition, party['subcontractorId']


def test_versioned_bill_and_partial_transactions_are_counted_once(database):
    path, definition, party = configured('bills')
    body = {'requestId': 'record-creation', 'date': '2026-11-01', 'contractorId': party,
            'status': 'Pending Approval', 'values': {'quantity': 5, 'rate': 20}}
    record = data(finance(path + '/records', 'POST', body))
    record_path = path + '/records/' + record['recordId']
    assert data(finance(path + '/records', 'POST', body))['recordId'] == record['recordId']
    assert record['amount'] == 100
    assert finance(path + '/records', 'POST', {**body, 'requestId': 'invalid-formula', 'values': {
        **body['values'], 'total': 5}})['statusCode'] == 400
    assert data(finance(path, 'PATCH', {'expectedVersion': definition['version'], 'name': 'New work', 'description': 'Revised model',
                                     'fields': [], 'amountField': ''}))['schemaVersion'] == 2
    old = data(finance(record_path))
    assert old['schema']['schemaVersion'] == 1 and old['values']['total'] == 100
    assert finance(path, sub=ADMIN_B, org=ORG_B)['statusCode'] == 403
    assert data(finance(f'{BASE}/advances'))['models'] == []
    approved = data(finance(record_path, 'PATCH', {'action': 'approve', 'expectedVersion': record['version']}))
    movement = {'type': 'payment', 'date': '2026-11-02', 'amount': 40, 'mode': 'UPI',
                'reference': 'bank-receipt-1', 'expectedVersion': approved['version'], 'requestId': 'cash-1'}
    assert finance(record_path + '/transactions', 'POST', {**movement, 'amount': 101})['statusCode'] == 400
    paid = data(finance(record_path + '/transactions', 'POST', movement))
    assert data(finance(record_path + '/transactions', query={'transactionId': paid['transactionId']})) == paid
    assert data(finance(record_path + '/transactions', 'POST', movement))['transactionId'] == paid['transactionId']
    updated = data(finance(record_path))
    assert updated['settledAmount'] == 40 and updated['status'] == 'Partially Paid'
    ledger = data(finance(f'/projects/{PROJECT_A}/payments'))
    assert [(row['paymentType'], row['amount']) for row in ledger] == [('Payment', 40)]
    summary = data(finance(f'{BASE}/bills'))
    assert summary['statistics']['outstandingAmount'] == 60
    reverse = {'type': 'reverse', 'transactionId': paid['transactionId'], 'expectedVersion': updated['version'],
               'requestId': 'cash-undo-1', 'reference': 'undo-1', 'reason': 'Duplicate receipt correction'}
    assert data(finance(record_path + '/transactions', 'POST', reverse))['status'] == 'Reversed'
    assert data(finance(record_path + '/transactions', 'POST', reverse))['status'] == 'Reversed'
    assert data(finance(record_path))['settledAmount'] == 0
    assert data(finance(f'{BASE}/bills'))['statistics']['outstandingAmount'] == 100
    assert data(finance(f'/projects/{PROJECT_A}/payments'))[0]['status'] == 'Reversed'


def test_bill_models_isolate_records_and_apply_schema_migrations_atomically(database):
    path, definition, party = configured('bills')
    fields = [{'key': 'area', 'type': 'number', 'label': 'Area', 'required': True},
              {'key': 'cost', 'type': 'currency', 'label': 'Cost', 'required': True}]
    second = data(finance(f'{BASE}/bills/models', 'POST', {
        'requestId': 'second-model', 'name': 'Slab Bills', 'description': 'Slab quantities',
        'fields': fields, 'amountField': 'cost',
    }))
    second_path = f'{BASE}/bills/models/{second["modelId"]}'
    common = {'date': '2026-11-01', 'contractorId': party}
    first = data(finance(path + '/records', 'POST', {
        **common, 'requestId': 'first-record', 'values': {'quantity': 5, 'rate': 20},
    }))
    slab = data(finance(second_path + '/records', 'POST', {
        **common, 'requestId': 'second-record', 'values': {'area': 4, 'cost': 35},
    }))
    first_path = path + '/records/' + first['recordId']
    assert finance(second_path + '/records/' + first['recordId'])['statusCode'] == 400
    assert data(finance(path, 'PATCH', {
        'expectedVersion': definition['version'], 'fields': fields,
        'amountField': 'cost', 'name': definition['name'], 'description': definition['description'],
    }))['schemaVersion'] == 2
    assert data(finance(first_path))['values']['total'] == 100
    body = {**common, 'action': 'migrate', 'expectedVersion': first['version'],
            'targetSchemaVersion': 2, 'values': {'area': 6, 'cost': 75}}
    assert finance(first_path, 'PATCH', {**body, 'targetSchemaVersion': 1})['statusCode'] == 400
    updated = data(finance(first_path, 'PATCH', body))
    assert updated['schemaVersion'] == 2 and updated['amount'] == 75
    assert data(finance(first_path))['values'] == {'area': 6, 'cost': 75}
    assert data(finance(second_path + '/records/' + slab['recordId']))['values'] == {'area': 4, 'cost': 35}
    summaries = {item['modelId']: item['statistics'] for item in data(finance(f'{BASE}/bills'))['models']}
    assert summaries[definition['modelId']]['amount'] == 75
    assert summaries[second['modelId']]['amount'] == 35


def test_advance_separates_approval_disbursement_and_recovery(database):
    path, _, party = configured('advances')
    record = data(finance(path + '/records', 'POST', {
        'requestId': 'record-creation', 'date': '2026-11-01', 'purpose': 'Mobilization',
        'contractorId': party, 'status': 'Pending Approval', 'values': {'quantity': 5, 'rate': 20},
    }))
    path += '/records/' + record['recordId']
    approved = data(finance(path, 'PATCH', {'action': 'approve', 'approvedAmount': 80,
                                           'expectedVersion': record['version']}))
    data(finance(path + '/transactions', 'POST', {
        'type': 'disbursement', 'amount': 80, 'date': '2026-11-02', 'mode': 'Cash',
        'expectedVersion': approved['version'], 'requestId': 'advance-payment',
    }))
    disbursed = data(finance(path))
    assert disbursed['status'] == 'Disbursed'
    data(finance(path + '/transactions', 'POST', {
        'type': 'recovery', 'amount': 20, 'date': '2026-11-03', 'mode': 'Cash',
        'expectedVersion': disbursed['version'], 'requestId': 'advance-recovery',
    }))
    summary = data(finance(f'{BASE}/advances'))
    assert summary['statistics']['outstandingAmount'] == 60
    assert len(data(finance(path + '/transactions'))) == 2
    assert [row['amount'] for row in data(finance(f'/projects/{PROJECT_A}/payments'))] == [80]


def test_payment_directory_and_shared_model_isolate_subcontractors(database):
    path, definition, first = configured('bills')
    company = data(subcontractor('/subcontractors', 'POST', {
        'name': 'XYZ Contractors', 'contactPerson': 'Lee', 'phone': '9000000000', 'trade': 'Concrete',
    }))
    second = data(subcontractor(f'/projects/{PROJECT_A}/subcontractors', 'POST', {
        'registryId': company['subcontractorId'], 'scopeOfWork': 'Concrete installation',
    }))['subcontractorId']
    payload = {'date': '2026-11-01', 'requestId': 'first-party-bill',
               'values': {'quantity': 5, 'rate': 20}, 'contractorId': first, 'status': 'Pending Approval'}
    record = data(finance(path + '/records', 'POST', payload, query={'contractor': first}))
    other = {**payload, 'requestId': 'second-party-bill', 'contractorId': second,
             'values': {'quantity': 3, 'rate': 20}}
    assert finance(path + '/records', 'POST', other, query={'contractor': first})['statusCode'] == 400
    assert finance(path + '/records', 'POST', payload, query={'contractor': second})['statusCode'] == 400
    second_record = data(finance(path + '/records', 'POST', other, query={'contractor': second}))
    record_path = path + '/records/' + record['recordId']
    assert finance(record_path, query={'contractor': second})['statusCode'] == 400
    assert finance(record_path + '/transactions', query={'contractor': second})['statusCode'] == 400
    approved = data(finance(record_path, 'PATCH', {'action': 'approve', 'expectedVersion': record['version']},
                            query={'contractor': first}))
    data(finance(record_path + '/transactions', 'POST', {
        'type': 'payment', 'amount': 40, 'date': '2026-11-02', 'mode': 'Cash',
        'expectedVersion': approved['version'], 'requestId': 'first-party-payment',
    }, query={'contractor': first}))
    listed = data(finance(path + '/records', query={'contractor': second}))
    assert [item['recordId'] for item in listed] == [second_record['recordId']]
    totals = data(finance(f'{BASE}/bills', query={'contractor': second}))
    assert [(item['modelId'], item['statistics']['amount']) for item in totals['models']] == [(definition['modelId'], 60)]
    directory = data(subcontractor('/subcontractors/analytics', query={
        'view': 'payment-directory', 'project': PROJECT_A,
    }))
    by_assignment = {entry['projects'][0]['assignmentId']: entry for entry in directory}
    assert by_assignment[second]['phone'] == '9000000000'
    first_project = by_assignment[first]['projects'][0]
    assert first_project['bills']['outstandingAmount'] == 60
    assert first_project['transactionCount'] == 1
    assert by_assignment[second]['projects'][0]['bills']['amount'] == 60


def test_images_are_project_scoped_and_checked_against_storage(database, monkeypatch):
    path, definition, party = configured('bills')
    bucket = 'subcontractor-payment-test'
    monkeypatch.setenv('DOCUMENTS_BUCKET', bucket)
    s3 = boto3.client('s3')
    s3.create_bucket(Bucket=bucket)
    storage_key = f'{ORG_A}/{PROJECT_A}/attachment'
    s3.put_object(Bucket=bucket, Key=storage_key, Body=b'not an image', ContentType='image/png')
    image = data(call(api.document_control_handler, f'/projects/{PROJECT_A}/documents', 'POST', {
        'title': 'Invoice attachment', 'storageKey': storage_key,
    }))
    data(finance(path, 'PATCH', {'name': 'With image', 'description': 'Require a supporting image', 'expectedVersion': definition['version'],
                                'fields': [{'key': 'proof', 'type': 'image', 'label': 'Proof',
                                            'required': True, 'maxBytes': 1024}]}))
    body = {'requestId': 'image-record', 'date': '2026-11-01', 'contractorId': party, 'amount': 25,
            'status': 'Pending Approval', 'values': {'proof': [image['documentId']]}}
    assert finance(path + '/records', 'POST', body)['statusCode'] == 400
    s3.put_object(Bucket=bucket, Key=storage_key, Body=b'\x89PNG\r\n\x1a\nexample image', ContentType='image/png')
    record = data(finance(path + '/records', 'POST', body))
    assert record['values']['proof'] == [image['documentId']]
    assert data(finance(path + '/records', query={'search': 'MISSING'})) == []
    assert len(data(finance(path + '/records', query={'search': record['number'].lower()}))) == 1
