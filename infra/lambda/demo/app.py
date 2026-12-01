"""Public demo backend for Cost Janitor (Lambda Function URL, no login).

GET  /            the single-page console
GET  /api/state   sandbox inventory through the AgentCore Gateway (so Cedar applies) + deletion quota
GET  /api/sample  labelled sample data for the Cost Explorer and Waste Detection sections (output of the real engines over an invented account)
GET  /api/audit   recent audit events of the cleanup state machine (read-only; account ids and approver identities removed)
POST /api/ask     one prompt to the harness. Only the user's text is forwarded: no model, tools or skills overrides.
POST /api/live    OWNER MODE ONLY: one read-only cost or waste tool call through the gateway (404 on the public Lambda)

Abuse limits live in DynamoDB: per-IP and global daily request caps, 500 character prompts.

Owner mode (OWNER_MODE=1) exists so the owner can see real billing data in the same console. It is honoured only when the code
is NOT running inside Lambda (scripts/console_local.py runs it on 127.0.0.1 with the owner's own AWS credentials). The deployed
function ignores the variable, so real billing data never goes through the public URL.
"""
import base64
import json
import os
import re
import secrets
import sys
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "vendor"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import boto3  # noqa: E402
from botocore.auth import SigV4Auth  # noqa: E402
from botocore.awsrequest import AWSRequest  # noqa: E402
from botocore.config import Config  # noqa: E402
from botocore.exceptions import ClientError  # noqa: E402
from verifier import verify  # noqa: E402

REGION = os.environ["AWS_REGION"]
HARNESS_ARN = os.environ["HARNESS_ARN"]
GATEWAY_URL = os.environ["GATEWAY_URL"]
LIMITS_TABLE = os.environ["LIMITS_TABLE"]
PER_IP_DAILY = int(os.environ.get("PER_IP_DAILY", "25"))
GLOBAL_DAILY = int(os.environ.get("GLOBAL_DAILY", "250"))
REPO_URL = os.environ.get("REPO_URL", "")
PLANS_TABLE = os.environ.get("PLANS_TABLE", "janitor-dev-plans")
# Owner mode: only ever on a developer machine. Inside Lambda the variable is ignored, whatever it says.
OWNER_MODE = os.environ.get("OWNER_MODE") == "1" and "AWS_LAMBDA_FUNCTION_NAME" not in os.environ
# The only tools /api/live may call: all read-only. Cleanup tools are not here and can never be reached through this route.
LIVE_TOOLS = {
    "resolve_period": "costtools", "get_cost_summary": "costtools", "get_service_costs": "costtools", "compare_cost_periods": "costtools",
    "get_regional_costs": "costtools", "get_cost_forecast": "costtools", "investigate_cost_change": "costtools", "scan_waste": "wastetools",
    "list_queues": "janitortools",
}
MAX_PROMPT = 500
# The public page is anonymous, so it must never be able to read the account's spending. The harness has the cost tools too;
# this per-call list removes them for public requests. Owners use scripts/janitor_client.py with their own IAM credentials.
PUBLIC_TOOLS = [
    "@gateway/janitortools___list_queues",
    "@gateway/janitortools___plan_deletion",
    "@gateway/janitortools___delete_queue",
]

HERE = os.path.dirname(__file__)
with open(os.path.join(HERE, "index.html"), encoding="utf-8") as f:
    INDEX = f.read()
with open(os.path.join(HERE, "public_prompt.md"), encoding="utf-8") as f:
    PUBLIC_PROMPT = f.read()
with open(os.path.join(HERE, "sample_data.json"), encoding="utf-8") as f:
    SAMPLE_JSON = f.read()

agent = boto3.client("bedrock-agentcore", region_name=REGION, config=Config(read_timeout=140, retries={"max_attempts": 1}))
ddb = boto3.client("dynamodb", region_name=REGION)
_state_cache = {"t": 0.0, "body": None}
_audit_cache = {"t": 0.0, "body": None}


def _today():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _resp(code, body, ctype="application/json", extra=None):
    headers = {
        "Content-Type": ctype,
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer",
        "Cache-Control": "no-store",
    }
    headers.update(extra or {})
    return {"statusCode": code, "headers": headers, "body": body if isinstance(body, str) else json.dumps(body)}


def _take(key, limit):
    """Atomic counter. Returns the new count, or None if the limit is already reached."""
    try:
        r = ddb.update_item(
            TableName=LIMITS_TABLE, Key={"pk": {"S": key}},
            UpdateExpression="ADD #n :one SET expires_at = :ttl",
            ConditionExpression="attribute_not_exists(#n) OR #n < :max",
            ExpressionAttributeNames={"#n": "n"},
            ExpressionAttributeValues={":one": {"N": "1"}, ":max": {"N": str(limit)}, ":ttl": {"N": str(int(time.time()) + 3 * 86400)}},
            ReturnValues="UPDATED_NEW",
        )
        return int(r["Attributes"]["n"]["N"])
    except ClientError as e:
        if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
            return None
        raise


def _global_left():
    r = ddb.get_item(TableName=LIMITS_TABLE, Key={"pk": {"S": f"all#{_today()}"}}).get("Item")
    return GLOBAL_DAILY - int(r["n"]["N"]) if r else GLOBAL_DAILY


def _gateway_call(tool, args, target="janitortools", timeout=25):
    creds = boto3.Session().get_credentials().get_frozen_credentials()
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": f"{target}___{tool}", "arguments": args}})
    req = AWSRequest(method="POST", url=GATEWAY_URL, data=body, headers={"Content-Type": "application/json", "Accept": "application/json"})
    SigV4Auth(creds, "bedrock-agentcore", REGION).add_auth(req)
    r = urllib.request.Request(GATEWAY_URL, data=body.encode(), headers=dict(req.headers), method="POST")
    with urllib.request.urlopen(r, timeout=timeout) as resp:
        return json.loads(resp.read())


def live(tool, args):
    """OWNER MODE: one read-only tool call through the gateway, so the same Cedar policies apply as for the agent."""
    if not OWNER_MODE:
        return 404, {"error": "Not found."}
    target = LIVE_TOOLS.get(tool) if isinstance(tool, str) else None
    if not target or not isinstance(args, dict):
        return 400, {"error": "Unknown tool or bad arguments."}
    out = _gateway_call(tool, args, target=target, timeout=90)
    res = out.get("result") or {}
    text = (res.get("content") or [{}])[0].get("text", "")
    try:
        body = json.loads(text)
    except ValueError:
        body = {"error": "GATEWAY_REFUSED" if res.get("isError") else "UNREADABLE", "message": text[:400]}
    if "error" in out and "error" not in body:
        body = {"error": "GATEWAY_ERROR", "message": str(out["error"])[:300]}
    return 200, body


ACCOUNT_RE = re.compile(r"\b\d{12}\b")


def audit():
    """Recent audit events from the plans table (today and yesterday). Read-only. Public view hides account ids and approver identity."""
    days = [(datetime.now(timezone.utc) - timedelta(days=n)).strftime("%Y-%m-%d") for n in (0, 1)]
    rows = []
    for day in days:
        kw = dict(TableName=PLANS_TABLE, IndexName="by-day-state", KeyConditionExpression="#d = :d AND begins_with(gsi_sk, :a)",
                  ExpressionAttributeNames={"#d": "day"}, ExpressionAttributeValues={":d": {"S": day}, ":a": {"S": "AUDIT#"}}, Limit=200)
        while len(rows) < 400:
            r = ddb.query(**kw)
            rows += r["Items"]
            if "LastEvaluatedKey" not in r:
                break
            kw["ExclusiveStartKey"] = r["LastEvaluatedKey"]
    events = []
    for i in rows:
        actor = i.get("actor", {}).get("S", "")
        note = i.get("note", {}).get("S", "")
        if not OWNER_MODE:
            actor = "human approver" if actor.startswith("arn:") or ACCOUNT_RE.search(actor) else actor
            note = ACCOUNT_RE.sub("[account]", note)
        pid = i.get("plan_id", {}).get("S", "")
        # A plan id is what delete_queue accepts, so the public view shows only a short label of it, never the usable id.
        events.append({"at": int(i["at"]["N"]), "plan_id": pid if OWNER_MODE else (pid[:5] + "..." + pid[-4:] if len(pid) > 12 else "plan"), "queue": i.get("queue_name", {}).get("S", ""),
                       "from": i.get("from_state", {}).get("S", ""), "to": i.get("to_state", {}).get("S", ""), "actor": actor, "note": note[:200]})
    events.sort(key=lambda e: (e["at"], e["plan_id"]))
    events = events[-200:]
    plans = {}
    for e in events:
        plans[e["plan_id"]] = e["to"]
    counts = {}
    for st in plans.values():
        counts[st] = counts.get(st, 0) + 1
    return {"events": events, "plans_by_final_state": counts, "plans": len(plans), "days": days, "owner_view": OWNER_MODE}


def state():
    if _state_cache["body"] and time.time() - _state_cache["t"] < 6:
        body = dict(_state_cache["body"])
    else:
        out = _gateway_call("list_queues", {"max_results": 20})
        text = out["result"]["content"][0]["text"]
        body = json.loads(text)
        _state_cache.update(t=time.time(), body=body)
        body = dict(body)
    body["mode"] = "owner" if OWNER_MODE else "public"
    body["requests_left_today"] = None if OWNER_MODE else _global_left()
    body["repo_url"] = REPO_URL if REPO_URL.startswith("https://") else ""
    return body


def _verify_answer(text, prompt, calls):
    """Detective control: compare the answer's figures and mandatory caveats with the tool results of this turn.
    Owner mode re-runs the read-only calls the agent made (same arguments, cached) to get those results; the public page has no cost
    tools, so any dollar figure there is unsourced by definition."""
    results = []
    if OWNER_MODE:
        for name, raw in calls[:10]:
            if name in LIVE_TOOLS:
                try:
                    args = json.loads(raw or "{}")
                except ValueError:
                    continue
                code, body = live(name, args)
                results.append((name, body))
    first_line = next((ln.strip() for ln in PUBLIC_PROMPT.splitlines() if ln.strip()), "")
    v = verify(text, prompt, results, extra_sentinels=(first_line,))
    print(json.dumps({"layer": "verifier", "ok": v["ok"], "unsourced": len(v["unsourced"]), "missing_basis": v["missing_basis"],
                      "missing_coverage": v["missing_coverage"], "invented_coverage": v["invented_coverage"],
                      "missing_credit_context": v["missing_credit_context"], "leaked": v["leaked_instructions"], "figures": v["figures_in_answer"], "tools": v["tools_checked"], "mode": "owner" if OWNER_MODE else "public"}))
    return v


def ask(prompt, session_id):
    sid = "demo-" + session_id
    sid = sid + "-" + uuid.uuid4().hex[: max(0, 33 - len(sid))] if len(sid) < 33 else sid
    t0 = time.time()
    kw = dict(harnessArn=HARNESS_ARN, runtimeSessionId=sid, messages=[{"role": "user", "content": [{"text": prompt}]}])
    if not OWNER_MODE:
        kw["allowedTools"] = PUBLIC_TOOLS  # anonymous visitors only ever get the sandbox cleanup tools, never the billing tools
        kw["systemPrompt"] = [{"text": PUBLIC_PROMPT}]  # and a prompt that matches those tools (the full prompt describes tools they do not have)
    resp = agent.invoke_harness(**kw)  # owner mode: the harness's own full tool list and prompt
    out = {"text": "", "tool_calls": [], "hook_events": [], "stop_reason": None}
    tool_idx, calls_full = {}, []
    for ev in resp["stream"]:
        kind = next(iter(ev.keys()))
        body = ev[kind]
        if kind == "contentBlockStart":
            tu = (body.get("start") or {}).get("toolUse")
            if tu:
                tool_idx[body["contentBlockIndex"]] = {"name": tu.get("name", ""), "input": ""}
        elif kind == "contentBlockDelta":
            d = body.get("delta", {})
            if "text" in d:
                out["text"] += d["text"]
            if "toolUse" in d and body["contentBlockIndex"] in tool_idx:
                tool_idx[body["contentBlockIndex"]]["input"] += d["toolUse"].get("input", "")
        elif kind == "contentBlockStop":
            t = tool_idx.pop(body["contentBlockIndex"], None)
            if t:
                out["tool_calls"].append({"name": t["name"].split("___")[-1], "input": t["input"][:300]})
                calls_full.append((t["name"].split("___")[-1], t["input"]))
        elif kind == "hookEvent":
            out["hook_events"].append({k: str(body.get(k, ""))[:300] for k in ("type", "name", "decision", "reason")})
        elif kind == "messageStop":
            out["stop_reason"] = body.get("stopReason")
    out["text"] = out["text"][:4000]
    out["verification"] = _verify_answer(out["text"], prompt, calls_full)
    out["elapsed_ms"] = int((time.time() - t0) * 1000)
    return out


def lambda_handler(event, _context):
    http = event.get("requestContext", {}).get("http", {})
    method, path = http.get("method", ""), http.get("path", "/")
    ip = http.get("sourceIp", "unknown")
    try:
        if method == "GET" and path == "/":
            nonce = secrets.token_urlsafe(16)
            csp = f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; connect-src 'self'; img-src 'self' data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
            return _resp(200, INDEX.replace("__NONCE__", nonce), "text/html; charset=utf-8", {"Content-Security-Policy": csp})
        if method == "GET" and path == "/api/state":
            return _resp(200, state())
        if method == "GET" and path == "/api/sample":
            return _resp(200, SAMPLE_JSON)
        if method == "GET" and path == "/api/audit":
            if _audit_cache["body"] is None or time.time() - _audit_cache["t"] > 8:
                _audit_cache.update(t=time.time(), body=audit())
            return _resp(200, _audit_cache["body"])
        if method == "POST" and path == "/api/live":
            if not OWNER_MODE:
                return _resp(404, {"error": "Not found."})
            raw = event.get("body") or ""
            try:
                data = json.loads(raw)
            except ValueError:
                return _resp(400, {"error": "Invalid JSON."})
            code, body = live(data.get("tool") if isinstance(data, dict) else None, data.get("args") if isinstance(data, dict) else None)
            return _resp(code, body)
        if method == "POST" and path == "/api/ask":
            raw = event.get("body") or ""
            if event.get("isBase64Encoded"):
                raw = base64.b64decode(raw).decode("utf-8", "replace")
            if len(raw) > 4000:
                return _resp(413, {"error": "Request too large."})
            try:
                data = json.loads(raw)
            except ValueError:
                return _resp(400, {"error": "Invalid JSON."})
            prompt = data.get("prompt") if isinstance(data, dict) else None
            sid = data.get("session_id") if isinstance(data, dict) else None
            if not isinstance(prompt, str) or not 1 <= len(prompt.strip()) <= MAX_PROMPT:
                return _resp(400, {"error": f"Prompt must be 1 to {MAX_PROMPT} characters."})
            if not isinstance(sid, str) or not re.fullmatch(r"[A-Za-z0-9-]{16,60}", sid):
                sid = uuid.uuid4().hex
            prompt = "".join(ch for ch in prompt.strip() if ch == "\n" or ord(ch) >= 32)
            if not OWNER_MODE:  # the owner's own console is not rate limited; the public one is
                if _take(f"ip#{ip}#{_today()}", PER_IP_DAILY) is None:
                    return _resp(429, {"error": f"Daily limit of {PER_IP_DAILY} requests per visitor reached. Try again tomorrow."})
                if _take(f"all#{_today()}", GLOBAL_DAILY) is None:
                    return _resp(429, {"error": "The demo has reached its daily request limit for all visitors. Try again tomorrow."})
            _state_cache["body"] = None
            _audit_cache["body"] = None
            result = ask(prompt, sid)
            result["session_id"] = sid
            result["requests_left_today"] = None if OWNER_MODE else _global_left()
            return _resp(200, result)
        return _resp(404, {"error": "Not found."})
    except (ClientError, urllib.error.URLError, KeyError, IndexError, ValueError) as e:
        print(json.dumps({"layer": "demo", "error": type(e).__name__, "detail": str(e)[:400], "path": path}))
        return _resp(502, {"error": "The agent could not be reached just now. Try again in a moment."})
