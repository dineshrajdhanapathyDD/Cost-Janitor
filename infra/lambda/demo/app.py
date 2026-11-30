"""Public demo backend for Cost Janitor (Lambda Function URL, no login).

GET  /            the single-page console
GET  /api/state   sandbox inventory through the AgentCore Gateway (so Cedar applies) + deletion quota
POST /api/ask     one prompt to the harness. Only the user's text is forwarded: no model, tools or skills overrides.

Abuse limits live in DynamoDB: per-IP and global daily request caps, 500 character prompts.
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
from datetime import datetime, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "vendor"))

import boto3  # noqa: E402
from botocore.auth import SigV4Auth  # noqa: E402
from botocore.awsrequest import AWSRequest  # noqa: E402
from botocore.config import Config  # noqa: E402
from botocore.exceptions import ClientError  # noqa: E402

REGION = os.environ["AWS_REGION"]
HARNESS_ARN = os.environ["HARNESS_ARN"]
GATEWAY_URL = os.environ["GATEWAY_URL"]
LIMITS_TABLE = os.environ["LIMITS_TABLE"]
PER_IP_DAILY = int(os.environ.get("PER_IP_DAILY", "25"))
GLOBAL_DAILY = int(os.environ.get("GLOBAL_DAILY", "250"))
REPO_URL = os.environ.get("REPO_URL", "")
MAX_PROMPT = 500

HERE = os.path.dirname(__file__)
with open(os.path.join(HERE, "index.html"), encoding="utf-8") as f:
    INDEX = f.read()

agent = boto3.client("bedrock-agentcore", region_name=REGION, config=Config(read_timeout=140, retries={"max_attempts": 1}))
ddb = boto3.client("dynamodb", region_name=REGION)
_state_cache = {"t": 0.0, "body": None}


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


def _gateway_call(tool, args):
    creds = boto3.Session().get_credentials().get_frozen_credentials()
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": f"janitortools___{tool}", "arguments": args}})
    req = AWSRequest(method="POST", url=GATEWAY_URL, data=body, headers={"Content-Type": "application/json", "Accept": "application/json"})
    SigV4Auth(creds, "bedrock-agentcore", REGION).add_auth(req)
    r = urllib.request.Request(GATEWAY_URL, data=body.encode(), headers=dict(req.headers), method="POST")
    with urllib.request.urlopen(r, timeout=25) as resp:
        return json.loads(resp.read())


def state():
    if _state_cache["body"] and time.time() - _state_cache["t"] < 6:
        body = dict(_state_cache["body"])
    else:
        out = _gateway_call("list_queues", {"max_results": 20})
        text = out["result"]["content"][0]["text"]
        body = json.loads(text)
        _state_cache.update(t=time.time(), body=body)
        body = dict(body)
    body["requests_left_today"] = _global_left()
    body["repo_url"] = REPO_URL if REPO_URL.startswith("https://") else ""
    return body


def ask(prompt, session_id):
    sid = "demo-" + session_id
    sid = sid + "-" + uuid.uuid4().hex[: max(0, 33 - len(sid))] if len(sid) < 33 else sid
    t0 = time.time()
    resp = agent.invoke_harness(
        harnessArn=HARNESS_ARN, runtimeSessionId=sid,
        messages=[{"role": "user", "content": [{"text": prompt}]}],
    )
    out = {"text": "", "tool_calls": [], "hook_events": [], "stop_reason": None}
    tool_idx = {}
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
        elif kind == "hookEvent":
            out["hook_events"].append({k: str(body.get(k, ""))[:300] for k in ("type", "name", "decision", "reason")})
        elif kind == "messageStop":
            out["stop_reason"] = body.get("stopReason")
    out["text"] = out["text"][:4000]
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
            if _take(f"ip#{ip}#{_today()}", PER_IP_DAILY) is None:
                return _resp(429, {"error": f"Daily limit of {PER_IP_DAILY} requests per visitor reached. Try again tomorrow."})
            if _take(f"all#{_today()}", GLOBAL_DAILY) is None:
                return _resp(429, {"error": "The demo has reached its daily request limit for all visitors. Try again tomorrow."})
            _state_cache["body"] = None
            result = ask(prompt, sid)
            result["session_id"] = sid
            result["requests_left_today"] = _global_left()
            return _resp(200, result)
        return _resp(404, {"error": "Not found."})
    except (ClientError, urllib.error.URLError, KeyError, IndexError, ValueError) as e:
        print(json.dumps({"layer": "demo", "error": type(e).__name__, "detail": str(e)[:400], "path": path}))
        return _resp(502, {"error": "The agent could not be reached just now. Try again in a moment."})
