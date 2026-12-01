"""Authenticated session introspection Lambda."""
import logging
from kinetic.shared.auth import active_identity, AuthorizationError
from kinetic.shared.http import _event_parts, _response, _error
def handler(event, context):
    try:
        identity = active_identity(event)
        method, path, _ = _event_parts(event)
        if method == "GET" and path == "/auth/me":
            return _response(200, {"success": True, "data": {"sub": identity.cognito_sub or identity.user_id, "employeeId": identity.user_id, "orgId": identity.organization_id, "role": next(iter(identity.roles))}})
        return _error(404, "NOT_FOUND", "Unknown account operation")
    except AuthorizationError as exc:
        return _error(403, "FORBIDDEN", str(exc))
    except ValueError as exc:
        return _error(400, "INVALID_REQUEST", str(exc))
    except Exception:
        logging.exception("Session validation failed")
        return _error(503, "SERVICE_ERROR", "Account validation is temporarily unavailable")
