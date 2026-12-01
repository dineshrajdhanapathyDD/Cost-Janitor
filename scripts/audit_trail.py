"""Print the audit trail for one plan (or today's events) from the plans table. Read-only.

    python scripts/audit_trail.py plan-0123456789ab
    python scripts/audit_trail.py            # every audit event today
"""
import sys
from datetime import datetime, timezone

import boto3

ddb = boto3.client("dynamodb", region_name="us-east-1")
day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
want = sys.argv[1] if len(sys.argv) > 1 else None
items, kw = [], dict(TableName="janitor-dev-plans", IndexName="by-day-state", KeyConditionExpression="#d = :d AND begins_with(gsi_sk, :a)",
                     ExpressionAttributeNames={"#d": "day"}, ExpressionAttributeValues={":d": {"S": day}, ":a": {"S": "AUDIT#"}})
while True:
    r = ddb.query(**kw)
    items += r["Items"]
    if "LastEvaluatedKey" not in r:
        break
    kw["ExclusiveStartKey"] = r["LastEvaluatedKey"]
rows = sorted(((int(i["at"]["N"]), i) for i in items if not want or i["plan_id"]["S"] == want), key=lambda r: (r[0], r[1]["pk"]["S"]))
for at, i in rows:
    print(datetime.fromtimestamp(at, timezone.utc).strftime("%H:%M:%S"), i["plan_id"]["S"], i["queue_name"]["S"], f"{i['from_state']['S'] or '-'} -> {i['to_state']['S']}", "|", i["actor"]["S"], "|", i["note"]["S"])
print(f"{len(rows)} audit events for {day}")
