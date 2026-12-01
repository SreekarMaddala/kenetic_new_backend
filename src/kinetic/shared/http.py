"""HTTP parsing, consistent response envelopes and boundary error handling."""
import json
import logging
from decimal import Decimal
from functools import wraps
from botocore.exceptions import ClientError
from kinetic.shared.auth import AuthorizationError
from kinetic.shared.values import HttpError
from kinetic.shared.database import convert_floats_to_decimals
def _response(status, payload):
    return {
        "statusCode": status,
        "headers": {
            "Content-Type": "application/json",
            "Cache-Control": "no-store",
        },
        "body": json.dumps(payload, default=lambda value: int(value) if isinstance(value, Decimal) and value == value.to_integral_value() else float(value) if isinstance(value, Decimal) else str(value)),
    }

def _error(status, code, message):
    return _response(status, {"success": False, "error": {"code": code, "message": message}})

def _event_parts(event):
    http = event.get("requestContext", {}).get("http", {})
    method = (http.get("method") or event.get("httpMethod") or "GET").upper()
    path = event.get("rawPath") or event.get("path") or ""
    stage = event.get("requestContext", {}).get("stage") or ""
    if stage and path.startswith(f"/{stage}"):
        path = path[len(stage) + 1:]
    if not path.startswith("/"):
        path = "/" + path
    body = event.get("body") or "{}"
    try:
        data = json.loads(body) if isinstance(body, str) else body
    except json.JSONDecodeError:
        raise ValueError("Request body must be valid JSON")
    if not isinstance(data, dict):
        raise ValueError("Request body must be a JSON object")
    return method, path.rstrip("/"), convert_floats_to_decimals(data)


def boundary(handler):
    """Translate application failures at the Lambda boundary."""
    @wraps(handler)
    def invoke(event, context):
        try:
            return handler(event, context)
        except AuthorizationError as exc:
            return _error(403, "FORBIDDEN", str(exc))
        except HttpError as exc:
            return _response(exc.status, exc.payload)
        except ValueError as exc:
            return _error(400, "INVALID_REQUEST", str(exc))
        except ClientError as exc:
            code = exc.response['Error']['Code']
            if code in {'ConditionalCheckFailedException', 'UsernameExistsException', 'TransactionCanceledException'}:
                return _error(409, 'CONFLICT', 'The record already exists or was changed. Refresh and try again.')
            logging.exception('AWS operation failed')
            return _error(502, 'SERVICE_ERROR', 'The account or data service could not complete the operation')
        except Exception:
            logging.exception('Domain operation failed')
            return _error(500, 'INTERNAL_ERROR', 'The request could not be processed')
    return invoke
