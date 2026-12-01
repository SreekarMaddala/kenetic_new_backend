"""Supervisor check-in, check-out and attendance history."""
from datetime import datetime, timezone
from decimal import Decimal
from boto3.dynamodb.conditions import Key
from kinetic.shared.auth import AuthorizationError, SUPERVISOR
from kinetic.accounting import audit
from kinetic.shared import model
from kinetic.shared.http import _response, _error
from kinetic.shared.serialization import _clean
from kinetic.shared.queries import _all_items
def _attendance_location(body):
    location = body.get("location")
    if not isinstance(location, dict):
        raise ValueError("Allow location access before checking in or out")
    result = {}
    for field, low, high in [("latitude", -90, 90), ("longitude", -180, 180), ("accuracy", 0, None)]:
        value = location.get(field)
        if isinstance(value, bool) or not isinstance(value, (int, Decimal)) or not Decimal(value).is_finite() or value < low or (high is not None and value > high):
            raise ValueError(f"Invalid location {field}")
        result[field] = value
    return result

def _attendance(identity, table, pk, project_id, org_id, path, method, body):
    if method == "POST" and SUPERVISOR not in identity.roles:
        raise AuthorizationError("Only supervisors can check in or out")
    now = datetime.now(timezone.utc)
    record_id = f"{identity.user_id}#{now.date().isoformat()}"
    key = {"PK": pk, "SK": f"ATTENDANCE#{record_id}"}
    if method == "POST" and path.endswith("/check-in"):
        location = _attendance_location(body)
        item = {**key, "attendanceId": (model.new_id('attendance', f'{org_id}|{project_id}|{record_id}')), "entityType": "attendance", "orgId": org_id,
                "projectId": project_id, "supervisorId": identity.user_id, "createdBy": identity.user_id,
                "date": now.date().isoformat(), "checkIn": now.isoformat(), "createdAt": now.isoformat(),
                "checkInLocation": {**location, "recordedAt": now.isoformat()}}
        audit.put(table, identity, item, ConditionExpression="attribute_not_exists(PK)")
        return _response(201, {"success": True, "data": _clean(item)})
    if method == "POST" and path.endswith("/check-out"):
        location = _attendance_location(body)
        existing = table.get_item(Key=key, ConsistentRead=True).get("Item")
        if not existing or existing.get("orgId") != org_id:
            return _error(409, "NO_CHECK_IN", "Check in before checking out")
        seconds = int((now - datetime.fromisoformat(existing["checkIn"])).total_seconds())
        updated = dict(existing, checkOut=now.isoformat(), durationSeconds=seconds,
                       checkOutLocation={**location, "recordedAt": now.isoformat()})
        audit.put(table, identity, updated, before=existing, action="attendance.checked-out",
                  ConditionExpression="attribute_exists(checkIn) AND attribute_not_exists(checkOut) AND orgId = :org",
                  ExpressionAttributeValues={":org": org_id})
        return _response(200, {"success": True, "data": _clean(updated)})
    if method == "GET" and path.endswith("/history"):
        prefix = f"ATTENDANCE#{identity.user_id}#" if SUPERVISOR in identity.roles else "ATTENDANCE#"
        items = _all_items(table, KeyConditionExpression=Key("PK").eq(pk) & Key("SK").begins_with(prefix))
        return _response(200, {"success": True, "data": [_clean(i) for i in items if i.get("orgId") == org_id]})
    return _error(405, "METHOD_NOT_ALLOWED", "Unsupported attendance operation")
