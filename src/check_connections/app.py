import math
import os
import time
from decimal import Decimal

import boto3
from boto3.dynamodb.conditions import Attr

table = boto3.resource("dynamodb").Table(os.environ["TABLE_NAME"])
sns = boto3.client("sns")
TOPIC_ARN = os.environ["TOPIC_ARN"]
STALE_AFTER_MIN = 10
MAX_STALE_BUFFER_MIN = 15
DEFAULT_HEADWAY_MIN = 30
ALERT_LEVELS = ("AT_RISK", "HIGH")


def num(item, key, default=0.0):
    value = item.get(key)
    return float(default) if value is None else float(value)


def clock(minutes):
    minutes = int(round(minutes)) % 1440
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def effective_age(item, now):
    updated_at = num(item, "updated_at", now)
    return num(item, "last_update_age_min") + max(0.0, (now - updated_at) / 60)


def stale_buffer(age):
    if age <= STALE_AFTER_MIN:
        return 0
    return min(MAX_STALE_BUFFER_MIN, 2 + math.ceil((age - STALE_AFTER_MIN) / 2))


def assess(item, now):
    eta = num(item, "last_eta_min")
    departure = num(item, "leg2_departure_min")
    min_transfer = num(item, "min_transfer_min")
    max_transfer = max(num(item, "max_transfer_min"), min_transfer)
    age = effective_age(item, now)
    buffer = stale_buffer(age)
    slack = departure - eta
    needed = max_transfer + buffer
    if slack < min_transfer:
        risk = "HIGH"
    elif slack < needed:
        risk = "AT_RISK"
    else:
        risk = "OK"
    return {
        "risk": risk,
        "slack_min": round(slack, 1),
        "needed_min": round(needed, 1),
        "stale_buffer_min": buffer,
        "update_age_min": round(age, 1),
        "eta_min": eta,
        "departure_min": departure,
    }


def next_service(item, result):
    headway = num(item, "leg2_headway_min", DEFAULT_HEADWAY_MIN) or DEFAULT_HEADWAY_MIN
    ready = result["eta_min"] + result["needed_min"]
    departure = result["departure_min"]
    steps = max(1, math.ceil((ready - departure) / headway))
    return departure + steps * headway


def build_alert(item, result):
    leg1 = item.get("leg1_service", "Leg 1")
    leg2 = item.get("leg2_service", "Leg 2")
    station = item.get("transfer_station", "the transfer station")
    destination = item.get("leg2_to", "your destination")
    traveller = item.get("traveller", "Traveller")
    suggested = next_service(item, result)
    headline = "will likely be MISSED" if result["risk"] == "HIGH" else "is AT RISK"
    lines = [
        f"Hi {traveller},",
        "",
        f"Your connection at {station} {headline}.",
        "",
        f"{leg1} expected arrival: {clock(result['eta_min'])}",
        f"{leg2} scheduled departure: {clock(result['departure_min'])}",
        f"Time available to change: {result['slack_min']} min",
        f"Time you may need: {num(item, 'min_transfer_min'):g}-{result['needed_min']:g} min "
        f"(platform change {num(item, 'min_transfer_min'):g}-{num(item, 'max_transfer_min'):g} min"
        f" + {result['stale_buffer_min']} min stale-data buffer)",
        f"Last live update: {result['update_age_min']} min ago",
        "",
        f"Suggested next service: the {clock(suggested)} departure towards {destination} (next {leg2} after yours).",
        "",
        f"Risk level: {result['risk']}",
        f"Trip ID: {item['trip_id']}",
        "",
        "You will not receive another alert for this trip unless it is re-armed.",
    ]
    subject = f"Fog Mode {result['risk']}: {leg1} -> {leg2} at {station}"
    subject = "".join(ch for ch in subject if 32 <= ord(ch) < 127)[:99]
    return subject, "\n".join(lines), suggested


def record_check(trip_id, result, now):
    table.update_item(
        Key={"trip_id": trip_id},
        UpdateExpression="SET risk_level = :r, last_checked_at = :c, last_check = :d",
        ConditionExpression="attribute_exists(trip_id) AND alert_sent = :f",
        ExpressionAttributeValues={
            ":r": result["risk"],
            ":c": int(now),
            ":d": {k: Decimal(str(v)) for k, v in result.items() if k != "risk"},
            ":f": False,
        },
    )


def claim_alert(trip_id, result, suggested, now):
    try:
        table.update_item(
            Key={"trip_id": trip_id},
            UpdateExpression="SET alert_sent = :t, alert_sent_at = :c, risk_level = :r, suggested_departure_min = :s",
            ConditionExpression="attribute_exists(trip_id) AND alert_sent = :f",
            ExpressionAttributeValues={
                ":t": True,
                ":f": False,
                ":c": int(now),
                ":r": result["risk"],
                ":s": Decimal(str(suggested)),
            },
        )
        return True
    except table.meta.client.exceptions.ConditionalCheckFailedException:
        return False


def release_alert(trip_id):
    table.update_item(
        Key={"trip_id": trip_id},
        UpdateExpression="SET alert_sent = :f REMOVE alert_sent_at",
        ConditionExpression="attribute_exists(trip_id)",
        ExpressionAttributeValues={":f": False},
    )


def process(item, now):
    trip_id = item["trip_id"]
    result = assess(item, now)
    outcome = {"trip_id": trip_id, **result, "alerted": False}
    if result["risk"] not in ALERT_LEVELS:
        try:
            record_check(trip_id, result, now)
        except table.meta.client.exceptions.ConditionalCheckFailedException:
            pass
        return outcome
    subject, message, suggested = build_alert(item, result)
    outcome["suggested_departure"] = clock(suggested)
    if not claim_alert(trip_id, result, suggested, now):
        outcome["skipped"] = "already alerted"
        return outcome
    try:
        sns.publish(TopicArn=TOPIC_ARN, Subject=subject, Message=message)
    except Exception:
        release_alert(trip_id)
        raise
    outcome["alerted"] = True
    return outcome


def candidates(event):
    trip_id = (event or {}).get("trip_id")
    if trip_id:
        item = table.get_item(Key={"trip_id": trip_id}, ConsistentRead=True).get("Item")
        if item and item.get("alert_sent") is False:
            yield item
        return
    kwargs = {"FilterExpression": Attr("alert_sent").eq(False)}
    while True:
        page = table.scan(**kwargs)
        yield from page.get("Items", [])
        if "LastEvaluatedKey" not in page:
            return
        kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]


def handler(event, context):
    now = time.time()
    results = []
    for item in candidates(event):
        try:
            results.append(process(item, now))
        except Exception as exc:
            print(f"Failed to process {item.get('trip_id')}: {exc!r}")
            results.append({"trip_id": item.get("trip_id"), "error": str(exc)})
    alerts = sum(1 for r in results if r.get("alerted"))
    print(f"Checked {len(results)} trip(s), sent {alerts} alert(s)")
    return {"checked": len(results), "alerts_sent": alerts, "results": results}
