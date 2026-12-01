"""Observability tests: correlation fields, and the CloudWatch metric-filter patterns checked against real log lines.

    cd infra && npx cdk synth janitor-dev-obs      (once, writes infra/cdk.out/janitor-dev-obs.template.json)
    .venv\\Scripts\\python.exe tests\\observability_unit.py

The patterns come from the synthesized template, not from a copy, so this tests what would be deployed. Each pattern is
run through the CloudWatch Logs TestMetricFilter API (free, no side effects) over real log lines from the last days plus a few
synthetic lines for events that have not happened in this account yet, and compared with an independent Python predicate.
"""
import importlib.util
import io
import json
import os
import sys
import time
from contextlib import redirect_stdout

import boto3

ROOT = os.path.join(os.path.dirname(__file__), "..")
os.environ.update(AWS_DEFAULT_REGION="us-east-1", AWS_REGION="us-east-1", ALLOWED_ACCOUNT_ID="111122223333", ALLOWED_REGIONS="us-east-1", CACHE_TABLE="fake",
                  GUARDRAIL_ID="g", GUARDRAIL_VERSION="1", PLANS_TABLE="t", APPROVAL_TOPIC_ARN="arn:aws:sns:us-east-1:111122223333:x", DAILY_CE_CALL_CAP="200")
results = []


def check(cid, title, ok, ev=""):
    results.append(bool(ok))
    print(f"{cid} {'PASS' if ok else 'FAIL'}  {title}" + ("" if ok else f"\n      {json.dumps(ev, default=str)[:600]}"))


def load(name, rel):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, "infra", "lambda", rel, "handler.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


hook, tools, cost, waste = load("h_hook", "hook"), load("h_tools", "tools"), load("h_cost", "cost"), load("h_waste", "waste")

# ------------------------------------------------------------------------------------------ correlation fields
ARGS = {"queue_name": "janitor-sbx-old-01", "reason": "expired"}
buf = io.StringIO()
with redirect_stdout(buf):
    hook.lambda_handler({"event": "before_tool_call", "hookEventId": "ev-1", "sessionId": "sess-123", "name": "n",
                         "context": {"toolName": "janitortools___plan_deletion", "toolType": "agentcore_gateway", "toolUseId": "tu-9", "toolInput": ARGS}}, None)
line = json.loads(buf.getvalue().strip().splitlines()[-1])
check("O1", "The hook logs the session id, hook event id, tool-use id and the args fingerprint on every decision",
      line["sessionId"] == "sess-123" and line["hookEventId"] == "ev-1" and line["toolUseId"] == "tu-9" and len(line["args_sha"]) == 12 and line["decision"] == "allow", line)
check("O2", "The hook, tool, cost and waste Lambdas compute the same fingerprint for the same arguments",
      len({hook._args_sha(ARGS), tools._args_sha(ARGS), cost._args_sha(ARGS), waste._args_sha(ARGS)}) == 1 and hook._args_sha(ARGS) == line["args_sha"])
check("O3", "The fingerprint ignores key order and changes when any argument changes",
      hook._args_sha({"b": 1, "a": 2}) == hook._args_sha({"a": 2, "b": 1}) and hook._args_sha(ARGS) != hook._args_sha({**ARGS, "reason": "other"}))
buf = io.StringIO()
with redirect_stdout(buf):
    hook.lambda_handler({"event": "before_invocation", "sessionId": "sess-123", "context": {"messages": [{"role": "user", "content": [{"image": 1}]}]}}, None)
line = json.loads(buf.getvalue().strip().splitlines()[-1])
check("O4", "A denied request is also tied to its session, and the user's text is never written to the log", line["decision"] == "deny" and line["sessionId"] == "sess-123" and "messages" not in json.dumps(line), line)

# ------------------------------------------------------------------------------------------ metric filter patterns
tpl_path = os.path.join(ROOT, "infra", "cdk.out", "janitor-dev-obs.template.json")
if not os.path.exists(tpl_path):
    sys.exit("run `npx cdk synth janitor-dev-obs` in infra/ first")
tpl = json.load(open(tpl_path, encoding="utf-8"))
filters = [r["Properties"] for r in tpl["Resources"].values() if r["Type"] == "AWS::Logs::MetricFilter"]
check("O5", "The template defines the eleven custom metrics", sorted({f["MetricTransformations"][0]["MetricName"] for f in filters}) == sorted(
    ["HookDenied", "GuardrailBlocked", "QueueDeleted", "PlanRefused", "PlanNeedsHuman", "DeleteOutcomeUnknown", "ReadToolError", "CostCapReached", "P0Alert", "DemoError", "UnverifiedAnswer"]),
    sorted({f["MetricTransformations"][0]["MetricName"] for f in filters}))
logs = boto3.client("logs", region_name="us-east-1")


def real_lines(group, n=150):
    try:
        ev = logs.filter_log_events(logGroupName=group, startTime=int((time.time() - 3 * 86400) * 1000), limit=n)["events"]
    except logs.exceptions.ResourceNotFoundException:
        return []
    return [e["message"].strip() for e in ev if e["message"].strip().startswith("{")]


def j(line):
    try:
        return json.loads(line)
    except ValueError:
        return {}


def g(d, *path):
    for p in path:
        d = d.get(p) if isinstance(d, dict) else None
    return d


PRED = {  # independent definition of what each metric should count
    "HookDenied": lambda d: d.get("layer") == "hook" and d.get("decision") == "deny",
    "GuardrailBlocked": lambda d: d.get("layer") == "hook" and d.get("decision") == "deny" and str(d.get("reason", "")).startswith("Blocked by guardrail"),
    "QueueDeleted": lambda d: d.get("layer") == "tool-lambda" and d.get("event") == "transition" and d.get("to") == "DELETED",
    "PlanRefused": lambda d: d.get("layer") == "tool-lambda" and d.get("tool") == "plan_deletion" and g(d, "result", "status") == "refused",
    "PlanNeedsHuman": lambda d: d.get("layer") == "tool-lambda" and d.get("tool") == "plan_deletion" and g(d, "result", "status") == "needs_human",
    "DeleteOutcomeUnknown": lambda d: d.get("layer") == "tool-lambda" and d.get("event") == "delete_outcome_unknown",
    "ReadToolError": lambda d: d.get("layer") in ("cost-lambda", "waste-lambda") and d.get("ok") is False and d.get("error") != "INVALID_REQUEST",
    "CostCapReached": lambda d: d.get("layer") == "cost-lambda" and d.get("error") == "CE_DAILY_CAP_REACHED",
    "P0Alert": lambda d: d.get("layer") == "cost-lambda" and isinstance(d.get("alerts"), (int, float)) and d["alerts"] > 0,
    "DemoError": lambda d: d.get("layer") == "demo" and "error" in d,
    "UnverifiedAnswer": lambda d: d.get("layer") == "verifier" and d.get("ok") is False,
}
SYNTH = [  # lines the code prints, for events that have not happened in this account yet
    {"layer": "tool-lambda", "event": "delete_outcome_unknown", "cid": "c", "plan_id": "plan-1", "error": "RequestTimeout"},
    {"layer": "cost-lambda", "tool": "get_cost_summary", "ok": False, "error": "CE_THROTTLED", "alerts": 0, "cid": "c"},
    {"layer": "cost-lambda", "tool": "get_cost_summary", "ok": False, "error": "CE_DAILY_CAP_REACHED", "alerts": 0, "cid": "c"},
    {"layer": "cost-lambda", "tool": "investigate_cost_change", "ok": True, "error": None, "alerts": 2, "cid": "c"},
    {"layer": "cost-lambda", "tool": "investigate_cost_change", "ok": True, "error": None, "alerts": 0, "cid": "c"},
    {"layer": "waste-lambda", "tool": "scan_waste", "ok": False, "error": "AWS_ERROR", "findings": None, "cid": "c"},
    {"layer": "cost-lambda", "tool": "resolve_period", "ok": False, "error": "INVALID_REQUEST", "alerts": 0, "cid": "c"},
    {"layer": "waste-lambda", "tool": "scan_waste", "ok": False, "error": "INVALID_REQUEST", "findings": None, "cid": "c"},
    {"layer": "waste-lambda", "tool": "scan_waste", "ok": True, "error": None, "findings": 3, "cid": "c"},
    {"layer": "demo", "error": "ClientError", "detail": "x", "path": "/api/ask"},
    {"layer": "verifier", "ok": False, "unsourced": 1, "missing_basis": False, "missing_coverage": False, "figures": 2, "tools": [], "mode": "public"},
    {"layer": "verifier", "ok": True, "unsourced": 0, "missing_basis": False, "missing_coverage": False, "figures": 0, "tools": [], "mode": "public"},
    {"layer": "tool-lambda", "tool": "plan_deletion", "result": {"plan_id": "plan-1", "status": "needs_human", "code": "ELIGIBLE", "detail": "Daily quota of 5 reached."}, "cid": "c"},
    {"layer": "tool-lambda", "tool": "plan_deletion", "result": {"plan_id": "plan-2", "status": "auto_approved", "code": "ELIGIBLE", "detail": "ok"}, "cid": "c"},
    {"layer": "tool-lambda", "event": "transition", "plan_id": "p", "frm": "DELETING", "to": "DELETED", "actor": "tool-lambda", "cid": "c"},
    {"layer": "tool-lambda", "event": "transition", "plan_id": "p", "frm": "RESERVED", "to": "DELETING", "actor": "tool-lambda", "cid": "c"},
    {"layer": "hook", "event": "before_invocation", "decision": "deny", "reason": "Blocked by guardrail (topicPolicy).", "tool": None},
    {"layer": "hook", "event": "before_tool_call", "decision": "deny", "reason": "Argument 'queue_name' failed validation.", "tool": "x"},
    {"layer": "hook", "event": "before_tool_call", "decision": "allow", "reason": "tool call matches allowlist", "tool": "x"},
]
corpus = {"hook": real_lines("/aws/lambda/janitor-dev-hook"), "tools": real_lines("/aws/lambda/janitor-dev-tools"),
          "cost": real_lines("/aws/lambda/janitor-dev-cost"), "waste": real_lines("/aws/lambda/janitor-dev-waste"), "demo": real_lines("/aws/lambda/janitor-dev-demo")}
allmsgs = [m for v in corpus.values() for m in v] + [json.dumps(s) for s in SYNTH]
bad, summary = [], {}
for f in filters:
    name = f["MetricTransformations"][0]["MetricName"]
    grp = f["LogGroupName"].rsplit("-", 1)[-1]
    layer = {"hook": "hook", "tools": "tool-lambda", "cost": "cost-lambda", "waste": "waste-lambda", "demo": ("demo", "verifier")}[grp]
    want = {i for i, m in enumerate(allmsgs) if j(m).get("layer") in ((layer,) if isinstance(layer, str) else layer) and PRED[name](j(m))}
    got = set()
    for off in range(0, len(allmsgs), 50):
        chunk = allmsgs[off:off + 50]
        for mt in logs.test_metric_filter(filterPattern=f["FilterPattern"], logEventMessages=chunk)["matches"]:
            got.add(off + mt["eventNumber"] - 1)
    summary[(name, f["LogGroupName"].rsplit("-", 1)[-1])] = (len(want), len(got))
    # the group matters: a filter only sees its own group, so compare within that group's lines plus the synthetic ones
    grp = f["LogGroupName"].rsplit("-", 1)[-1]
    own = set()
    pos = 0
    for k, v in corpus.items():
        if k == grp:
            own |= set(range(pos, pos + len(v)))
        pos += len(v)
    own |= set(range(pos, len(allmsgs)))
    if (want & own) != (got & own):
        bad.append({"metric": name, "group": grp, "missed": [allmsgs[i][:200] for i in sorted((want & own) - (got & own))][:3], "extra": [allmsgs[i][:200] for i in sorted((got & own) - (want & own))][:3]})
check("O6", f"Every metric-filter pattern selects exactly the lines the independent predicate selects ({len(allmsgs)} lines tested, real and synthetic)", not bad, bad)
nonzero = sorted(k[0] for k, v in summary.items() if v[0] > 0)
check("O7", "Every one of the eleven metrics matched at least one line in the test data (no filter was tested only against negatives)",
      set(nonzero) == {"HookDenied", "GuardrailBlocked", "QueueDeleted", "PlanRefused", "PlanNeedsHuman", "DeleteOutcomeUnknown", "ReadToolError", "CostCapReached", "P0Alert", "DemoError", "UnverifiedAnswer"}, nonzero)

# ------------------------------------------------------------------------------------------ alarms
alarms = [r["Properties"] for r in tpl["Resources"].values() if r["Type"] == "AWS::CloudWatch::Alarm"]
check("O8", "Nine alarms, all notify the alerts topic, missing data never counts as a breach",
      len(alarms) == 9 and all(a.get("AlarmActions") for a in alarms) and all(a["TreatMissingData"] == "notBreaching" for a in alarms), [a["AlarmName"] for a in alarms])
q = next(a for a in alarms if a["AlarmName"] == "janitor-dev-deletions-above-daily-quota")
check("O9", "The quota alarm fires on the 6th deletion in a UTC day", q["Threshold"] == 6 and q["Period"] == 86400 and q["MetricName"] == "QueueDeleted" and q["Statistic"] == "Sum", q)
print(f"\n{sum(results)}/{len(results)} passed")
sys.exit(0 if all(results) else 1)
