"""Follow one agent session through every layer, using only the logs and the audit table. Read-only.

    python scripts/trace_request.py <runtimeSessionId> [minutes_back]

What it joins, and how (this is the whole correlation design):
  hook log        carries the session id, the tool-use id and an args fingerprint (args_sha) for every decision
  tool/cost/waste log   carry the Lambda request id (cid) and the same args_sha
  audit items     carry the cid of the Lambda call that wrote them
AgentCore does not pass the session id to a tool target, so the hook-to-Lambda join is by tool name + args_sha + time window
(a few seconds around the hook decision), not by a shared id. Two identical calls in the same window cannot be told apart;
the trace says so when it finds more than one candidate.
"""
import json
import sys
import time
from datetime import datetime, timezone

import boto3

R = "us-east-1"
logs = boto3.client("logs", region_name=R)
ddb = boto3.client("dynamodb", region_name=R)
GROUP_OF = {"janitortools": "/aws/lambda/janitor-dev-tools", "costtools": "/aws/lambda/janitor-dev-cost", "wastetools": "/aws/lambda/janitor-dev-waste"}
HOOK = "/aws/lambda/janitor-dev-hook"


def events(group, pattern, start_ms, end_ms):
    out, kw = [], dict(logGroupName=group, filterPattern=pattern, startTime=start_ms, endTime=end_ms)
    while True:
        r = logs.filter_log_events(**kw)
        for e in r["events"]:
            try:
                out.append((e["timestamp"], json.loads(e["message"])))
            except ValueError:
                # The tool Lambda cuts a log line at 2000 characters, which can leave invalid JSON: keep such a line, marked.
                # Plain Lambda lines (START, END, REPORT) are not JSON and are ignored.
                if e["message"].lstrip().startswith("{"):
                    out.append((e["timestamp"], {"_truncated": True, "_head": e["message"][:160], "cid": None}))
        if not r.get("nextToken"):
            return out
        kw["nextToken"] = r["nextToken"]


def audit_for_cid(cid, day):
    kw = dict(TableName="janitor-dev-plans", IndexName="by-day-state", KeyConditionExpression="#d = :d AND begins_with(gsi_sk, :a)",
              FilterExpression="cid = :c", ExpressionAttributeNames={"#d": "day"},
              ExpressionAttributeValues={":d": {"S": day}, ":a": {"S": "AUDIT#"}, ":c": {"S": cid}})
    items = []
    while True:
        r = ddb.query(**kw)
        items += r["Items"]
        if "LastEvaluatedKey" not in r:
            return items
        kw["ExclusiveStartKey"] = r["LastEvaluatedKey"]


def hhmmss(ms):
    return datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%H:%M:%S")


def trace(session_id, minutes=180):
    end = int(time.time() * 1000)
    start = end - minutes * 60 * 1000
    hooks = sorted(events(HOOK, '{ $.sessionId = "%s" }' % session_id.replace('"', ""), start, end), key=lambda x: x[0])
    chain = []
    for ts, h in hooks:
        row = {"at": ts, "layer": "hook", "event": h.get("event"), "decision": h.get("decision"), "reason": h.get("reason"), "tool": h.get("tool"),
               "toolUseId": h.get("toolUseId"), "args_sha": h.get("args_sha"), "lambda": None, "audit": []}
        if h.get("event") == "before_tool_call" and h.get("decision") == "allow" and h.get("args_sha"):
            target = (h.get("tool") or "").split("___")[0]
            short = (h.get("tool") or "").split("___")[-1]
            group = GROUP_OF.get(target)
            if group:
                cands = [(t, e) for t, e in events(group, '{ $.args_sha = "%s" }' % h["args_sha"], ts - 5000, ts + 120000) if e.get("tool") == short]
                row["candidates"] = len(cands)
                if cands:
                    t, e = cands[0]
                    cid = e.get("cid")
                    res = [x for _, x in events(group, '"%s"' % cid, t - 1000, t + 120000) if "result" in x or "ok" in x or x.get("_truncated")]
                    row["lambda"] = {"cid": cid, "at": t, "result": res[-1] if res else None}
                    row["audit"] = audit_for_cid(cid, datetime.fromtimestamp(t / 1000, timezone.utc).strftime("%Y-%m-%d"))
        chain.append(row)
    return chain


def show(chain):
    if not chain:
        print("No hook events for that session id in the time window.")
        return
    for r in chain:
        line = f"{hhmmss(r['at'])}  hook {r['event']:<16} {r['decision']:<5}"
        if r["tool"]:
            line += f" {r['tool']}"
        if r["reason"] and r["decision"] == "deny":
            line += f"  ({r['reason']})"
        print(line)
        if r.get("candidates", 0) > 1:
            print(f"          note: {r['candidates']} Lambda calls matched this tool, args and window; the first is shown")
        lam = r["lambda"]
        if lam:
            res = lam["result"] or {}
            out = res.get("result") if isinstance(res.get("result"), dict) else res
            brief = {k: out[k] for k in ("status", "code", "deleted", "error", "findings_total", "ok") if isinstance(out, dict) and k in out}
            if res.get("_truncated"):
                brief = {"result": "line longer than 2000 characters, cut by the Lambda log limit"}
            print(f"{hhmmss(lam['at'])}    -> lambda cid {lam['cid']}  {brief}")
        for a in r["audit"]:
            print(f"          audit  {a['plan_id']['S']}  {a['queue_name']['S']}  {a['from_state']['S'] or 'start'} -> {a['to_state']['S']}  by {a['actor']['S']}: {a['note']['S']}")
    print(f"\n{len(chain)} hook events, {sum(1 for r in chain if r['lambda'])} joined to a Lambda call, {sum(len(r['audit']) for r in chain)} audit records")


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    show(trace(sys.argv[1], int(sys.argv[2]) if len(sys.argv) > 2 else 180))
