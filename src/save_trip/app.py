import base64
import json
import os
import time
import uuid
from decimal import Decimal, InvalidOperation

import boto3

table = boto3.resource("dynamodb").Table(os.environ["TABLE_NAME"])
lambda_client = boto3.client("lambda")
CHECK_FUNCTION_NAME = os.environ["CHECK_FUNCTION_NAME"]

REQUIRED_NUMBERS = ("last_eta_min", "leg2_departure_min", "min_transfer_min", "max_transfer_min")
OPTIONAL_NUMBERS = {"last_update_age_min": 0, "leg2_headway_min": 30}
TEXT_FIELDS = ("traveller", "leg1_service", "leg1_from", "transfer_station", "leg2_service", "leg2_to")


class BadRequest(Exception):
    pass


def to_json(value):
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    raise TypeError(f"Cannot serialise {type(value).__name__}")


def respond(status, body):
    return {
        "statusCode": status,
        "headers": {"Content-Type": "application/json"},
        "body": json.dumps(body, default=to_json),
    }


def parse_body(event):
    body = event.get("body") or "{}"
    if event.get("isBase64Encoded"):
        body = base64.b64decode(body).decode("utf-8")
    try:
        data = json.loads(body)
    except json.JSONDecodeError:
        raise BadRequest("Body must be valid JSON")
    if not isinstance(data, dict):
        raise BadRequest("Body must be a JSON object")
    return data


def number(data, key, default=None, minimum=None):
    value = data.get(key, default)
    if value is None or isinstance(value, bool):
        raise BadRequest(f"{key} is required and must be a number")
    try:
        result = Decimal(str(value))
    except InvalidOperation:
        raise BadRequest(f"{key} must be a number")
    if not result.is_finite():
        raise BadRequest(f"{key} must be a finite number")
    if minimum is not None and result < minimum:
        raise BadRequest(f"{key} must be at least {minimum}")
    return result


def text(data, key):
    value = str(data.get(key) or "").strip()
    return value[:100] or None


def trip_id_from(data):
    trip_id = str(data.get("trip_id") or "").strip()
    if not trip_id:
        raise BadRequest("trip_id is required")
    return trip_id


def save_trip(data):
    item = {"trip_id": str(uuid.uuid4()), "alert_sent": False, "created_at": int(time.time()), "updated_at": int(time.time())}
    for key in REQUIRED_NUMBERS:
        item[key] = number(data, key, minimum=0)
    for key, default in OPTIONAL_NUMBERS.items():
        item[key] = number(data, key, default=default, minimum=0)
    if item["max_transfer_min"] < item["min_transfer_min"]:
        raise BadRequest("max_transfer_min must be greater than or equal to min_transfer_min")
    if item["leg2_headway_min"] <= 0:
        raise BadRequest("leg2_headway_min must be greater than 0")
    for key in TEXT_FIELDS:
        value = text(data, key)
        if value:
            item[key] = value
    table.put_item(Item=item, ConditionExpression="attribute_not_exists(trip_id)")
    return respond(201, {"trip_id": item["trip_id"], "trip": item})


def simulate(data):
    trip_id = trip_id_from(data)
    updates = ["updated_at = :now"]
    values = {":now": int(time.time())}
    if "delay_min" in data:
        updates.append("last_eta_min = last_eta_min + :delay")
        values[":delay"] = number(data, "delay_min")
    if "last_update_age_min" in data:
        updates.append("last_update_age_min = :age")
        values[":age"] = number(data, "last_update_age_min", minimum=0)
    if data.get("rearm_alert") is True:
        updates.append("alert_sent = :f")
        values[":f"] = False
    try:
        result = table.update_item(
            Key={"trip_id": trip_id},
            UpdateExpression="SET " + ", ".join(updates),
            ConditionExpression="attribute_exists(trip_id)",
            ExpressionAttributeValues=values,
            ReturnValues="ALL_NEW",
        )
    except table.meta.client.exceptions.ConditionalCheckFailedException:
        return respond(404, {"error": "Trip not found"})
    return respond(200, {"trip_id": trip_id, "trip": result["Attributes"]})


def get_trip(data):
    trip_id = trip_id_from(data)
    item = table.get_item(Key={"trip_id": trip_id}, ConsistentRead=True).get("Item")
    if not item:
        return respond(404, {"error": "Trip not found"})
    return respond(200, {"trip_id": trip_id, "trip": item})


def check_now(data):
    trip_id = trip_id_from(data)
    result = lambda_client.invoke(
        FunctionName=CHECK_FUNCTION_NAME,
        InvocationType="RequestResponse",
        Payload=json.dumps({"trip_id": trip_id}).encode("utf-8"),
    )
    payload = json.loads(result["Payload"].read() or b"{}")
    if result.get("FunctionError"):
        return respond(502, {"error": "Connection check failed", "detail": payload})
    return respond(200, payload)


ACTIONS = {"save": save_trip, "simulate": simulate, "get": get_trip, "check": check_now}


def handler(event, context):
    method = event.get("requestContext", {}).get("http", {}).get("method", "POST")
    if method != "POST":
        return respond(405, {"error": "Use POST"})
    try:
        data = parse_body(event)
        action = ACTIONS.get(str(data.get("action") or "save"))
        if not action:
            raise BadRequest(f"action must be one of: {', '.join(ACTIONS)}")
        return action(data)
    except BadRequest as exc:
        return respond(400, {"error": str(exc)})
    except Exception as exc:
        print(f"Unhandled error: {exc!r}")
        return respond(500, {"error": "Internal error"})
