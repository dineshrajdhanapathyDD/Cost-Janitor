"""Human approval of a deletion plan. Run by a person, with their own AWS credentials, outside the agent.

The agent has no tool that can do this, and the tool Lambda's role cannot do it either in practice: it only moves a plan
along the state machine it owns. This script moves AWAITING_HUMAN to HUMAN_APPROVED with a conditional write, records who
approved (the caller's IAM identity) and writes an audit item.

    python scripts/approve.py plan-0123456789ab
"""
import sys
import time
import uuid

import boto3

R = "us-east-1"
TABLE = "janitor-dev-plans"
plan_id = sys.argv[1]
ddb = boto3.client("dynamodb", region_name=R)
who = boto3.client("sts", region_name=R).get_caller_identity()["Arn"]
item = ddb.get_item(TableName=TABLE, Key={"pk": {"S": plan_id}}, ConsistentRead=True).get("Item")
if not item or item.get("kind", {}).get("S") != "plan":
    sys.exit("plan not found or expired")
state = item["state"]["S"]
print(f"plan {plan_id}: delete queue {item['queue_name']['S']} (state {state}, reason {item.get('reason', {}).get('S', '')!r})")
if state != "AWAITING_HUMAN":
    sys.exit("only plans in state AWAITING_HUMAN can be approved")
if input("Type 'approve' to approve: ").strip() != "approve":
    sys.exit("not approved")
now = int(time.time())
valid = now + 900
version = int(item["version"]["N"])
ddb.transact_write_items(TransactItems=[
    {"Update": {
        "TableName": TABLE, "Key": {"pk": {"S": plan_id}},
        "UpdateExpression": "SET #s = :h, version = :v1, valid_until = :vu, gsi_sk = :gs, approved_by = :who, approved_at = :now",
        "ConditionExpression": "#s = :w AND version = :v",
        "ExpressionAttributeNames": {"#s": "state"},
        "ExpressionAttributeValues": {":h": {"S": "HUMAN_APPROVED"}, ":w": {"S": "AWAITING_HUMAN"}, ":v": {"N": str(version)}, ":v1": {"N": str(version + 1)},
                                      ":vu": {"N": str(valid)}, ":gs": {"S": f"HUMAN_APPROVED#{valid:012d}"}, ":who": {"S": who}, ":now": {"N": str(now)}}}},
    {"Put": {"TableName": TABLE, "Item": {
        "pk": {"S": f"audit#{plan_id}#{int(time.time() * 1000)}#{uuid.uuid4().hex[:4]}"}, "kind": {"S": "audit"}, "day": {"S": item["day"]["S"]},
        "gsi_sk": {"S": f"AUDIT#{now:012d}"}, "plan_id": {"S": plan_id}, "queue_name": {"S": item["queue_name"]["S"]},
        "from_state": {"S": "AWAITING_HUMAN"}, "to_state": {"S": "HUMAN_APPROVED"}, "actor": {"S": who}, "note": {"S": "approved by a person via scripts/approve.py"},
        "code": {"S": item.get("code", {}).get("S", "")}, "cid": {"S": ""}, "at": {"N": str(now)}, "expires_at": {"N": str(now + 30 * 86400)}}}},
])
print(f"approved by {who}. The agent can now call delete_queue with this plan_id (valid for 15 minutes).")
