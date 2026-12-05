"""Private worker photo uploads and onboarding identity validation."""
import os
import re
import uuid
from decimal import Decimal

import boto3
from botocore.exceptions import ClientError
from botocore.config import Config
from kinetic.shared import model
from kinetic.shared.auth import OPERATIONS_ADMIN, SUPER_ADMIN, require_role
from kinetic.shared.database import get_table

MAX_PHOTO_SIZE = 5 * 1024 * 1024
PHOTO_TYPES = {'image/jpeg': 'jpg', 'image/png': 'png', 'image/webp': 'webp'}


def bucket():
    return os.environ.get('WORKER_PHOTOS_BUCKET', 'kenetic-workers-details')


def client():
    region = os.environ.get('WORKER_PHOTOS_REGION') or os.environ.get('AWS_REGION') or os.environ.get('AWS_DEFAULT_REGION') or 'ap-south-2'
    # Presigned POST must target the bucket region directly; browsers cannot
    # follow a global-endpoint redirect while retaining the signed upload.
    return boto3.client('s3', region_name=region, endpoint_url=f'https://s3.{region}.amazonaws.com',
                        config=Config(signature_version='s3v4', s3={'addressing_style': 'virtual'}))


def upload(identity, body, org):
    require_role(identity, OPERATIONS_ADMIN, SUPER_ADMIN)
    request_id = body.get('requestId')
    if not isinstance(request_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{8,80}', request_id):
        raise ValueError('A valid onboarding requestId is required')
    content_type, size = body.get('contentType'), body.get('size')
    if content_type not in PHOTO_TYPES or isinstance(size, bool) or not isinstance(size, (int, Decimal)) or not 0 < size <= MAX_PHOTO_SIZE:
        raise ValueError('Choose a JPEG, PNG or WebP photo up to 5 MB')
    wid = body.get('workerId') or model.new_id('worker', request_id)
    model.validate_id('worker', wid)
    worker = get_table('WORKFORCE_TABLE').get_item(Key={'PK': f'ORG#{org}', 'SK': f'WORKER#{wid}'}, ConsistentRead=True).get('Item')
    if body.get('workerId'):
        if not worker or worker.get('orgId') != org:
            raise ValueError('Choose a labourer in this organization')
        if worker.get('status') == 'Archived':
            raise ValueError('Restore this labourer before editing')
    elif worker:
        raise ValueError('This worker is already onboarded. Start a new onboarding form.')
    key = f'{org}/{wid}/{uuid.uuid4().hex}.{PHOTO_TYPES[content_type]}'
    post = client().generate_presigned_post(bucket(), key,
        Fields={'Content-Type': content_type},
        Conditions=[{'Content-Type': content_type}, ['content-length-range', 1, MAX_PHOTO_SIZE]], ExpiresIn=300)
    return {'upload': post, 'storageKey': key, 'workerId': wid}


def validate(body, org, wid):
    aadhaar = body.get('aadhaarNumber', '')
    if not isinstance(aadhaar, str) or not re.fullmatch(r'[2-9][0-9]{11}', aadhaar):
        raise ValueError('Enter a 12-digit Aadhaar number starting with 2–9')
    key = body.get('photoKey', '')
    if key in ('', None):
        return {'aadhaarNumber': aadhaar, 'aadhaarLast4': aadhaar[-4:]}
    return {'aadhaarNumber': aadhaar, 'aadhaarLast4': aadhaar[-4:], 'photoKey': validate_photo(key, org, wid)}


def validate_photo(key, org, wid):
    if not isinstance(key, str) or not re.fullmatch(re.escape(f'{org}/{wid}/') + r'[0-9a-f]{32}\.(jpg|png|webp)', key):
        raise ValueError('Upload this labourer\'s photo before onboarding')
    try:
        metadata = client().head_object(Bucket=bucket(), Key=key)
    except ClientError as exc:
        if exc.response['Error']['Code'] in {'404', 'NoSuchKey', 'NotFound'}:
            raise ValueError('Upload this labourer\'s photo before onboarding') from exc
        raise
    if metadata.get('ContentType') not in PHOTO_TYPES or not 0 < metadata.get('ContentLength', 0) <= MAX_PHOTO_SIZE:
        raise ValueError('Choose a JPEG, PNG or WebP photo up to 5 MB')
    stream = client().get_object(Bucket=bucket(), Key=key, Range='bytes=0-31')['Body']
    try:
        header = stream.read(32)
    finally:
        stream.close()
    matches = {'image/jpeg': header.startswith(b'\xff\xd8\xff'),
               'image/png': header.startswith(b'\x89PNG\r\n\x1a\n'),
               'image/webp': header.startswith(b'RIFF') and header[8:12] == b'WEBP'}
    if not matches[metadata['ContentType']]:
        raise ValueError('The uploaded file must be a JPEG, PNG or WebP photo')
    return key


def photo_url(org, worker):
    key = worker.get('photoKey', '')
    wid = worker['workerId']
    if not re.fullmatch(re.escape(f'{org}/{wid}/') + r'[0-9a-f]{32}\.(jpg|png|webp)', key):
        return None
    return client().generate_presigned_url('get_object', Params={'Bucket': bucket(), 'Key': key}, ExpiresIn=300)
