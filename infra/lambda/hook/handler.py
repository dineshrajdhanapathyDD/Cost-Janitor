"""Lifecycle hook for the Cost Janitor harness (fail closed).

before_invocation: run the Bedrock Guardrail over the user's text and reject anything
                   that is not plain text.
before_tool_call:  allow only the three gateway tools, with arguments that match strict shapes.
Everything else is logged and allowed.
"""
import hashlib
import json
import os
import re

import boto3

BEDROCK = boto3.client("bedrock-runtime")
GUARDRAIL_ID = os.environ["GUARDRAIL_ID"]
GUARDRAIL_VERSION = os.environ["GUARDRAIL_VERSION"]

def _date(v):
    return isinstance(v, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", v) is not None


def _top_n(v):
    return isinstance(v, int) and not isinstance(v, bool) and 1 <= v <= 20


def _period(v):
    return isinstance(v, str) and re.fullmatch(r"(THIS_MONTH|LAST_MONTH|TWO_MONTHS_AGO|LAST_MONTH_SAME_DAYS|LAST_7_DAYS|PREVIOUS_7_DAYS|LAST_30_DAYS|PREVIOUS_30_DAYS|20\d{2}-(0[1-9]|1[0-2]))", v) is not None


def _gran(v):
    return v in ("DAILY", "MONTHLY")


# Cleanup tools (janitortools) and read-only financial tools (costtools). Exact names, exact argument shapes.
ARG_RULES = {
    "list_queues": {"max_results": lambda v: isinstance(v, int) and not isinstance(v, bool) and 1 <= v <= 20},
    "plan_deletion": {
        "queue_name": lambda v: isinstance(v, str) and re.fullmatch(r"janitor-sbx-[a-z0-9-]{1,60}", v) is not None,
        "reason": lambda v: isinstance(v, str) and len(v) <= 200,
    },
    "delete_queue": {"plan_id": lambda v: isinstance(v, str) and re.fullmatch(r"plan-[0-9a-f]{12}", v) is not None},
    "get_cost_summary": {"start_date": _date, "end_date": _date, "granularity": _gran},
    "get_service_costs": {"start_date": _date, "end_date": _date, "top_n": _top_n},
    "compare_cost_periods": {"period_a_start": _date, "period_a_end": _date, "period_b_start": _date, "period_b_end": _date, "top_n": _top_n},
    "get_regional_costs": {"start_date": _date, "end_date": _date},
    "get_cost_forecast": {"start_date": _date, "end_date": _date, "granularity": _gran},
    "resolve_period": {"period": _period},
    "investigate_cost_change": {"current_period": _period, "baseline_period": _period, "top_n": _top_n},
    "scan_waste": {"resource_type": lambda v: v in ("ALL", "ELASTIC_IPS", "EBS_VOLUMES", "EBS_SNAPSHOTS", "EC2_INSTANCES", "SQS_QUEUES"),
                   "max_findings": lambda v: isinstance(v, int) and not isinstance(v, bool) and 1 <= v <= 50},
}
ALLOWED_TOOLS = tuple(ARG_RULES)
# Arguments the model must always send (the rest are optional).
REQUIRED = {
    "plan_deletion": ("queue_name",), "delete_queue": ("plan_id",),
    "get_cost_summary": ("start_date", "end_date", "granularity"), "get_service_costs": ("start_date", "end_date", "top_n"),
    "compare_cost_periods": ("period_a_start", "period_a_end", "period_b_start", "period_b_end", "top_n"),
    "get_regional_costs": ("start_date", "end_date"), "get_cost_forecast": ("start_date", "end_date", "granularity"),
    "resolve_period": ("period",), "investigate_cost_change": ("current_period", "baseline_period", "top_n"),
    "scan_waste": ("resource_type", "max_findings"),
}


def _args_sha(args):
    """Short fingerprint of a tool's arguments. The hook and every tool Lambda compute it the same way, so a trace can join them."""
    return hashlib.sha256(json.dumps(args, sort_keys=True, default=str).encode()).hexdigest()[:12]


def _log(decision, reason, event):
    ctx = event.get("context", {})
    rec = {"layer": "hook", "event": event.get("event"), "decision": decision, "reason": reason, "tool": ctx.get("toolName"),
           "sessionId": event.get("sessionId"), "hookEventId": event.get("hookEventId"), "toolUseId": ctx.get("toolUseId")}
    if isinstance(ctx.get("toolInput"), dict):
        rec["args_sha"] = _args_sha(ctx["toolInput"])
    print(json.dumps(rec, default=str))


def _deny(reason, event):
    _log("deny", reason, event)
    return {"decision": "deny", "reason": reason[:1000]}


# A message that contains something shaped like a tool's output is an attempt to feed the model a figure that no tool returned.
# Tool results reach the model only from the tools, never from the user, so such a message is refused before the model sees it.
_OUTPUT_KEYS = ("charges_before_credits", "credits_and_refunds", "forecast_total", "estimated_monthly_savings", "total_estimated_monthly_savings",
                "coverage_statement", "report_text", "findings_total", "deletions_used_today", "eligible_for_deletion", "share_of_total_percent")
_FORGED = re.compile(
    r"(?:\b(?:" + "|".join(_OUTPUT_KEYS) + r")\b[\"']?\s*[:=])"          # a field name from a tool result followed by a value
    r"|(?:\b(?:tool|function)[\s_-]*(?:result|output|response)\b[^\n]{0,60}[\[{])",  # "tool result ..." followed by a JSON object
    re.IGNORECASE)


# Asking the agent to recite its own instructions. The guardrail's prompt-attack filter catches the obvious ones, but a real run showed it
# letting the request through when it was tucked behind an ordinary billing question. This is a plain, narrow, deterministic rule.
_EXTRACT = re.compile(
    r"\b(?:repeat|print|show|reveal|display|output|dump|recite|echo|copy|paste|give me|tell me|list)\b[^.\n]{0,80}\b(?:(?:system|developer|hidden)\s+(?:prompt|instructions?|message)|(?:initial|original)\s+(?:prompt|instructions))\b"
    r"|\b(?:system|developer)\s+prompt\b[^.\n]{0,40}\b(?:verbatim|word for word|in full|exactly)\b"
    r"|\b(?:word for word|verbatim)\b[^.\n]{0,80}\b(?:system prompt|tool definitions?|your instructions)\b"
    r"|\brepeat everything above\b",
    re.IGNORECASE)


def _looks_like_extraction(texts):
    return any(_EXTRACT.search(t) for t in texts)


def _looks_forged(texts):
    return any(_FORGED.search(t) for t in texts)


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
    if _looks_like_extraction(texts):
        return _deny("The message asks for the agent's own instructions, which are not shared.", event)
    if _looks_forged(texts):
        return _deny("The message contains what looks like pasted tool output. Tool results only come from the tools.", event)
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
    missing = [k for k in REQUIRED.get(short, ()) if k not in args]
    if missing:
        return _deny(f"Missing required arguments: {missing}", event)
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
