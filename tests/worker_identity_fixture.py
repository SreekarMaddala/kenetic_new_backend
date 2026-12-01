"""Supply valid onboarding documents for tests of attendance/payroll workflows.

Identity requirement tests use raw requests in test_worker_identity.py instead.
"""
import uuid
from kinetic.shared import model
from kinetic.domains.workforce.identity import bucket, client


def registration(body, org):
    body = dict(body or {})
    operation = body.get('operation', 'attendance' if body.get('workerId') or body.get('labourAttendanceId') else 'register')
    if operation not in {'register', 'register_allocate'}:
        return body
    body.setdefault('requestId', uuid.uuid4().hex)
    body.setdefault('aadhaarNumber', '234567890123')
    wid = body.get('workerId') or body.get('labourAttendanceId') or model.new_id('worker', body['requestId'])
    s3 = client()
    if bucket() not in [entry['Name'] for entry in s3.list_buckets()['Buckets']]:
        region = s3.meta.region_name
        args = {} if region == 'us-east-1' else {'CreateBucketConfiguration': {'LocationConstraint': region}}
        s3.create_bucket(Bucket=bucket(), **args)
    key = f'{org}/{wid}/' + 'a' * 32 + '.png'
    body.setdefault('photoKey', key)
    s3.put_object(Bucket=bucket(), Key=key, Body=b'\x89PNG\r\n\x1a\nfixture-photo', ContentType='image/png')
    return body
