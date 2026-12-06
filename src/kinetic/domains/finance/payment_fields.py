"""Validate versioned payment model schemas and evaluate their numeric fields."""
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
import operator
import re

FIELD_TYPES = frozenset({
    'text', 'textarea', 'number', 'decimal', 'currency', 'date', 'dropdown',
    'multi-select', 'checkbox', 'radio', 'file', 'image', 'formula',
})
NUMERIC_TYPES = frozenset({'number', 'decimal', 'currency', 'formula'})
OPTION_TYPES = frozenset({'dropdown', 'multi-select', 'radio'})
FILE_TYPES = frozenset({'file', 'image'})
OPERATORS = {'+': operator.add, '-': operator.sub, '*': operator.mul, '/': operator.truediv}
KEY_PATTERN = r'[a-z][a-z0-9_]{0,49}'
OPERAND = rf'(?:{KEY_PATTERN}|[0-9]{{1,13}}(?:\.[0-9]{{1,6}})?)'
FORMULA = re.compile(rf'({OPERAND})\s*([+*/-])\s*({OPERAND})')


def text(value, label, limit=200, required=False):
    if not isinstance(value, str) or len(value) > limit or (required and not value.strip()):
        raise ValueError(f'Enter {label} using at most {limit} characters')
    return value.strip()


def numeric(value, label):
    if isinstance(value, bool) or not isinstance(value, (int, Decimal)):
        raise ValueError(f'{label} must be numeric')
    value = Decimal(value)
    if not value.is_finite() or abs(value) > 10**12:
        raise ValueError(f'{label} must be a finite number within the allowed range')
    return value


def date_value(value, label):
    if not isinstance(value, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', value):
        raise ValueError(f'{label} must be a date')
    date.fromisoformat(value)
    return value


def string_list(value, label, limit, length=120):
    if not isinstance(value, list) or len(value) > limit:
        raise ValueError(f'{label} must have at most {limit} entries')
    result = [text(item, label, length, True) for item in value]
    if len(result) != len(set(result)):
        raise ValueError(f'{label} must be unique')
    return result


def field_value(field, value, verify_file=None):
    label, kind = field['label'], field['type']
    if kind in NUMERIC_TYPES:
        value = numeric(value, label)
        precision = field.get('precision', 0 if kind == 'number' else 2)
        rounded = value.quantize(Decimal(1).scaleb(-int(precision)), rounding=ROUND_HALF_UP)
        if kind != 'formula' and rounded != value:
            raise ValueError(f'{label} allows at most {precision} decimal places')
        if rounded < field.get('min', -10**12) or rounded > field.get('max', 10**12):
            raise ValueError(f'{label} is outside its configured range')
        return rounded
    if kind == 'checkbox':
        if not isinstance(value, bool):
            raise ValueError(f'{label} must be checked or unchecked')
        return value
    if kind == 'date':
        return date_value(value, label)
    if kind in OPTION_TYPES:
        values = string_list(value, label, 30) if kind == 'multi-select' else [text(value, label, 120, True)]
        if any(item not in field['options'] for item in values):
            raise ValueError(f'Choose a configured option for {label}')
        return values if kind == 'multi-select' else values[0]
    if kind in FILE_TYPES:
        values = string_list(value, label, 5 if field.get('multiple') else 1, 64)
        if verify_file:
            for item in values:
                verify_file(item, field)
        return values
    return text(value, label, 1500 if kind == 'textarea' else 300)


def schema(fields, amount_field):
    if not isinstance(fields, list) or len(fields) > 40:
        raise ValueError('A model can configure up to 40 fields')
    configured = {}
    for field in fields:
        if not isinstance(field, dict):
            raise ValueError('Invalid model field')
        key, kind = field.get('key', ''), field.get('type', '')
        if not isinstance(key, str) or not re.fullmatch(KEY_PATTERN, key) or key in configured:
            raise ValueError('Each field needs a unique valid key')
        if not isinstance(kind, str) or kind not in FIELD_TYPES:
            raise ValueError('Choose a supported field type')
        item = {'key': key, 'type': kind, 'label': text(field.get('label', ''), 'a field label', 80, True)}
        for name in ('placeholder', 'help'):
            item[name] = text(field.get(name, ''), name)
        for name in ('required', 'hidden', 'showColumn', 'multiple'):
            item[name] = field.get(name, False)
            if not isinstance(item[name], bool):
                raise ValueError(f'{name} must be true or false')
        if kind in NUMERIC_TYPES:
            precision = field.get('precision', 0 if kind == 'number' else 2)
            if type(precision) is not int or not 0 <= precision <= 6:
                raise ValueError('Precision must be an integer from zero to six')
            item['precision'] = precision
            for name in ('min', 'max'):
                if field.get(name) is not None:
                    item[name] = numeric(field[name], name)
            if item.get('min', -10**12) > item.get('max', 10**12):
                raise ValueError('Field minimum exceeds its maximum')
            if kind == 'currency':
                item['currency'] = text(field.get('currency', 'INR'), 'currency code', 3, True).upper()
                if not re.fullmatch('[A-Z]{3}', item['currency']):
                    raise ValueError('Use a three-letter currency code')
        if kind in OPTION_TYPES:
            item['options'] = string_list(field.get('options'), 'Options', 30)
            if not item['options']:
                raise ValueError('Add at least one choice')
        if kind in FILE_TYPES:
            item['mimeTypes'] = string_list(field.get('mimeTypes', []), 'Allowed MIME types', 15)
            size = field.get('maxBytes', 20 * 1024 * 1024)
            if type(size) is not int or not 1 <= size <= 20 * 1024 * 1024:
                raise ValueError('Attachments must be at most 20 MB')
            item['maxBytes'] = size
        if kind == 'formula':
            item['formula'] = text(field.get('formula', ''), 'a formula', 120, True)
            if not FORMULA.fullmatch(item['formula']):
                raise ValueError('Use a basic formula such as quantity * rate')
        if field.get('default') is not None:
            if kind in FILE_TYPES | {'formula'}:
                raise ValueError('Calculated and attachment fields cannot have default values')
            item['default'] = field_value(item, field['default'])
        if item['hidden'] and item['required'] and kind != 'formula' and 'default' not in item:
            raise ValueError('Hidden required fields need a default')
        configured[key] = item
    if amount_field and (not isinstance(amount_field, str) or
                         configured.get(amount_field, {}).get('type') not in NUMERIC_TYPES):
        raise ValueError('The amount field must be numeric or calculated')
    formula_order(configured)
    return list(configured.values())


def formula_order(fields):
    ordered, visiting = {}, set()

    def visit(key):
        if key in ordered or fields[key]['type'] != 'formula':
            return
        if key in visiting:
            raise ValueError('Formula fields cannot depend on each other in a cycle')
        visiting.add(key)
        left, op, right = FORMULA.fullmatch(fields[key]['formula']).groups()
        for operand in (left, right):
            if re.fullmatch(KEY_PATTERN, operand):
                if fields.get(operand, {}).get('type') not in NUMERIC_TYPES:
                    raise ValueError(f'Formula field {key} refers to an unknown or nonnumeric field')
                visit(operand)
        visiting.remove(key)
        ordered[key] = (left, op, right)

    for key in fields:
        visit(key)
    return ordered


def normalize(fields, submitted, verify_file, required=True):
    lookup = {field['key']: field for field in fields}
    if not isinstance(submitted, dict) or submitted.keys() - lookup.keys():
        raise ValueError('Submitted fields do not match this model version')
    result = {}
    for key, field in lookup.items():
        if field['type'] == 'formula':
            if key in submitted:
                raise ValueError('Calculated fields are read-only')
            continue
        value = field.get('default') if field.get('hidden') else submitted.get(key, field.get('default'))
        if value not in (None, '', []):
            result[key] = field_value(field, value, verify_file)
    for key, (left, op, right) in formula_order(lookup).items():
        values = [result.get(operand) if re.fullmatch(KEY_PATTERN, operand) else Decimal(operand)
                  for operand in (left, right)]
        if None not in values:
            if op == '/' and values[1] == 0:
                raise ValueError(f'{lookup[key]["label"]} cannot divide by zero')
            result[key] = field_value(lookup[key], OPERATORS[op](*values))
    for key, field in lookup.items():
        if required and field['required'] and key not in result:
            raise ValueError(f'{field["label"]} is required')
    return result
