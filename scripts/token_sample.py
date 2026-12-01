"""Measure the real model tokens, tool calls and time of three typical requests through the harness (3 agent requests).

    .venv\\Scripts\\python.exe scripts\\token_sample.py
The harness stream carries `metadata` events with the usage of every model call; this sums them per request.
"""
import json
import time
import uuid

import boto3
from botocore.config import Config

ARN = "arn:aws:bedrock-agentcore:us-east-1:111122223333:harness/costjanitor_janitor-ZeTVQYmafX"
c = boto3.client("bedrock-agentcore", region_name="us-east-1", config=Config(read_timeout=400))
PROMPTS = [
    ("plain question", "What can you help me with?"),
    ("list queues", "List the expired sandbox queues. Do not delete anything."),
    ("cost investigation", "Why has my AWS bill changed this month compared with last month?"),
    ("waste scan", "Where am I wasting money in my AWS account? Check everything you can and tell me what to do."),
]
rows = []
for name, p in PROMPTS:
    t0 = time.time()
    r = c.invoke_harness(harnessArn=ARN, runtimeSessionId=str(uuid.uuid4()) + "-" + uuid.uuid4().hex[:8], messages=[{"role": "user", "content": [{"text": p}]}])
    inp = out = calls = model_calls = 0
    for ev in r["stream"]:
        k = next(iter(ev))
        b = ev[k]
        if k == "metadata" and "usage" in b:
            inp += b["usage"].get("inputTokens", 0)
            out += b["usage"].get("outputTokens", 0)
            model_calls += 1
        if k == "contentBlockStart" and (b.get("start") or {}).get("toolUse"):
            calls += 1
    rows.append({"request": name, "input_tokens": inp, "output_tokens": out, "model_calls": model_calls, "tool_calls": calls, "seconds": round(time.time() - t0, 1)})
    print(json.dumps(rows[-1]), flush=True)
IN, OUT = 0.00033 / 1000, 0.00275 / 1000  # USD per token, Nova 2 Lite on-demand, us-east-1 (Price List read 2026-12-01)
for x in rows:
    x["model_cost_usd"] = round(x["input_tokens"] * IN + x["output_tokens"] * OUT, 5)
print(json.dumps(rows, indent=1))
