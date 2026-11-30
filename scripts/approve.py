"""Human approval of a deletion plan. Run by a person, with their own AWS credentials, outside the agent.

The agent has no tool that can do this. The tool Lambda cannot do it either: it only moves a plan
from approved to used. Usage:  python scripts/approve.py plan-0123456789ab
"""
import sys
import time

import boto3

R = "us-east-1"
plan_id = sys.argv[1]
ddb = boto3.client("dynamodb", region_name=R)
item = ddb.get_item(TableName="janitor-dev-plans", Key={"pk": {"S": plan_id}}, ConsistentRead=True).get("Item")
if not item:
    sys.exit("plan not found or expired")
print(f"plan {plan_id}: delete queue {item['queue_name']['S']} (status {item['status']['S']}, reason {item.get('reason', {}).get('S', '')!r})")
if item["status"]["S"] != "needs_human":
    sys.exit("only plans in status needs_human can be approved")
if input("Type 'approve' to approve: ").strip() != "approve":
    sys.exit("not approved")
ddb.update_item(
    TableName="janitor-dev-plans", Key={"pk": {"S": plan_id}},
    UpdateExpression="SET #s = :h, expires_at = :t",
    ConditionExpression="#s = :n",
    ExpressionAttributeNames={"#s": "status"},
    ExpressionAttributeValues={":h": {"S": "human_approved"}, ":n": {"S": "needs_human"}, ":t": {"N": str(int(time.time()) + 900)}},
)
print("approved. The agent can now call delete_queue with this plan_id (valid for 15 minutes).")
