"""Onboarding requirements, private storage boundaries and safe profile reads."""
import boto3
import pytest

from kinetic.shared import model
from kinetic.shared.database import get_table
import lambda_api as api
from test_security_workflows import database, data, event, ORG_A, ORG_B, ADMIN_B, PROJECT_A, SITE_A

PATH = '/supervisor/labour/attendance'
BUCKET = 'kenetic-workers-details'
PNG = b'\x89PNG\r\n\x1a\n' + b'photo-content'


@pytest.fixture(autouse=True)
def photos(database, monkeypatch):
    monkeypatch.setenv('WORKER_PHOTOS_BUCKET', BUCKET)
    monkeypatch.setenv('WORKER_PHOTOS_REGION', 'us-east-1')
    boto3.client('s3').create_bucket(Bucket=BUCKET)


def call(body=None, method='POST', path=PATH, **kwargs):
    return api.workforce_handler(event(path, method, body, **kwargs), None)


def details(seed='worker-identity-test', org=ORG_A):
    wid = model.new_id('worker', seed)
    key = f'{org}/{wid}/' + 'a' * 32 + '.png'
    boto3.client('s3').put_object(Bucket=BUCKET, Key=key, Body=PNG, ContentType='image/png')
    return {'operation': 'register', 'requestId': seed, 'name': 'Ravi', 'rate': 800,
            'aadhaarNumber': '234567890123', 'photoKey': key}


@pytest.mark.parametrize('missing', ['aadhaarNumber', 'photoKey', 'requestId'])
def test_new_workers_require_identity_fields(missing):
    body = details()
    del body[missing]
    assert call(body)['statusCode'] == 400
    assert not data(call(method='GET'))


@pytest.mark.parametrize('aadhaar', ['123456789012', '2345', 'abcdefghijkl', 234567890123])
def test_invalid_aadhaar_is_rejected(aadhaar):
    assert call({**details(), 'aadhaarNumber': aadhaar})['statusCode'] == 400


def test_upload_is_admin_only_and_uses_authenticated_org_and_stable_worker_id():
    body = {'operation': 'photo_upload', 'requestId': 'upload-worker-test', 'contentType': 'image/png', 'size': len(PNG)}
    response = data(call(body))
    wid = model.new_id('worker', body['requestId'])
    assert response['storageKey'].startswith(f'{ORG_A}/{wid}/')
    assert response['workerId'] == wid
    assert response['upload']['fields']['key'] == response['storageKey']
    assert response['upload']['url'] == f'https://{BUCKET}.s3.us-east-1.amazonaws.com/'
    assert call({**body, 'orgId': ORG_B})['statusCode'] == 403
    assert call({**body, 'projectId': PROJECT_A}, sub=SITE_A, role='supervisor')['statusCode'] == 403
    for changes in ({'size': 5242881}, {'size': 0}, {'contentType': 'text/html'}):
        assert call({**body, **changes})['statusCode'] == 400


def test_worker_photo_must_exist_and_belong_to_same_org_and_worker():
    body = details()
    assert call({**body, 'photoKey': body['photoKey'].replace(ORG_A, ORG_B)})['statusCode'] == 400
    assert call({**body, 'requestId': 'another-worker-id'})['statusCode'] == 400
    boto3.client('s3').delete_object(Bucket=BUCKET, Key=body['photoKey'])
    assert call(body)['statusCode'] == 400


def test_photo_upload_signs_for_bucket_region_when_lambda_runs_elsewhere(monkeypatch):
    monkeypatch.setenv('AWS_REGION', 'ap-south-1')
    monkeypatch.setenv('WORKER_PHOTOS_REGION', 'ap-south-2')
    response = data(call({'operation': 'photo_upload', 'requestId': 'cross-region-upload',
                          'contentType': 'image/png', 'size': len(PNG)}))
    upload = response['upload']
    assert upload['url'] == f'https://{BUCKET}.s3.ap-south-2.amazonaws.com/'
    assert '/ap-south-2/s3/aws4_request' in upload['fields']['x-amz-credential']


def test_non_image_data_is_rejected_even_with_image_content_type():
    body = details()
    boto3.client('s3').put_object(Bucket=BUCKET, Key=body['photoKey'], Body=b'not a photo', ContentType='image/png')
    assert call(body)['statusCode'] == 400


def test_registration_retry_profile_and_lists_preserve_identity_without_exposing_full_aadhaar():
    body = details()
    worker = data(call(body))
    assert data(call(body))['workerId'] == worker['workerId']
    assert worker['aadhaarLast4'] == '0123'
    assert 'aadhaarNumber' not in worker
    assert len(data(call(method='GET'))) == 1
    assert 'aadhaarNumber' not in data(call(method='GET'))[0]
    saved = get_table('WORKFORCE_TABLE').get_item(Key={'PK': f'ORG#{ORG_A}', 'SK': 'WORKER#' + worker['workerId']})['Item']
    assert saved['aadhaarNumber'] == body['aadhaarNumber']
    profile = data(call(method='GET', path=PATH + '/' + worker['workerId']))['worker']
    assert profile['aadhaarLast4'] == '0123'
    assert BUCKET in profile['photoUrl']
    assert 'aadhaarNumber' not in profile
    assert call(method='GET', path=PATH + '/' + worker['workerId'], sub=ADMIN_B, org=ORG_B)['statusCode'] == 403
    assert call({**body, 'aadhaarNumber': '234567890124'})['statusCode'] == 400
    assert call({'operation': 'photo_upload', 'requestId': body['requestId'], 'contentType': 'image/png', 'size': len(PNG)})['statusCode'] == 400


def test_project_onboarding_requires_identity_and_allocates_worker_atomically():
    gang = data(call({'operation': 'gang_create', 'name': 'Masonry'}))
    body = {**details(), 'operation': 'register_allocate', 'gangId': gang['gangId'], 'projectId': PROJECT_A, 'date': '2026-11-29'}
    assert call({key: value for key, value in body.items() if key != 'photoKey'})['statusCode'] == 400
    worker = data(call(body))
    assert worker['gangId'] == gang['gangId']
    assert data(call(body))['workerId'] == worker['workerId']
    roster = data(call(method='GET', query={'projectId': PROJECT_A, 'date': '2026-11-29'}))
    assert roster[0]['allocationConfirmed'] is True
    assert 'aadhaarNumber' not in roster[0]
