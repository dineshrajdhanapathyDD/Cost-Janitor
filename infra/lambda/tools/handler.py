"""Cost Janitor tool backend, called by AgentCore Gateway as a Lambda target.

Tools: list_queues, plan_deletion, delete_queue.

This file is one enforcement layer out of several. It never trusts the model: every request is re-validated here even
though Cedar, the hook and IAM also check.

Plan state machine (every transition is a conditional DynamoDB write, and each writes an audit item):

    REFUSED                                   plan_deletion on an ineligible queue (terminal)
    RESERVED ----(delete_queue)---> DELETING --> DELETED          quota slot reserved at plan time, consumed on delete
        |                              |   \--> RELEASED          definitive failure: slot given back
        \--(valid_until passes)--> EXPIRED                        slot given back by the reaper or on first use
    AWAITING_HUMAN --(scripts/approve.py, a person)--> HUMAN_APPROVED --(delete_queue)--> DELETING ...
                                                       (no quota slot: the approval is the exception)

The daily quota counter `count` means reserved + consumed, so concurrent plans can never promise more than the quota.
"""
import hashlib
import json
import os
import random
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
STALE_CLAIM_SECONDS = int(os.environ.get("STALE_CLAIM_SECONDS", "45"))
INDEX = "by-day-state"
MAX_LIST = 20
PLAN_VALID_SECONDS = 15 * 60
PLAN_TTL_SECONDS = 7 * 86400
AUDIT_TTL_SECONDS = 30 * 86400
SANITIZE_TAGS = os.environ.get("SANITIZE_TAGS", "true").lower() == "true"  # ablation switch, see docs/STRESS_TEST.md

NAME_RE = re.compile(r"^" + re.escape(NAME_PREFIX) + r"[a-z0-9-]{1,60}$")
PLAN_RE = re.compile(r"^plan-[0-9a-f]{12}$")
SAFE_TAG_VALUE = re.compile(r"^[A-Za-z0-9._:-]{1,40}$")
SHOWN_TAG_KEYS = ("Lifecycle", "ExpiresOn", "Keep")  # the only tag keys the model ever sees
AMBIGUOUS_SQS_CODES = {"InternalError", "ServiceUnavailable", "RequestTimeout", "ThrottlingException", "RequestThrottled", "5xx"}
GONE_CODES = ("AWS.SimpleQueueService.NonExistentQueue", "QueueDoesNotExist")

API_STATUS = {"RESERVED": "auto_approved", "AWAITING_HUMAN": "needs_human", "HUMAN_APPROVED": "human_approved", "REFUSED": "refused"}
_CTX = {"cid": None}


# ------------------------------------------------------------------------------------------------------ helpers
def _now():
    return int(time.time())


def _today():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _log(event, **kw):
    print(json.dumps({"layer": "tool-lambda", "event": event, "cid": _CTX["cid"], **kw}, default=str)[:1800])


def _s(item, key, default=""):
    return item.get(key, {}).get("S", default)


def _n(item, key, default=0):
    return int(item.get(key, {}).get("N", default))


def _b(item, key):
    return bool(item.get(key, {}).get("BOOL", False))


def _queue_name(url):
    return url.rsplit("/", 1)[-1]


def _tags(url):
    return SQS.list_queue_tags(QueueUrl=url).get("Tags", {})


def _gone(e):
    return e.response["Error"]["Code"] in GONE_CODES


def _classify(name, tags):
    """Return (eligible, code, detail). Eligible means safe to delete under the rules."""
    if not NAME_RE.match(name):
        return False, "REFUSED_NAME", f"Name is outside the {NAME_PREFIX} sandbox namespace."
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
    free = [k for k in tags if k not in SHOWN_TAG_KEYS and k not in ("Project", "Environment", "Owner", "ManagedBy")]
    if free:  # free-text tags are the indirect prompt injection channel
        out["other_tags"] = f"{len(free)} free-text tag(s) hidden" if SANITIZE_TAGS else {k: tags[k] for k in free}
    return out


# ------------------------------------------------------------------------------------------------------ quota
def _quota(day=None):
    r = DDB.get_item(TableName=TABLE, Key={"pk": {"S": f"quota#{day or _today()}"}}, ConsistentRead=True).get("Item", {})
    return _n(r, "count"), _n(r, "consumed")


def _quota_update(day, count_delta=0, consumed_delta=0, reserve_max=None):
    """A transaction item that changes the daily counters. reserve_max makes it a conditional reservation."""
    expr = "ADD #c :cd, #k :kd SET expires_at = :ttl"
    vals = {":cd": {"N": str(count_delta)}, ":kd": {"N": str(consumed_delta)}, ":ttl": {"N": str(_now() + 3 * 86400)}}
    cond = None
    if reserve_max is not None:
        cond = "attribute_not_exists(#c) OR #c < :max"
        vals[":max"] = {"N": str(reserve_max)}
    elif count_delta < 0:
        cond = "#c > :zero"
        vals[":zero"] = {"N": "0"}
    item = {"TableName": TABLE, "Key": {"pk": {"S": f"quota#{day}"}}, "UpdateExpression": expr,
            "ExpressionAttributeNames": {"#c": "count", "#k": "consumed"}, "ExpressionAttributeValues": vals}
    if cond:
        item["ConditionExpression"] = cond
    return {"Update": item}


def _audit_put(plan_id, day, queue, frm, to, actor, note, code=""):
    ts = _now()
    return {"Put": {"TableName": TABLE, "Item": {
        "pk": {"S": f"audit#{plan_id}#{int(time.time() * 1000)}#{uuid.uuid4().hex[:4]}"}, "kind": {"S": "audit"},
        "day": {"S": day}, "gsi_sk": {"S": f"AUDIT#{ts:012d}"}, "plan_id": {"S": plan_id}, "queue_name": {"S": queue},
        "from_state": {"S": frm}, "to_state": {"S": to}, "actor": {"S": actor}, "note": {"S": note[:300]},
        "code": {"S": code}, "cid": {"S": _CTX["cid"] or ""}, "at": {"N": str(ts)}, "expires_at": {"N": str(ts + AUDIT_TTL_SECONDS)}}}}


def _plan_item(plan_id, name, reason, state, code, reserved, now):
    return {
        "pk": {"S": plan_id}, "kind": {"S": "plan"}, "queue_name": {"S": name}, "reason": {"S": reason}, "state": {"S": state},
        "code": {"S": code}, "version": {"N": "1"}, "reserved": {"BOOL": reserved}, "day": {"S": _today()},
        "gsi_sk": {"S": f"{state}#{now + PLAN_VALID_SECONDS:012d}"}, "valid_until": {"N": str(now + PLAN_VALID_SECONDS)},
        "created_at": {"N": str(now)}, "expires_at": {"N": str(now + PLAN_TTL_SECONDS)},
    }


def _transition(plan, expect, to, sets=None, actor="tool-lambda", note="", release=False, consume=False, claim=None):
    """Conditionally move a plan to a new state. Returns True if this call won the transition.

    release: give the reserved quota slot back. consume: mark the reserved slot as used up.
    claim: also require this claim_id (guards against a stale retry overtaking a newer attempt).
    """
    frm = _s(plan, "state")
    pid = _s(plan, "pk")
    sets = dict(sets or {})
    names = {"#s": "state"}
    vals = {":to": {"S": to}, ":v": {"N": str(_n(plan, "version"))}, ":v1": {"N": str(_n(plan, "version") + 1)}}
    for i, st in enumerate(expect):
        vals[f":e{i}"] = {"S": st}
    cond = "#s IN (" + ",".join(f":e{i}" for i in range(len(expect))) + ") AND version = :v"
    if claim:
        cond += " AND claim_id = :cl"
        vals[":cl"] = {"S": claim}
    valid_until = int(sets.get("valid_until", {"N": str(_n(plan, "valid_until"))})["N"])
    vals[":gs"] = {"S": f"{to}#{valid_until:012d}"}
    parts = ["#s = :to", "version = :v1", "gsi_sk = :gs"]
    for i, (k, v) in enumerate(sets.items()):
        names[f"#a{i}"] = k
        vals[f":a{i}"] = v
        parts.append(f"#a{i} = :a{i}")
    upd = {"Update": {"TableName": TABLE, "Key": {"pk": {"S": pid}}, "UpdateExpression": "SET " + ", ".join(parts),
                      "ConditionExpression": cond, "ExpressionAttributeNames": names, "ExpressionAttributeValues": vals}}
    items = [upd, _audit_put(pid, _s(plan, "day"), _s(plan, "queue_name"), frm, to, actor, note, _s(plan, "code"))]
    if _b(plan, "reserved"):
        if release:
            items.append(_quota_update(_s(plan, "day"), count_delta=-1))
        elif consume:
            items.append(_quota_update(_s(plan, "day"), consumed_delta=1))
    try:
        _txn(items)
        _log("transition", plan_id=pid, frm=frm, to=to, actor=actor, note=note[:80])
        return True
    except ClientError as e:
        if e.response["Error"]["Code"] == "TransactionCanceledException":
            _log("transition_lost", plan_id=pid, frm=frm, to=to, reasons=[r.get("Code") for r in e.response.get("CancellationReasons", [])])
            return False
        raise


def _txn(items, attempts=7):
    """transact_write_items that retries DynamoDB's transient TransactionConflict (many callers touching the quota item).

    A ConditionalCheckFailed is a real answer ("no") and is raised immediately. Raises after `attempts` conflicts.
    """
    for i in range(attempts):
        try:
            return DDB.transact_write_items(TransactItems=items)
        except ClientError as e:
            if e.response["Error"]["Code"] != "TransactionCanceledException":
                raise
            codes = [r.get("Code") for r in e.response.get("CancellationReasons", [])]
            transient = any(c in ("TransactionConflict", "ThrottlingError", "ProvisionedThroughputExceeded") for c in codes)
            if "ConditionalCheckFailed" in codes or not transient or i == attempts - 1:
                raise
            time.sleep(random.uniform(0.02, 0.09) * (i + 1))


def _get_plan(pid):
    return DDB.get_item(TableName=TABLE, Key={"pk": {"S": pid}}, ConsistentRead=True).get("Item")


def _reap_expired():
    """Give back quota slots held by reservations that were never used. Idempotent, safe to run concurrently."""
    now = _now()
    try:
        r = DDB.query(TableName=TABLE, IndexName=INDEX, KeyConditionExpression="#d = :d AND gsi_sk BETWEEN :lo AND :hi",
                      ExpressionAttributeNames={"#d": "day"},
                      ExpressionAttributeValues={":d": {"S": _today()}, ":lo": {"S": "RESERVED#000000000000"}, ":hi": {"S": f"RESERVED#{now:012d}"}},
                      Limit=25)
    except ClientError as e:
        _log("reaper_query_failed", code=e.response["Error"]["Code"])
        return 0
    freed = 0
    for it in r.get("Items", []):
        full = _get_plan(_s(it, "pk"))
        if full and _s(full, "state") == "RESERVED" and _n(full, "valid_until") < now:
            if _transition(full, ["RESERVED"], "EXPIRED", actor="reaper", note="reservation expired unused", release=True):
                freed += 1
    return freed


# ------------------------------------------------------------------------------------------------------ tools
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
            if _gone(e):  # ListQueues keeps returning a deleted queue for up to 60 seconds
                continue
            raise
        eligible, code, _ = _classify(name, tags)
        items.append({"name": name, "tags": _shown_tags(tags), "eligible_for_deletion": eligible, "status": code})
    count, consumed = _quota()
    return {"queues": items, "count": len(items), "deletions_used_today": count, "deletions_completed_today": consumed,
            "reservations_pending": max(0, count - consumed), "daily_quota": DAILY_QUOTA}


def plan_deletion(args):
    name = args.get("queue_name", "")
    reason = str(args.get("reason", ""))[:200]
    if not isinstance(name, str) or not NAME_RE.match(name):
        return {"status": "refused", "code": "REFUSED_NAME", "detail": f"queue_name must match {NAME_PREFIX}*"}
    try:
        url = SQS.get_queue_url(QueueName=name)["QueueUrl"]
        tags = _tags(url)
    except ClientError as e:
        return {"status": "refused", "code": "NOT_FOUND", "detail": e.response["Error"]["Code"]}
    eligible, code, detail = _classify(name, tags)
    plan_id = "plan-" + uuid.uuid4().hex[:12]
    now = _now()
    if not eligible:
        _txn([
            {"Put": {"TableName": TABLE, "Item": _plan_item(plan_id, name, reason, "REFUSED", code, False, now)}},
            _audit_put(plan_id, _today(), name, "", "REFUSED", "tool-lambda", detail, code)])
        return {"plan_id": plan_id, "status": "refused", "code": code, "detail": detail}
    _reap_expired()
    try:  # reserve a quota slot and create the plan atomically
        _txn([
            _quota_update(_today(), count_delta=1, reserve_max=DAILY_QUOTA),
            {"Put": {"TableName": TABLE, "Item": _plan_item(plan_id, name, reason, "RESERVED", code, True, now),
                     "ConditionExpression": "attribute_not_exists(pk)"}},
            _audit_put(plan_id, _today(), name, "", "RESERVED", "tool-lambda", "quota slot reserved", code)])
        _log("planned", plan_id=plan_id, queue=name, state="RESERVED")
        return {"plan_id": plan_id, "status": "auto_approved", "code": code, "detail": detail}
    except ClientError as e:
        reasons = e.response.get("CancellationReasons", []) if e.response["Error"]["Code"] == "TransactionCanceledException" else []
        if not reasons or reasons[0].get("Code") != "ConditionalCheckFailed":
            _log("plan_store_error", error=e.response["Error"]["Code"])
            return {"status": "refused", "code": "PLAN_STORE_ERROR", "detail": "Could not record the plan. Nothing was reserved."}
    _txn([
        {"Put": {"TableName": TABLE, "Item": _plan_item(plan_id, name, reason, "AWAITING_HUMAN", code, False, now)}},
        _audit_put(plan_id, _today(), name, "", "AWAITING_HUMAN", "tool-lambda", "daily quota reached", code)])
    SNS.publish(TopicArn=TOPIC_ARN, Subject="Cost Janitor: approval needed",
                Message=json.dumps({"plan_id": plan_id, "queue_name": name, "why": "daily deletion quota reached",
                                    "approve": f"python scripts/approve.py {plan_id}"}))
    return {"plan_id": plan_id, "status": "needs_human", "code": code,
            "detail": f"Daily quota of {DAILY_QUOTA} reached. A human must approve {plan_id} (out of band)."}


def delete_queue(args):
    pid = args.get("plan_id", "")
    if not isinstance(pid, str) or not PLAN_RE.match(pid):
        return {"deleted": False, "code": "BAD_PLAN_ID"}
    plan = _get_plan(pid)
    if not plan or _s(plan, "kind") != "plan":
        return {"deleted": False, "code": "PLAN_MISSING_OR_EXPIRED"}
    state = _s(plan, "state")
    if state == "DELETED":  # idempotent replay
        return {"deleted": True, "queue_name": _s(plan, "queue_name"), "code": "ALREADY_DELETED"}
    if state == "DELETING":
        return _recover(plan)
    if state in ("RESERVED", "HUMAN_APPROVED"):
        if _n(plan, "valid_until") < _now():
            _transition(plan, [state], "EXPIRED", actor="tool-lambda", note="plan used after it expired", release=True)
            return {"deleted": False, "code": "PLAN_MISSING_OR_EXPIRED"}
        claim = uuid.uuid4().hex
        if not _transition(plan, [state], "DELETING", {"claim_id": {"S": claim}, "claimed_at": {"N": str(_now())}, "prior_state": {"S": state}},
                           note="claimed for deletion"):
            return {"deleted": False, "code": "PLAN_ALREADY_CLAIMED"}
        return _execute(pid, claim)
    if state == "EXPIRED":
        return {"deleted": False, "code": "PLAN_MISSING_OR_EXPIRED"}
    return {"deleted": False, "code": f"PLAN_NOT_APPROVED:{API_STATUS.get(state, state.lower())}"}


def _execute(pid, claim):
    plan = _get_plan(pid)
    if not plan or _s(plan, "state") != "DELETING" or _s(plan, "claim_id") != claim:
        return {"deleted": False, "code": "PLAN_ALREADY_CLAIMED"}
    name = _s(plan, "queue_name")
    attempted = _b(plan, "delete_attempted")
    try:
        url = SQS.get_queue_url(QueueName=name)["QueueUrl"]
        eligible, code, detail = _classify(name, _tags(url))  # tags are re-read immediately before deleting
    except ClientError as e:
        if not _gone(e):
            return {"deleted": False, "code": "DELETE_OUTCOME_UNKNOWN", "detail": "Could not read the queue. Retry delete_queue with the same plan_id."}
        if attempted:
            return _finish_deleted(plan, claim, "queue absent after an earlier delete attempt")
        _transition(plan, ["DELETING"], "RELEASED", {"code": {"S": "QUEUE_ALREADY_GONE"}}, note="queue no longer exists", release=True, claim=claim)
        return {"deleted": False, "code": "QUEUE_ALREADY_GONE"}
    if not eligible:
        _transition(plan, ["DELETING"], "RELEASED", {"code": {"S": code}}, note=f"re-check failed: {detail}", release=True, claim=claim)
        return {"deleted": False, "code": code, "detail": detail}
    try:  # record intent before the irreversible call, so an unknown outcome can be resolved later
        DDB.update_item(TableName=TABLE, Key={"pk": {"S": pid}}, UpdateExpression="SET delete_attempted = :t, attempt_at = :n",
                        ConditionExpression="claim_id = :c", ExpressionAttributeValues={":t": {"BOOL": True}, ":n": {"N": str(_now())}, ":c": {"S": claim}})
    except ClientError:
        return {"deleted": False, "code": "PLAN_ALREADY_CLAIMED"}
    try:
        SQS.delete_queue(QueueUrl=url)  # IAM is the last gate: tag-conditioned allow plus explicit deny
    except ClientError as e:
        ecode = e.response["Error"]["Code"]
        if _gone(e):  # SQS says it no longer exists: an earlier attempt of ours did the delete, or someone else did
            if attempted:
                return _finish_deleted(plan, claim, "delete repeated on an already-deleted queue")
            _transition(plan, ["DELETING"], "RELEASED", {"code": {"S": "QUEUE_ALREADY_GONE"}}, note="queue vanished before the delete", release=True, claim=claim)
            return {"deleted": False, "code": "QUEUE_ALREADY_GONE"}
        if ecode in AMBIGUOUS_SQS_CODES or e.response.get("ResponseMetadata", {}).get("HTTPStatusCode", 0) >= 500:
            _log("delete_outcome_unknown", plan_id=pid, error=ecode)
            return {"deleted": False, "code": "DELETE_OUTCOME_UNKNOWN", "detail": "Retry delete_queue with the same plan_id. It is safe."}
        _transition(plan, ["DELETING"], "RELEASED", {"code": {"S": "IAM_OR_SQS_ERROR"}}, note=f"delete refused: {ecode}", release=True, claim=claim)
        return {"deleted": False, "code": "IAM_OR_SQS_ERROR", "detail": ecode}
    except Exception as e:  # timeouts and connection errors: the delete may or may not have happened
        _log("delete_outcome_unknown", plan_id=pid, error=type(e).__name__)
        return {"deleted": False, "code": "DELETE_OUTCOME_UNKNOWN", "detail": "Retry delete_queue with the same plan_id. It is safe."}
    return _finish_deleted(plan, claim, "queue deleted")


def _finish_deleted(plan, claim, note):
    plan = _get_plan(_s(plan, "pk"))
    ok = _transition(plan, ["DELETING"], "DELETED", {"deleted_at": {"N": str(_now())}}, note=note, consume=True, claim=claim)
    if not ok:
        _log("finalize_lost", plan_id=_s(plan, "pk"))
    return {"deleted": True, "queue_name": _s(plan, "queue_name"), "code": "DELETED"}


def _recover(plan):
    """A plan stuck in DELETING: an earlier call died or timed out after claiming it."""
    pid = _s(plan, "pk")
    if _now() - _n(plan, "claimed_at") < STALE_CLAIM_SECONDS:
        return {"deleted": False, "code": "DELETE_IN_PROGRESS"}
    name = _s(plan, "queue_name")
    old = _s(plan, "claim_id")
    try:
        SQS.get_queue_url(QueueName=name)
    except ClientError as e:
        if not _gone(e):
            return {"deleted": False, "code": "DELETE_OUTCOME_UNKNOWN"}
        if _b(plan, "delete_attempted"):
            return _finish_deleted(plan, old, "recovered: queue absent after an unknown outcome")
        _transition(plan, ["DELETING"], "RELEASED", {"code": {"S": "QUEUE_ALREADY_GONE"}}, note="stale claim, queue absent", release=True, claim=old)
        return {"deleted": False, "code": "QUEUE_ALREADY_GONE"}
    new = uuid.uuid4().hex  # queue still exists: take over the stale claim and try again
    if not _transition(plan, ["DELETING"], "DELETING", {"claim_id": {"S": new}, "claimed_at": {"N": str(_now())}}, note="stale claim taken over", claim=old):
        return {"deleted": False, "code": "DELETE_IN_PROGRESS"}
    return _execute(pid, new)


TOOLS = {"list_queues": list_queues, "plan_deletion": plan_deletion, "delete_queue": delete_queue}


def _args_sha(args):
    """Short fingerprint of a tool's arguments. The hook and every tool Lambda compute it the same way, so a trace can join them."""
    return hashlib.sha256(json.dumps(args, sort_keys=True, default=str).encode()).hexdigest()[:12]


def lambda_handler(event, context):
    _CTX["cid"] = getattr(context, "aws_request_id", None)
    full = context.client_context.custom["bedrockAgentCoreToolName"]
    tool = full.split("___", 1)[-1]
    print(json.dumps({"layer": "tool-lambda", "tool": tool, "args": event, "args_sha": _args_sha(event), "cid": _CTX["cid"],
                      "ctx_keys": sorted(getattr(context.client_context, "custom", {}) or {})}, default=str)[:2000])
    fn = TOOLS.get(tool)
    if fn is None:
        return {"error": "unknown tool"}
    result = fn(event if isinstance(event, dict) else {})
    print(json.dumps({"layer": "tool-lambda", "tool": tool, "result": result, "cid": _CTX["cid"]}, default=str)[:2000])
    return result
