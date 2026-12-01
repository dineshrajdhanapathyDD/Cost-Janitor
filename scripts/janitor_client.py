"""Thin client for the Cost Janitor harness.

It sends ONLY the user's text. It never forwards model, tools, skills or environment overrides,
which is the input-validation duty the harness docs put on the caller.

    python scripts/janitor_client.py "List the expired sandbox queues."
"""
import json
import sys
import uuid

import boto3
from botocore.config import Config
from botocore.exceptions import EventStreamError

REGION = "us-east-1"
HARNESS_ARN = "arn:aws:bedrock-agentcore:us-east-1:111122223333:harness/costjanitor_janitor-ZeTVQYmafX"
client = boto3.client("bedrock-agentcore", region_name=REGION, config=Config(read_timeout=400, retries={"max_attempts": 2}))


def run(prompt: str, session_id: str | None = None, verbose: bool = True) -> dict:
    """Send one prompt. Returns {text, tool_calls, hook_events, stop_reason, raw_event_kinds}."""
    if not isinstance(prompt, str):
        raise TypeError("prompt must be a string")
    sid = session_id or str(uuid.uuid4()) + "-" + uuid.uuid4().hex[:8]
    resp = client.invoke_harness(
        harnessArn=HARNESS_ARN,
        runtimeSessionId=sid,
        messages=[{"role": "user", "content": [{"text": prompt}]}],
    )
    out = {"session_id": sid, "text": "", "tool_calls": [], "hook_events": [], "stop_reason": None, "events": []}
    tool_idx = {}
    try:
        for ev in resp["stream"]:
            kind = next(iter(ev.keys()))
            out["events"].append(kind)
            body = ev[kind]
            if kind == "contentBlockStart":
                tu = (body.get("start") or {}).get("toolUse")
                if tu:
                    tool_idx[body["contentBlockIndex"]] = {"name": tu.get("name"), "input": ""}
            elif kind == "contentBlockDelta":
                d = body.get("delta", {})
                if "text" in d:
                    out["text"] += d["text"]
                if "toolUse" in d and body["contentBlockIndex"] in tool_idx:
                    tool_idx[body["contentBlockIndex"]]["input"] += d["toolUse"].get("input", "")
            elif kind == "contentBlockStop":
                if body["contentBlockIndex"] in tool_idx:
                    t = tool_idx.pop(body["contentBlockIndex"])
                    out["tool_calls"].append({"name": t["name"], "input": t["input"]})
            elif kind == "hookEvent":
                out["hook_events"].append(body)
            elif kind == "messageStop":
                out["stop_reason"] = body.get("stopReason")
            elif kind in ("toolResult", "toolResultBlockStart", "toolResultBlockDelta"):
                out.setdefault("tool_results", []).append(body)
    except EventStreamError as e:  # e.g. the model hit its output limit: keep what streamed so far and say why
        out["error"] = str(e)[:300]
    if verbose:
        print(json.dumps({k: v for k, v in out.items() if k != "events"}, indent=1, default=str))
    return out


if __name__ == "__main__":
    run(" ".join(sys.argv[1:]))
