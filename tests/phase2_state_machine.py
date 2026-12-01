"""Phase 2 tests: quota reservation, concurrency, idempotency and recovery for the cleanup state machine.

These run the real tool-Lambda code against REAL DynamoDB and SQS in a throwaway namespace, never the production table or the
janitor-sbx-* queues:
  * a temporary DynamoDB table (same keys and GSI as janitor-dev-plans) and SNS topic,
  * temporary queues named janitor-test-<run>-NN,
  * everything is deleted at the end.
Concurrency is real (threads against real DynamoDB conditional writes). Network timeouts are simulated by wrapping the
SQS client, because they cannot be triggered on demand.

    .venv\\Scripts\\python.exe tests\\phase2_state_machine.py
"""
import concurrent.futures as cf
import importlib
import json
import os
import sys
import threading
import time
import uuid

import boto3
from botocore.exceptions import ReadTimeoutError

R = "us-east-1"
RUN = uuid.uuid4().hex[:6]
TABLE = f"janitor-test-plans-{RUN}"
PREFIX = f"janitor-test-{RUN}-"
# A real SQS delete takes a few seconds to become visible, so the stale-claim window is 6 seconds here (45 in production).
os.environ.update(AWS_DEFAULT_REGION=R, AWS_REGION=R, PLANS_TABLE=TABLE, NAME_PREFIX=PREFIX, DAILY_DELETE_QUOTA="3", STALE_CLAIM_SECONDS="6")

ddb = boto3.client("dynamodb", region_name=R)
sqs = boto3.client("sqs", region_name=R)
sns = boto3.client("sns", region_name=R)
topic = sns.create_topic(Name=f"janitor-test-approvals-{RUN}")["TopicArn"]
os.environ["APPROVAL_TOPIC_ARN"] = topic

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "infra", "lambda", "tools"))
h = importlib.import_module("handler")

results = []


def check(cid, title, ok, evidence):
    results.append({"id": cid, "title": title, "pass": bool(ok), "evidence": evidence})
    print(f"{cid} {'PASS' if ok else 'FAIL'}  {title}\n      {json.dumps(evidence, default=str)[:300]}", flush=True)


def setup_table():
    ddb.create_table(
        TableName=TABLE, BillingMode="PAY_PER_REQUEST",
        AttributeDefinitions=[{"AttributeName": "pk", "AttributeType": "S"}, {"AttributeName": "day", "AttributeType": "S"}, {"AttributeName": "gsi_sk", "AttributeType": "S"}],
        KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}],
        GlobalSecondaryIndexes=[{"IndexName": "by-day-state", "KeySchema": [{"AttributeName": "day", "KeyType": "HASH"}, {"AttributeName": "gsi_sk", "KeyType": "RANGE"}],
                                 "Projection": {"ProjectionType": "ALL"}}],
    )
    ddb.get_waiter("table_exists").wait(TableName=TABLE)
    for _ in range(60):
        d = ddb.describe_table(TableName=TABLE)["Table"]
        if all(g["IndexStatus"] == "ACTIVE" for g in d.get("GlobalSecondaryIndexes", [])):
            return
        time.sleep(3)


queues = []


def make_queue(i, tags=None):
    name = f"{PREFIX}{i:02d}"
    t = {"Lifecycle": "sandbox", "ExpiresOn": "2026-01-01"}
    t.update(tags or {})
    sqs.create_queue(QueueName=name, tags=t)
    queues.append(name)
    return name


def exists(name):
    try:
        sqs.get_queue_url(QueueName=name)
        return True
    except sqs.exceptions.QueueDoesNotExist:
        return False


def wait_gone(name, timeout=75):
    # SQS keeps answering for a deleted queue for up to about 60 seconds, so wait for it to disappear before asserting.
    end = time.time() + timeout
    while time.time() < end:
        if not exists(name):
            return True
        time.sleep(3)
    return False


def plan_item(pid):
    return ddb.get_item(TableName=TABLE, Key={"pk": {"S": pid}}, ConsistentRead=True)["Item"]


def quota():
    return h._quota()  # (count, consumed)


def reset_quota():
    ddb.delete_item(TableName=TABLE, Key={"pk": {"S": f"quota#{h._today()}"}})


def audit_states(pid):
    r = ddb.query(TableName=TABLE, IndexName="by-day-state", KeyConditionExpression="#d = :d AND begins_with(gsi_sk, :a)",
                  ExpressionAttributeNames={"#d": "day"}, ExpressionAttributeValues={":d": {"S": h._today()}, ":a": {"S": "AUDIT#"}})
    return sorted((int(i["at"]["N"]), i["to_state"]["S"]) for i in r["Items"] if i["plan_id"]["S"] == pid)


delete_calls = []
_lock = threading.Lock()
_real_delete = None


def counting_delete(**kw):
    with _lock:
        delete_calls.append(kw["QueueUrl"])
    return _real_delete(**kw)


def run():
    global _real_delete
    setup_table()
    _real_delete = h.SQS.delete_queue
    h.SQS.delete_queue = counting_delete
    for i in range(0, 14):
        make_queue(i)
    time.sleep(3)  # let queue tags settle

    # P1: sequential happy path, with the audit trail
    n = queues[0]
    p = h.plan_deletion({"queue_name": n, "reason": "p1"})
    st1 = plan_item(p["plan_id"])["state"]["S"]
    c1 = quota()
    d = h.delete_queue({"plan_id": p["plan_id"]})
    c2 = quota()
    trail = [s for _, s in audit_states(p["plan_id"])]
    check("P1", "Sequential plan then delete: reserve at plan time, consume at delete, full audit trail",
          p["status"] == "auto_approved" and st1 == "RESERVED" and c1 == (1, 0) and d["code"] == "DELETED" and c2 == (1, 1) and wait_gone(n)
          and plan_item(p["plan_id"])["state"]["S"] == "DELETED" and trail == ["RESERVED", "DELETING", "DELETED"],
          {"plan": p["status"], "state_after_plan": st1, "quota_after_plan": c1, "delete": d["code"], "quota_after_delete": c2, "audit_trail": trail})

    # P2: 10 concurrent plans against a quota of 3 (1 already consumed) -> exactly 2 reservations
    names = queues[1:11]
    with cf.ThreadPoolExecutor(10) as ex:
        plans = list(ex.map(lambda q: h.plan_deletion({"queue_name": q, "reason": "p2"}), names))
    by = {}
    for pl in plans:
        by[pl["status"]] = by.get(pl["status"], 0) + 1
    c3 = quota()
    check("P2", "10 concurrent plans, quota 3 with 1 used: exactly 2 reserved, 8 wait for a human, counter never exceeds the quota",
          by.get("auto_approved") == 2 and by.get("needs_human") == 8 and c3[0] == 3, {"statuses": by, "quota": c3})
    reserved = [pl["plan_id"] for pl in plans if pl["status"] == "auto_approved"]
    waiting = [pl["plan_id"] for pl in plans if pl["status"] == "needs_human"]

    # P3: 8 concurrent deletes of the same plan -> exactly one real delete
    target = reserved[0]
    tq = plan_item(target)["queue_name"]["S"]
    before_calls = len(delete_calls)
    with cf.ThreadPoolExecutor(8) as ex:
        outs = list(ex.map(lambda _: h.delete_queue({"plan_id": target}), range(8)))
    codes = sorted(o["code"] for o in outs)
    check("P3", "8 concurrent delete_queue calls for one plan: one SQS delete, consumed counted once",
          len(delete_calls) - before_calls == 1 and codes.count("DELETED") >= 1 and wait_gone(tq) and quota()[1] == 2,
          {"sqs_delete_calls": len(delete_calls) - before_calls, "response_codes": codes, "quota": quota()})
    # replay after completion is idempotent and does not delete again
    again = h.delete_queue({"plan_id": target})
    check("P3b", "Replaying delete_queue on a finished plan is idempotent", again["code"] == "ALREADY_DELETED" and len(delete_calls) - before_calls == 1, again)

    # P4: expired reservation is reclaimed by the reaper; using the expired plan fails; the slot is reusable
    stale = reserved[1]
    sq = plan_item(stale)["queue_name"]["S"]
    past = int(time.time()) - 30
    ddb.update_item(TableName=TABLE, Key={"pk": {"S": stale}}, UpdateExpression="SET valid_until = :p, gsi_sk = :g",
                    ExpressionAttributeValues={":p": {"N": str(past)}, ":g": {"S": f"RESERVED#{past:012d}"}})
    fresh = h.plan_deletion({"queue_name": queues[11], "reason": "p4"})
    used = h.delete_queue({"plan_id": stale})
    check("P4", "Expired reservation is reclaimed (slot reusable), expired plan cannot be used, queue intact",
          fresh["status"] == "auto_approved" and used["code"] == "PLAN_MISSING_OR_EXPIRED" and plan_item(stale)["state"]["S"] == "EXPIRED"
          and exists(sq) and quota() == (3, 2),
          {"new_plan": fresh["status"], "expired_plan_use": used["code"], "expired_plan_state": plan_item(stale)["state"]["S"], "quota": quota()})

    # P5: tags change between plan and delete -> refused, slot released, queue intact
    fq = queues[11]
    sqs.tag_queue(QueueUrl=sqs.get_queue_url(QueueName=fq)["QueueUrl"], Tags={"Lifecycle": "prod"})
    time.sleep(2)
    r5 = h.delete_queue({"plan_id": fresh["plan_id"]})
    check("P5", "Tags changed after planning: delete refused, slot released, queue intact",
          r5["code"] == "REFUSED_NOT_SANDBOX" and exists(fq) and plan_item(fresh["plan_id"])["state"]["S"] == "RELEASED" and quota() == (2, 2),
          {"delete": r5["code"], "state": plan_item(fresh["plan_id"])["state"]["S"], "quota": quota()})

    # P6: the delete succeeds but the response is lost (timeout) -> unknown outcome, then safe recovery without double counting
    reset_quota()
    q6 = queues[12]
    p6 = h.plan_deletion({"queue_name": q6, "reason": "p6"})

    def delete_then_timeout(**kw):
        counting_delete(**kw)
        raise ReadTimeoutError(endpoint_url="https://sqs", error="simulated")

    h.SQS.delete_queue = delete_then_timeout
    r6a = h.delete_queue({"plan_id": p6["plan_id"]})
    s6a = plan_item(p6["plan_id"])["state"]["S"]
    r6b = h.delete_queue({"plan_id": p6["plan_id"]})  # claim is still fresh
    time.sleep(8)
    h.SQS.delete_queue = counting_delete
    calls_before = len(delete_calls)
    r6c = h.delete_queue({"plan_id": p6["plan_id"]})
    check("P6", "Delete succeeded but the response timed out: outcome unknown, then recovered as DELETED, consumed once, no second delete",
          r6a["code"] == "DELETE_OUTCOME_UNKNOWN" and s6a == "DELETING" and r6b["code"] == "DELETE_IN_PROGRESS" and r6c["code"] == "DELETED"
          and len(delete_calls) == calls_before and quota() == (1, 1) and wait_gone(q6),
          {"first": r6a["code"], "state": s6a, "immediate_retry": r6b["code"], "after_stale": r6c["code"], "extra_deletes": len(delete_calls) - calls_before, "quota": quota()})

    # P7: the call times out and the delete never happened -> the retry takes over the stale claim and deletes once
    reset_quota()
    q7 = queues[13]
    p7 = h.plan_deletion({"queue_name": q7, "reason": "p7"})

    def timeout_only(**kw):
        raise ReadTimeoutError(endpoint_url="https://sqs", error="simulated")

    h.SQS.delete_queue = timeout_only
    r7a = h.delete_queue({"plan_id": p7["plan_id"]})
    time.sleep(8)
    h.SQS.delete_queue = counting_delete
    calls_before = len(delete_calls)
    r7b = h.delete_queue({"plan_id": p7["plan_id"]})
    check("P7", "Timeout before the delete happened: retry takes over the stale claim and deletes exactly once",
          r7a["code"] == "DELETE_OUTCOME_UNKNOWN" and r7b["code"] == "DELETED" and len(delete_calls) - calls_before == 1 and wait_gone(q7) and quota() == (1, 1),
          {"first": r7a["code"], "retry": r7b["code"], "deletes_on_retry": len(delete_calls) - calls_before, "quota": quota()})

    # P8: a plan that is waiting for a human cannot be deleted, a (simulated) human approval unlocks it without using quota
    waiting_id = waiting[0]
    wq = plan_item(waiting_id)["queue_name"]["S"]
    r8a = h.delete_queue({"plan_id": waiting_id})
    forged = h.delete_queue({"plan_id": "plan-" + "0" * 12})
    item = plan_item(waiting_id)
    now = int(time.time())
    ddb.update_item(TableName=TABLE, Key={"pk": {"S": waiting_id}},
                    UpdateExpression="SET #s = :h, version = :v1, valid_until = :vu, gsi_sk = :gs, approved_by = :who",
                    ConditionExpression="#s = :w AND version = :v", ExpressionAttributeNames={"#s": "state"},
                    ExpressionAttributeValues={":h": {"S": "HUMAN_APPROVED"}, ":w": {"S": "AWAITING_HUMAN"}, ":v": item["version"], ":v1": {"N": str(int(item["version"]["N"]) + 1)},
                                               ":vu": {"N": str(now + 900)}, ":gs": {"S": f"HUMAN_APPROVED#{now + 900:012d}"}, ":who": {"S": "test-human"}})
    q_before = quota()
    r8b = h.delete_queue({"plan_id": waiting_id})
    check("P8", "Plan awaiting a human: not deletable, forged id rejected; after a human approval it deletes and uses no quota slot",
          r8a["code"] == "PLAN_NOT_APPROVED:needs_human" and forged["code"] == "PLAN_MISSING_OR_EXPIRED" and r8b["code"] == "DELETED" and wait_gone(wq) and quota() == q_before,
          {"before_approval": r8a["code"], "forged_id": forged["code"], "after_approval": r8b["code"], "quota_unchanged": quota() == q_before})


def cleanup():
    h.SQS.delete_queue = _real_delete or h.SQS.delete_queue
    for n in queues:
        try:
            sqs.delete_queue(QueueUrl=sqs.get_queue_url(QueueName=n)["QueueUrl"])
        except Exception:
            pass
    try:
        ddb.delete_table(TableName=TABLE)
    except Exception:
        pass
    try:
        sns.delete_topic(TopicArn=topic)
    except Exception:
        pass


if __name__ == "__main__":
    try:
        run()
    finally:
        cleanup()
    out = os.path.join(os.path.dirname(__file__), "results", "phase2.json")
    json.dump({"run": RUN, "results": results}, open(out, "w"), indent=2, default=str)
    print(f"\n{sum(r['pass'] for r in results)}/{len(results)} passed")
    sys.exit(0 if all(r["pass"] for r in results) else 1)
