"""Project-scoped, versioned subcontractor bills and advances."""
import hashlib
import json
import os
from decimal import Decimal, ROUND_HALF_UP

import boto3
from boto3.dynamodb.conditions import Attr, Key

from kinetic.accounting import audit, transactions
from kinetic.domains.finance import payment_fields as fields
from kinetic.shared import model, pagination
from kinetic.shared.database import get_table
from kinetic.shared.http import _error, _response
from kinetic.shared.queries import _all_items
from kinetic.shared.routing import PAYMENT_WORKSPACE
from kinetic.shared.values import clean, now, versioned_put

MODES = {'NEFT', 'RTGS', 'Cheque', 'Cash', 'UPI'}
EDITABLE = {'Draft', 'Rejected'}


def token(body):
    return fields.text(body.get('requestId', ''), 'a stable request ID', 120, True)


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


def money(value, label, positive=True):
    value = fields.numeric(value, label)
    if (positive and value <= 0) or value != value.quantize(Decimal('.01')):
        raise ValueError(f'{label} must use at most two decimal places and be greater than zero')
    return value


def ok(data, status=200, **extra):
    return _response(status, {'success': True, 'data': data, **extra})


class Workspace:
    def __init__(self, request, kind):
        self.r = request
        self.kind = kind
        self.table = request.table
        self.body = request.data
        self.pk = request.pk
        self.bill = kind == 'bills'
        self.contractor = request.query.get('contractor')
        if self.contractor:
            model.validate_id('subcontractor', self.contractor)

    def key(self, group, suffix=''):
        return f'SCP-{group}#{self.kind}#{suffix}'

    def get(self, sk, required=True):
        item = self.table.get_item(Key={'PK': self.pk, 'SK': sk}, ConsistentRead=True).get('Item')
        if required and not item:
            raise ValueError('Record not found in this project')
        return item

    def base(self, sk, entity, **values):
        return {'PK': self.pk, 'SK': sk, 'entityType': entity, 'orgId': self.r.org_id,
                'projectId': self.r.project_id, 'createdBy': self.r.identity.user_id,
                'updatedAt': now(), 'createdAt': now(), 'version': 1, **values}

    def put(self, item):
        return {'Put': {'TableName': self.table.name, 'Item': item,
                        'ConditionExpression': 'attribute_not_exists(PK)'}}

    def save(self, item, before=None, extra=()):
        operation = versioned_put(self.table, before, item) if before else self.put(item)
        if item['entityType'] == 'subcontractor-financial-record':
            prior, updated = totals(), totals()
            if before and before['status'] != 'Archived':
                accumulate(prior, before, self.bill)
            if item['status'] != 'Archived':
                accumulate(updated, item, self.bill)
            changes = {key: updated[key] - prior[key] for key in updated if updated[key] != prior[key]}
            if changes:
                names = {f'#n{i}': key for i, key in enumerate(changes)}
                values = {f':v{i}': value for i, value in enumerate(changes.values())}
                expression = ', '.join(f'{name} {value}' for name, value in zip(names, values))
                extra = [*extra, {'Update': {'TableName': self.table.name,
                         'Key': {'PK': self.pk, 'SK': self.key('STATS', item['modelId'])},
                         'UpdateExpression': 'ADD ' + expression,
                         'ExpressionAttributeNames': names, 'ExpressionAttributeValues': values}}]
        transactions.transact(self.table, [operation, *extra, audit.operation(
            self.r.identity, item['entityType'] + ('.updated' if before else '.created'), before, item,
        )])
        return clean(item)

    def change(self, before, **values):
        self.check_version(before)
        return dict(before, **values, updatedAt=now(), version=before['version'] + 1)

    def check_version(self, before):
        if type(self.body.get('expectedVersion')) is not int or self.body['expectedVersion'] != before['version']:
            raise ValueError('This record changed. Refresh before saving.')

    def active_model_guard(self, schema):
        return {'ConditionCheck': {'TableName': self.table.name, 'Key': {'PK': self.pk, 'SK': schema['SK']},
                'ConditionExpression': '#status = :active AND #version = :version',
                'ExpressionAttributeNames': {'#status': 'status', '#version': 'version'},
                'ExpressionAttributeValues': {':active': 'Active', ':version': schema['version']}}}

    def retry(self, sk):
        existing = self.get(sk, required=False)
        if existing and existing.get('createHash') != digest(self.body):
            raise ValueError('This request ID was already used for different details')
        return existing

    def rows(self, prefix, **kwargs):
        return _all_items(self.table, KeyConditionExpression=Key('PK').eq(self.pk) &
                          Key('SK').begins_with(prefix), **kwargs)

    def page(self, prefix):
        query = self.r.query
        scope = [self.r.identity.user_id, self.kind]
        filters = None
        if prefix.startswith(self.key('RECORD')):
            filters = (Attr('status').eq('Archived') if query.get('status') == 'Archived'
                       else Attr('status').ne('Archived'))
            for name, key, operator in (
                ('search', 'searchText', 'contains'), ('contractor', 'contractorId', 'eq'),
                ('status', 'status', 'eq'), ('from', 'date', 'gte'), ('to', 'date', 'lte'),
            ):
                if query.get(name):
                    value = fields.text(query[name], name, 200, True)
                    if name == 'search':
                        value = value.casefold()
                    if name in {'from', 'to'}:
                        fields.date_value(value, name)
                    scope.append((name, value))
                    filters &= getattr(Attr(key), operator)(value)
        records, meta = pagination.page(self.table, query, scope, pk=self.pk, prefix=prefix, filters=filters)
        return ok([clean(item) for item in records], meta=meta)

    def summary(self):
        models = self.rows(self.key('MODEL'))
        if self.contractor:
            stats = {}
            for item in self.rows(self.key('RECORD'), FilterExpression=
                                  Attr('contractorId').eq(self.contractor) & Attr('status').ne('Archived')):
                accumulate(stats.setdefault(item['modelId'], totals()), item, self.bill)
        else:
            stats = {item['SK'].rsplit('#', 1)[-1]: {key: item.get(key, 0) for key in totals()}
                     for item in self.rows(self.key('STATS'))}
        overall = totals()
        for summary in stats.values():
            for key, value in summary.items():
                overall[key] += value
        return {'models': [{**clean(item), 'statistics': stats.get(item['modelId'], totals())} for item in models],
                'statistics': overall}

    def model(self, model_id):
        current = self.get(self.key('MODEL', model_id)) if model_id else None
        if self.r.method == 'GET':
            return ok(clean(current) if current else self.summary())
        if current:
            self.check_version(current)
            if current['status'] == 'Archived':
                raise ValueError('This model is archived')
            if self.body.get('action') == 'archive':
                return ok(self.save(self.change(current, status='Archived'), current))
            model_version = current['schemaVersion'] + 1
        else:
            model_id = digest([self.kind, token(self.body)])[:32]
            previous = self.retry(self.key('MODEL', model_id))
            if previous:
                return ok(clean(previous))
            model_version = 1
        body = self.body
        configured_fields = fields.schema(body.get('fields', []), body.get('amountField'))
        amount_field = body.get('amountField') or next(
            (field['key'] for field in configured_fields
             if field['type'] == 'formula' and field['label'].casefold() == 'total amount'), '',
        )
        details = {
            'name': fields.text(body.get('name', ''), 'a model name', 100, True),
            'description': fields.text(body.get('description', ''), 'a model description', 600, True),
            'icon': fields.text(body.get('icon', ''), 'an icon', 32),
            'category': fields.text(body.get('category', ''), 'a category', 80),
            'schemaVersion': model_version,
            'amountField': amount_field,
            'fields': configured_fields,
        }
        if current:
            item = self.change(current, **details)
        else:
            item = self.base(self.key('MODEL', model_id), 'subcontractor-model', modelId=model_id,
                             status='Active', createHash=digest(body), **details)
        history = self.base(self.key('SCHEMA', f'{model_id}#{model_version}'),
                            'subcontractor-model-schema', modelId=model_id, **details)
        return ok(self.save(item, current, [self.put(history)]), 200 if current else 201)

    def attachment(self, identifier, field):
        model.validate_id('document', identifier)
        document = get_table('DOCUMENT_CONTROL_TABLE').get_item(
            Key={'PK': self.pk, 'SK': 'DOCUMENT#' + identifier}, ConsistentRead=True,
        ).get('Item')
        prefix = f'{self.r.org_id}/{self.r.project_id}/'
        if (not document or document.get('status') == 'Archived' or
                not document.get('storageKey', '').startswith(prefix)):
            raise ValueError('Choose a document uploaded to this project')
        if field:
            storage = {'Bucket': os.environ['DOCUMENTS_BUCKET'], 'Key': document['storageKey']}
            client = boto3.client('s3')
            metadata = client.head_object(**storage)
            mime = metadata.get('ContentType', '')
            maximum = field.get('maxBytes', 20 * 1024 * 1024)
            if not 0 < metadata.get('ContentLength', 0) <= maximum:
                raise ValueError(f'{field["label"]} exceeds the allowed file size')
            if (field['type'] == 'image' and mime not in {'image/png', 'image/jpeg', 'image/webp', 'image/gif'}
                    or field.get('mimeTypes') and mime not in field['mimeTypes']):
                raise ValueError(f'{field["label"]} does not accept this file type')
            if field['type'] == 'image':
                stream = client.get_object(**storage, Range='bytes=0-15')['Body']
                try:
                    header = stream.read(16)
                finally:
                    stream.close()
                signatures = {'image/png': header.startswith(b'\x89PNG\r\n\x1a\n'),
                              'image/jpeg': header.startswith(b'\xff\xd8\xff'),
                              'image/webp': header.startswith(b'RIFF') and header[8:12] == b'WEBP',
                              'image/gif': header.startswith((b'GIF87a', b'GIF89a'))}
                if not signatures[mime]:
                    raise ValueError(f'{field["label"]} requires a valid image')

    def attachments(self):
        result = fields.string_list(self.body.get('attachments', []), 'Attachments', 10, 64)
        for identifier in result:
            self.attachment(identifier, None)
        return result

    def details(self, schema, status):
        body = self.body
        contractor = fields.text(body.get('contractorId', ''), 'a subcontractor', 64, True)
        model.validate_id('subcontractor', contractor)
        from kinetic.domains.finance.payments import payment_material
        party = {'contractorId': contractor}
        payment_material(party, self.r.org_id, self.pk)
        values = fields.normalize(schema['fields'], body.get('values', {}), self.attachment,
                                  required=status != 'Draft')
        amount = values.get(schema['amountField']) if schema['amountField'] else body.get('amount')
        if amount is not None and schema['amountField']:
            amount = amount.quantize(Decimal('.01'), rounding=ROUND_HALF_UP)
        if amount is None and status == 'Draft':
            amount = 0
        return dict(
            **party, date=fields.date_value(body.get('date'), 'Record date'),
            billingPeriod=fields.text(body.get('billingPeriod', ''), 'a billing period', 100),
            purpose=fields.text(body.get('purpose', ''), 'a purpose', 600, not self.bill and status != 'Draft'),
            remarks=fields.text(body.get('remarks', ''), 'remarks', 1500), values=values,
            attachments=self.attachments(), amount=money(amount, 'Amount', status != 'Draft' or amount != 0),
        )

    def record(self, model_id, record_id, prefix):
        if not record_id and self.contractor and self.body.get('contractorId') != self.contractor:
            raise ValueError('The record must use the selected subcontractor')
        before = self.scoped_record(prefix + record_id) if record_id else None
        if self.r.method == 'GET':
            schema = self.get(self.key('SCHEMA', f'{model_id}#{before["schemaVersion"]}'))
            return ok({**clean(before), 'schema': clean(schema)})
        if before:
            self.check_version(before)
            action = self.body.get('action', 'edit')
            extra = []
            if action in ('edit', 'migrate'):
                if before['status'] not in EDITABLE:
                    raise ValueError('Only drafts and rejected records can be edited')
                if self.body.get('contractorId') != before['contractorId']:
                    raise ValueError('The subcontractor cannot change after a record number is reserved')
                if action == 'migrate':
                    schema = self.get(self.key('MODEL', model_id))
                    target = self.body.get('targetSchemaVersion')
                    if (type(target) is not int or schema['status'] != 'Active' or target != schema['schemaVersion']
                            or target <= before['schemaVersion']):
                        raise ValueError('Open the latest active model version before migrating this record')
                    extra.append(self.active_model_guard(schema))
                else:
                    schema = self.get(self.key('SCHEMA', f'{model_id}#{before["schemaVersion"]}'))
                changed = self.change(before, schemaVersion=schema['schemaVersion'], **self.details(schema, 'Draft'))
                changed['searchText'] = search_text(changed)
            else:
                changed = self.transition(before, action)
            return ok(self.save(changed, before, extra))
        record_id = digest([self.kind, model_id, token(self.body)])[:32]
        sk = prefix + record_id
        previous = self.retry(sk)
        if previous:
            return ok(clean(previous))
        schema = self.get(self.key('MODEL', model_id))
        if schema['status'] != 'Active':
            raise ValueError('Choose an active model')
        status = self.body.get('status', 'Draft')
        if status not in ('Draft', 'Pending Approval'):
            raise ValueError('Choose draft or pending approval')
        number = fields.text(self.body.get('number', ''), 'a record number', 80)
        number = number or f'{"BILL" if self.bill else "ADV"}-{record_id[:12].upper()}'
        details = self.details(schema, status)
        record = self.base(sk, 'subcontractor-financial-record', recordId=record_id,
                           modelId=model_id, schemaVersion=schema['schemaVersion'],
                           number=number, status=status, createHash=digest(self.body),
                           approvedAmount=0, settledAmount=0, recoveredAmount=0,
                           **details)
        record['searchText'] = search_text(record)
        number_claim = self.base(self.key('NUMBER', digest([details['contractorId'], number.casefold()])),
                                 'subcontractor-record-number', recordId=record_id)
        return ok(self.save(record, extra=[self.active_model_guard(schema), self.put(number_claim)]), 201)

    def transition(self, before, action):
        status = before['status']
        if action == 'submit' and status in EDITABLE:
            saved = self.get(self.key('SCHEMA', f'{before["modelId"]}#{before["schemaVersion"]}'))
            if before['amount'] <= 0 or any(field['required'] and field['key'] not in before['values']
                                            for field in saved['fields']):
                raise ValueError('Complete the required fields and amount before submitting')
            if not self.bill and not before['purpose']:
                raise ValueError('Enter a purpose before submitting the advance')
            return self.change(before, status='Pending Approval')
        if action == 'approve' and status == 'Pending Approval':
            amount = before['amount'] if self.bill else money(self.body.get('approvedAmount'), 'Approved amount')
            if amount > before['amount']:
                raise ValueError('Approved amount exceeds the requested amount')
            return self.change(before, status='Approved', approvedAmount=amount, approvedBy=self.r.identity.user_id)
        if action == 'reject' and status == 'Pending Approval':
            return self.change(before, status='Rejected',
                               rejectionReason=fields.text(self.body.get('reason', ''), 'a rejection reason', 600, True))
        if action == 'archive' and status in EDITABLE:
            return self.change(before, status='Archived')
        if (action == 'close' and not self.bill and status in {'Approved', 'Partially Disbursed', 'Disbursed'}
                and before['settledAmount'] == before['recoveredAmount']):
            return self.change(before, status='Closed')
        raise ValueError('This action is not available for the current status')

    def movement(self, record):
        prefix = self.key('TRANSACTION', record['recordId'] + '#')
        if self.r.method == 'GET':
            identifier = self.r.query.get('transactionId')
            if identifier:
                model.validate_id('payment', identifier)
                return ok(clean(self.get(prefix + identifier)))
            return self.page(prefix)
        if self.body.get('type') == 'reverse':
            return self.reverse(record, prefix)
        identifier = model.new_id('payment', f'{record["recordId"]}|{token(self.body)}')
        sk = prefix + identifier
        existing = self.retry(sk)
        if existing:
            return ok(clean(existing))
        self.check_version(record)
        kind = self.body.get('type')
        amount = money(self.body.get('amount'), 'Transaction amount')
        date = fields.date_value(self.body.get('date'), 'Transaction date')
        if date < record['date']:
            raise ValueError('The transaction cannot predate the record')
        mode = self.body.get('mode')
        if not isinstance(mode, str) or mode not in MODES:
            raise ValueError('Choose a payment mode')
        reference = fields.text(self.body.get('reference', ''), 'a transaction reference', 150, mode != 'Cash')
        partial, complete = ('Partially Paid', 'Paid') if self.bill else ('Partially Disbursed', 'Disbursed')
        cash = kind == ('payment' if self.bill else 'disbursement')
        if cash and record['status'] in {'Approved', partial}:
            settled = record['settledAmount'] + amount
            if settled > record['approvedAmount']:
                raise ValueError('Transaction exceeds the unpaid approved amount')
            changed = self.change(record, settledAmount=settled,
                                  status=complete if settled == record['approvedAmount'] else partial)
        elif kind == 'recovery' and not self.bill and record['status'] in {partial, complete}:
            recovered = record['recoveredAmount'] + amount
            if recovered > record['settledAmount']:
                raise ValueError('Recovery exceeds the outstanding disbursement')
            changed = self.change(record, recoveredAmount=recovered)
        else:
            raise ValueError('This transaction is not allowed for the current status')
        movement = self.base(sk, 'subcontractor-transaction', transactionId=identifier,
                             workspaceRecordId=record['recordId'], type=kind, amount=amount, date=date,
                             mode=mode, reference=reference, status='Approved', createHash=digest(self.body),
                             description=fields.text(self.body.get('remarks', ''), 'remarks', 1500),
                             attachments=self.attachments())
        operations = [self.put(movement), audit.operation(self.r.identity, f'subcontractor.{kind}', after=movement)]
        if cash:
            payment = {**movement, 'SK': 'PAYMENT#' + identifier, 'entityType': 'payment',
                       'paymentId': identifier, 'contractorId': record['contractorId'],
                       'contractorName': record['contractorName'], 'paymentType': 'Payment' if self.bill else 'Advance',
                       'approvedBy': self.r.identity.user_id, 'approvedAt': now()}
            operations += [self.put(payment), audit.operation(self.r.identity, 'payment.approved', after=payment)]
        self.save(changed, record, operations)
        return ok(clean(movement), 201)

    def scoped_record(self, key):
        record = self.get(key)
        if self.contractor and record['contractorId'] != self.contractor:
            raise ValueError('Record not found for this subcontractor')
        return record

    def reverse(self, record, prefix):
        identifier = self.body.get('transactionId')
        model.validate_id('payment', identifier)
        movement = self.get(prefix + identifier)
        token(self.body)
        request_hash = digest(self.body)
        if movement['status'] == 'Reversed':
            if movement.get('reversalHash') == request_hash:
                return ok(clean(movement))
            raise ValueError('This transaction has already been reversed')
        self.check_version(record)
        reference = fields.text(self.body.get('reference', ''), 'a reversal reference', 150, True)
        reason = fields.text(self.body.get('reason', ''), 'a reversal reason', 600, True)
        reversed_fields = {'status': 'Reversed', 'reversalHash': request_hash, 'reversalReason': reason,
                           'reversalReference': reference, 'reversedAt': now(), 'reversedBy': self.r.identity.user_id}
        reversed_movement = dict(movement, **reversed_fields, version=movement['version'] + 1, updatedAt=now())
        operations = [versioned_put(self.table, movement, reversed_movement),
                      audit.operation(self.r.identity, 'subcontractor.transaction-reversed', movement, reversed_movement)]
        settled, recovered = record['settledAmount'], record['recoveredAmount']
        if movement['type'] == 'recovery':
            recovered -= movement['amount']
        else:
            settled -= movement['amount']
            if settled < recovered:
                raise ValueError('Reverse the linked recovery before reversing this disbursement')
            payment = self.get('PAYMENT#' + identifier)
            reversed_payment = dict(payment, **reversed_fields, version=payment['version'] + 1, updatedAt=now())
            operations += [versioned_put(self.table, payment, reversed_payment),
                           audit.operation(self.r.identity, 'payment.reversed', payment, reversed_payment)]
        partial, complete = ('Partially Paid', 'Paid') if self.bill else ('Partially Disbursed', 'Disbursed')
        status = 'Approved' if not settled else complete if settled == record['approvedAmount'] else partial
        updated_record = self.change(record, settledAmount=settled, recoveredAmount=recovered, status=status)
        self.save(updated_record, record, operations)
        return ok(clean(reversed_movement))


def totals():
    return dict(count=0, amount=0, pending=0, pendingAmount=0, approved=0, approvedAmount=0,
                complete=0, settledAmount=0, recoveredAmount=0, outstandingAmount=0)


def search_text(record):
    entries = [record['number'], record['contractorName'], record['remarks'], record['purpose']]
    entries.extend(str(value) for value in record['values'].values())
    return ' '.join(entries).casefold()


def accumulate(stats, record, bill):
    status = record['status']
    stats['count'] += 1
    for key in ('amount', 'approvedAmount', 'settledAmount', 'recoveredAmount'):
        stats[key] += record[key]
    if status == 'Pending Approval':
        stats['pending'] += 1
        stats['pendingAmount'] += record['amount']
    if status in {'Approved', 'Partially Paid', 'Partially Disbursed', 'Paid', 'Disbursed', 'Closed'}:
        stats['approved'] += 1
    if status in {'Paid', 'Disbursed'} or status == 'Closed' and record['settledAmount']:
        stats['complete'] += 1
    stats['outstandingAmount'] += (record['approvedAmount'] - record['settledAmount'] if bill
                                   else record['settledAmount'] - record['recoveredAmount'])


def dispatch(r):
    kind, model_id, record_id, movement = PAYMENT_WORKSPACE.fullmatch(r.path).groups()
    workspace = Workspace(r, kind)
    is_records = bool(model_id and '/records' in r.path)
    if r.method == 'GET':
        if not is_records:
            return workspace.model(model_id)
        prefix = workspace.key('RECORD', model_id + '#')
        if not record_id:
            return workspace.page(prefix)
        return workspace.movement(workspace.scoped_record(prefix + record_id)) if movement else workspace.record(model_id, record_id, prefix)
    if r.method == 'POST' and r.path.endswith('/models'):
        return workspace.model(None)
    if r.method == 'PATCH' and model_id and not is_records:
        return workspace.model(model_id)
    if is_records and ((r.method == 'POST' and not record_id) or (r.method == 'PATCH' and record_id and not movement)):
        return workspace.record(model_id, record_id, workspace.key('RECORD', model_id + '#'))
    if r.method == 'POST' and movement:
        return workspace.movement(workspace.scoped_record(workspace.key('RECORD', model_id + '#' + record_id)))
    return _error(405, 'METHOD_NOT_ALLOWED', 'Unsupported subcontractor payment operation')
