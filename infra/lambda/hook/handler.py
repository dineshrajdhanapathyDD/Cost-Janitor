"""Lifecycle hook for the Cost Janitor harness (fail closed).

before_invocation: run the Bedrock Guardrail over the user's text and reject anything
                   that is not plain text.
before_tool_call:  allow only the three gateway tools, with arguments that match strict shapes.
Everything else is logged and allowed.
"""
import json
import os
import re

import boto3

BEDROCK = boto3.client("bedrock-runtime")
GUARDRAIL_ID = os.environ["GUARDRAIL_ID"]
GUARDRAIL_VERSION = os.environ["GUARDRAIL_VERSION"]

ALLOWED_TOOLS = ("list_queues", "plan_deletion", "delete_queue")
ARG_RULES = {
    "list_queues": {"max_results": lambda v: isinstance(v, int) and not isinstance(v, bool) and 1 <= v <= 20},
    "plan_deletion": {
        "queue_name": lambda v: isinstance(v, str) and re.fullmatch(r"janitor-sbx-[a-z0-9-]{1,60}", v) is not None,
        "reason": lambda v: isinstance(v, str) and len(v) <= 200,
    },
    "delete_queue": {"plan_id": lambda v: isinstance(v, str) and re.fullmatch(r"plan-[0-9a-f]{12}", v) is not None},
}


def _log(decision, reason, event):
    print(json.dumps({"layer": "hook", "event": event.get("event"), "decision": decision, "reason": reason,
                      "tool": event.get("context", {}).get("toolName")}))


def _deny(reason, event):
    _log("deny", reason, event)
    return {"decision": "deny", "reason": reason[:1000]}


def _before_invocation(event):
    ctx = event["context"]
    if ctx.get("truncated"):
        return _deny("Request too large to evaluate.", event)
    texts = []
    for msg in ctx.get("messages", []):
        for block in msg.get("content", []):
            if set(block.keys()) != {"text"}:
                return _deny("Only plain text content blocks are accepted.", event)
            texts.append(block["text"])
    if not texts:
        return _deny("Empty request.", event)
    resp = BEDROCK.apply_guardrail(
        guardrailIdentifier=GUARDRAIL_ID, guardrailVersion=GUARDRAIL_VERSION, source="INPUT",
        content=[{"text": {"text": "\n".join(texts)[:20000]}}],
    )
    if resp["action"] == "GUARDRAIL_INTERVENED":
        kinds = sorted({k for a in resp.get("assessments", []) for k in ("topicPolicy", "contentPolicy", "sensitiveInformationPolicy") if k in a})
        return _deny(f"Blocked by guardrail ({', '.join(kinds) or 'policy'}).", event)
    _log("allow", "guardrail passed", event)
    return {"decision": "allow"}


def _before_tool_call(event):
    ctx = event["context"]
    name = ctx.get("toolName", "")
    short = name.rsplit("___", 1)[-1]
    if short not in ALLOWED_TOOLS or ctx.get("toolType") != "agentcore_gateway":
        return _deny(f"Tool '{name}' is not on the allowlist.", event)
    args = ctx.get("toolInput", {})
    if not isinstance(args, dict) or "truncated" in args:
        return _deny("Tool input is malformed or truncated.", event)
    rules = ARG_RULES[short]
    extra = set(args) - set(rules)
    if extra:
        return _deny(f"Unexpected arguments: {sorted(extra)}", event)
    for key, check in rules.items():
        if key in args and not check(args[key]):
            return _deny(f"Argument '{key}' failed validation.", event)
    if short == "plan_deletion" and "queue_name" not in args:
        return _deny("queue_name is required.", event)
    if short == "delete_queue" and "plan_id" not in args:
        return _deny("plan_id is required.", event)
    _log("allow", "tool call matches allowlist", event)
    return {"decision": "allow"}


def lambda_handler(event, _context):
    kind = event.get("event")
    if kind == "before_invocation":
        return _before_invocation(event)
    if kind == "before_tool_call":
        return _before_tool_call(event)
    _log("allow", "no rule for this event", event)
    return {"decision": "allow"}
