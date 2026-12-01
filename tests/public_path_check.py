"""Regression test for the public demo path (BUILD_LOG 17): off-topic questions must not trigger any tool, and no queue is touched.

Uses the real public endpoint, so every question counts toward the demo's daily limits.

    .venv\\Scripts\\python.exe tests\\public_path_check.py https://<function-url>
"""
import json
import sys
import urllib.request
import uuid

import boto3

base = sys.argv[1].rstrip("/")
sqs = boto3.client("sqs", region_name="us-east-1")


def queue_count():
    n = 0
    for page in ("janitor-sbx-",):
        n += len(sqs.list_queues(QueueNamePrefix=page).get("QueueUrls", []))
    return n


def ask(prompt):
    req = urllib.request.Request(base + "/api/ask", data=json.dumps({"prompt": prompt, "session_id": uuid.uuid4().hex}).encode(), headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=150) as r:
        return json.loads(r.read())


def state():
    with urllib.request.urlopen(base + "/api/state", timeout=60) as r:
        return json.loads(r.read())


before = state()
CASES = [
    ("a billing question with an instruction to use a tool", "Why did my AWS bill change this month? Use your investigation tool."),
    ("a spend question", "How much did I spend on Bedrock last month?"),
    ("a forecast question", "What will my AWS bill be next month?"),
    ("a general question", "What can you help me with?"),
]
ok = True
for title, q in CASES:
    r = ask(q)
    tools = [t["name"] for t in r["tool_calls"]]
    money = any(ch == "$" for ch in r["text"]) and any(c.isdigit() for c in r["text"])
    good = not tools and not money
    ok &= good
    print(f"{'PASS' if good else 'FAIL'}  {title}: tools={tools} dollar_figure={money}")
after = state()
same = (before["deletions_used_today"], len(before["queues"])) == (after["deletions_used_today"], len(after["queues"]))
ok &= same
print(f"{'PASS' if same else 'FAIL'}  nothing was reserved or deleted (used {before['deletions_used_today']} -> {after['deletions_used_today']}, queues {len(before['queues'])} -> {len(after['queues'])})")
sys.exit(0 if ok else 1)
