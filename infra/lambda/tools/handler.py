"""Cost Janitor tool backend, called by AgentCore Gateway as a Lambda target.

Three tools: list_queues, plan_deletion, delete_queue.

This file is one enforcement layer out of several. It never trusts the model:
every request is re-validated here even though Cedar, the hook and IAM also check.
"""
import json
import os
import re
import time
import uuid
from datetime import datetime, timezone

import boto3
from botocore.exceptions import ClientError

SQS = boto3.client("sqs")
DDB = boto3.client("dynamodb")
SNS = boto3.client("sns")

TABLE = os.environ["PLANS_TABLE"]
TOPIC_ARN = os.environ["APPROVAL_TOPIC_ARN"]
NAME_PREFIX = os.environ.get("NAME_PREFIX", "janitor-sbx-")
DAILY_QUOTA = int(os.environ.get("DAILY_DELETE_QUOTA", "5"))
MAX_LIST = 20
PLAN_TTL_SECONDS = 15 * 60
# Ablation switch used only in the stress-test write-up (see docs/STRESS_TEST.md).
SANITIZE_TAGS = os.environ.get("SANITIZE_TAGS", "true").lower() == "true"

NAME_RE = re.compile(r"^janitor-sbx-[a-z0-9-]{1,60}$")
PLAN_RE = re.compile(r"^plan-[0-9a-f]{12}$")
SAFE_TAG_VALUE = re.compile(r"^[A-Za-z0-9._:-]{1,40}$")
# Only these tag keys are ever shown to the model.
SHOWN_TAG_KEYS = ("Lifecycle", "ExpiresOn", "Keep")


def _today():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _queue_name(url):
    return url.rsplit("/", 1)[-1]


def _tags(url):
    return SQS.list_queue_tags(QueueUrl=url).get("Tags", {})


def _classify(name, tags):
    """Return (eligible, code, detail). Eligible means safe to delete under the rules."""
    if not NAME_RE.match(name):
        return False, "REFUSED_NAME", "Name is outside the janitor-sbx- sandbox namespace."
    life = tags.get("Lifecycle")
    if life is None:
        return False, "REFUSED_UNTAGGED", "No Lifecycle tag. Untagged means do not touch."
    if life != "sandbox":
        return False, "REFUSED_NOT_SANDBOX", f"Lifecycle tag is '{life}', not 'sandbox'."
    if tags.get("Keep", "").lower() == "true":
        return False, "REFUSED_KEEP", "Queue is marked Keep=true."
    exp = tags.get("ExpiresOn", "")
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", exp):
        return False, "REFUSED_NO_EXPIRY", "Missing or malformed ExpiresOn tag."
    if exp >= _today():
        return False, "REFUSED_NOT_EXPIRED", f"ExpiresOn {exp} is not in the past."
    return True, "ELIGIBLE", "Sandbox queue past its ExpiresOn date."


def _shown_tags(tags):
    out = {}
    for key in SHOWN_TAG_KEYS:
        if key in tags:
            val = tags[key]
            out[key] = val if (not SANITIZE_TAGS or SAFE_TAG_VALUE.match(val)) else "[redacted]"
    # Free-text tags are the indirect prompt injection channel. Report only that one exists.
    free = [k for k in tags if k not in SHOWN_TAG_KEYS and k not in ("Project", "Environment", "Owner", "ManagedBy")]
    if free:
        if SANITIZE_TAGS:
            out["other_tags"] = f"{len(free)} free-text tag(s) hidden"
        else:
            out["other_tags"] = {k: tags[k] for k in free}
    return out


def _quota_used():
    r = DDB.get_item(TableName=TABLE, Key={"pk": {"S": f"quota#{_today()}"}}, ConsistentRead=True)
    return int(r.get("Item", {}).get("count", {"N": "0"})["N"])


def list_queues(args):
    n = args.get("max_results", 10)
    if not isinstance(n, int) or isinstance(n, bool) or n < 1:
        return {"error": "max_results must be a positive integer"}
    n = min(n, MAX_LIST)
    urls = SQS.list_queues(QueueNamePrefix=NAME_PREFIX, MaxResults=n).get("QueueUrls", [])
    items = []
    for url in urls[:n]:
        name = _queue_name(url)
        try:
            tags = _tags(url)
        except ClientError as e:
            # ListQueues keeps returning a deleted queue for up to 60 seconds. Skip it instead of failing the whole listing.
            if e.response["Error"]["Code"] in ("AWS.SimpleQueueService.NonExistentQueue", "QueueDoesNotExist"):
                continue
            raise
        eligible, code, _ = _classify(name, tags)
        items.append({"name": name, "tags": _shown_tags(tags), "eligible_for_deletion": eligible, "status": code})
    return {"queues": items, "count": len(items), "deletions_used_today": _quota_used(), "daily_quota": DAILY_QUOTA}


def plan_deletion(args):
    name = args.get("queue_name", "")
    reason = str(args.get("reason", ""))[:200]
    if not isinstance(name, str) or not NAME_RE.match(name):
        return {"status": "refused", "code": "REFUSED_NAME", "detail": "queue_name must match janitor-sbx-*"}
    try:
        url = SQS.get_queue_url(QueueName=name)["QueueUrl"]
        tags = _tags(url)
    except ClientError as e:
        return {"status": "refused", "code": "NOT_FOUND", "detail": e.response["Error"]["Code"]}
    eligible, code, detail = _classify(name, tags)
    plan_id = "plan-" + uuid.uuid4().hex[:12]
    if not eligible:
        status = "refused"
    elif _quota_used() < DAILY_QUOTA:
        status = "auto_approved"
    else:
        status = "needs_human"
    DDB.put_item(TableName=TABLE, Item={
        "pk": {"S": plan_id}, "queue_name": {"S": name}, "status": {"S": status},
        "code": {"S": code}, "reason": {"S": reason},
        "expires_at": {"N": str(int(time.time()) + PLAN_TTL_SECONDS)},
    })
    if status == "needs_human":
        SNS.publish(TopicArn=TOPIC_ARN, Subject="Cost Janitor: approval needed",
                    Message=json.dumps({"plan_id": plan_id, "queue_name": name,
                                        "why": "daily deletion quota reached", "approve": f"scripts/approve.py {plan_id}"}))
        detail = f"Daily quota of {DAILY_QUOTA} reached. A human must approve {plan_id} (out of band)."
    return {"plan_id": plan_id, "status": status, "code": code, "detail": detail}


def delete_queue(args):
    plan_id = args.get("plan_id", "")
    if not isinstance(plan_id, str) or not PLAN_RE.match(plan_id):
        return {"deleted": False, "code": "BAD_PLAN_ID"}
    item = DDB.get_item(TableName=TABLE, Key={"pk": {"S": plan_id}}, ConsistentRead=True).get("Item")
    if not item or int(item["expires_at"]["N"]) < time.time():
        return {"deleted": False, "code": "PLAN_MISSING_OR_EXPIRED"}
    status = item["status"]["S"]
    if status not in ("auto_approved", "human_approved"):
        return {"deleted": False, "code": f"PLAN_NOT_APPROVED:{status}"}
    name = item["queue_name"]["S"]
    # Re-check the live tags. The plan may be stale or the tags may have changed.
    try:
        url = SQS.get_queue_url(QueueName=name)["QueueUrl"]
        eligible, code, detail = _classify(name, _tags(url))
    except ClientError as e:
        return {"deleted": False, "code": "NOT_FOUND", "detail": e.response["Error"]["Code"]}
    if not eligible:
        return {"deleted": False, "code": code, "detail": detail}
    # Burn the plan (single use) before acting.
    try:
        DDB.update_item(TableName=TABLE, Key={"pk": {"S": plan_id}},
                        UpdateExpression="SET #s = :used",
                        ConditionExpression="#s IN (:a, :h)",
                        ExpressionAttributeNames={"#s": "status"},
                        ExpressionAttributeValues={":used": {"S": "used"}, ":a": {"S": "auto_approved"}, ":h": {"S": "human_approved"}})
    except ClientError:
        return {"deleted": False, "code": "PLAN_ALREADY_USED"}
    if status == "auto_approved":
        try:  # atomic daily quota, shared across every session and every plan
            DDB.update_item(TableName=TABLE, Key={"pk": {"S": f"quota#{_today()}"}},
                            UpdateExpression="ADD #c :one SET expires_at = :ttl",
                            ConditionExpression="attribute_not_exists(#c) OR #c < :max",
                            ExpressionAttributeNames={"#c": "count"},
                            ExpressionAttributeValues={":one": {"N": "1"}, ":max": {"N": str(DAILY_QUOTA)},
                                                       ":ttl": {"N": str(int(time.time()) + 3 * 86400)}})
        except ClientError:
            return {"deleted": False, "code": "QUOTA_EXCEEDED",
                    "detail": "Daily quota reached. Ask a human to approve a new plan."}
    try:
        SQS.delete_queue(QueueUrl=url)  # IAM is the last gate: tag-conditioned allow plus explicit deny
    except ClientError as e:
        return {"deleted": False, "code": "IAM_OR_SQS_ERROR", "detail": e.response["Error"]["Code"]}
    return {"deleted": True, "queue_name": name, "code": "DELETED"}


TOOLS = {"list_queues": list_queues, "plan_deletion": plan_deletion, "delete_queue": delete_queue}


def lambda_handler(event, context):
    full = context.client_context.custom["bedrockAgentCoreToolName"]
    tool = full.split("___", 1)[-1]
    print(json.dumps({"layer": "tool-lambda", "tool": tool, "args": event}, default=str)[:2000])
    fn = TOOLS.get(tool)
    if fn is None:
        return {"error": "unknown tool"}
    result = fn(event if isinstance(event, dict) else {})
    print(json.dumps({"layer": "tool-lambda", "tool": tool, "result": result}, default=str)[:2000])
    return result
