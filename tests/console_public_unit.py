"""Tests that the PUBLIC console cannot serve real billing, and that owner mode exists only off Lambda (fake AWS clients).

    .venv\\Scripts\\python.exe tests\\console_public_unit.py
"""
import importlib
import json
import os
import re
import sys

ROOT = os.path.join(os.path.dirname(__file__), "..")
DEMO = os.path.join(ROOT, "infra", "lambda", "demo")
sys.path.insert(0, DEMO)
BASE_ENV = dict(AWS_REGION="us-east-1", AWS_DEFAULT_REGION="us-east-1", AWS_ACCESS_KEY_ID="x", AWS_SECRET_ACCESS_KEY="x",
                HARNESS_ARN="arn:aws:bedrock-agentcore:us-east-1:111122223333:harness/h", GATEWAY_URL="https://g.example/mcp", LIMITS_TABLE="t", PLANS_TABLE="p")
results = []


def check(cid, title, ok, ev=""):
    results.append(bool(ok))
    print(f"{cid} {'PASS' if ok else 'FAIL'}  {title}" + ("" if ok else f"\n      {json.dumps(ev, default=str)[:500]}"))


def load(in_lambda, owner_flag):
    for k in ("AWS_LAMBDA_FUNCTION_NAME", "OWNER_MODE"):
        os.environ.pop(k, None)
    os.environ.update(BASE_ENV)
    if in_lambda:
        os.environ["AWS_LAMBDA_FUNCTION_NAME"] = "janitor-dev-demo"
    if owner_flag:
        os.environ["OWNER_MODE"] = "1"
    sys.modules.pop("app", None)
    return importlib.import_module("app")


def ev(method, path, body=None):
    return {"requestContext": {"http": {"method": method, "path": path, "sourceIp": "203.0.113.9"}}, "body": json.dumps(body) if body is not None else ""}


class FakeStream:
    def __init__(self):
        self.kw = None

    def invoke_harness(self, **kw):
        self.kw = kw
        return {"stream": iter([{"contentBlockDelta": {"contentBlockIndex": 0, "delta": {"text": "ok"}}}, {"messageStop": {"stopReason": "end_turn"}}])}


# ---- public Lambda, with the owner flag set on purpose
app = load(in_lambda=True, owner_flag=True)
check("P1", "Inside Lambda, OWNER_MODE=1 is ignored", app.OWNER_MODE is False)
gw_calls = []
app._gateway_call = lambda *a, **k: gw_calls.append((a, k)) or {}
codes = []
for tool in ("get_cost_summary", "scan_waste", "investigate_cost_change", "list_queues", "delete_queue"):
    codes.append(app.lambda_handler(ev("POST", "/api/live", {"tool": tool, "args": {}}), None)["statusCode"])
check("P2", "/api/live is 404 for every tool on the public function and reaches no gateway call", codes == [404] * 5 and not gw_calls, [codes, gw_calls])
r = app.lambda_handler(ev("GET", "/api/sample"), None)
body = json.loads(r["body"])
check("P3", "/api/sample is labelled as sample data and contains the engines' output", r["statusCode"] == 200 and body["label"].startswith("SAMPLE DATA") and "waste_scan" in body["data"] and "cost_investigation" in body["data"], body["label"])
blob = r["body"]
check("P4", "The sample data contains no real account id", "111122223333" not in blob and "111122223333" in blob)
html = open(os.path.join(DEMO, "index.html"), encoding="utf-8").read()
check("P5", "The page has no real account id and no inline style attribute (the CSP forbids them)", "111122223333" not in html and not re.search(r'style\s*=\s*"', html))

# ---- audit sanitising on the public view
class FakeDDB:
    def query(self, **kw):
        def it(at, pid, actor, note):
            return {"at": {"N": str(at)}, "plan_id": {"S": pid}, "queue_name": {"S": "janitor-sbx-old-01"}, "from_state": {"S": "AWAITING_HUMAN"}, "to_state": {"S": "HUMAN_APPROVED"}, "actor": {"S": actor}, "note": {"S": note}}
        return {"Items": [it(1000, "plan-0123456789ab", "arn:aws:iam::111122223333:user/someone", "approved by 111122223333 via scripts"), it(1001, "plan-0123456789ab", "tool-lambda", "queue deleted")]}


app.ddb = FakeDDB()
a = json.loads(app.lambda_handler(ev("GET", "/api/audit"), None)["body"])
blob = json.dumps(a)
check("P6", "Public audit hides the approver ARN and account ids", "111122223333" not in blob and "arn:aws" not in blob and any(e["actor"] == "human approver" for e in a["events"]) and a["owner_view"] is False, a["events"])
check("P7", "Public audit never shows a usable plan id (only a short label)", all("plan-0123456789ab" not in e["plan_id"] and "..." in e["plan_id"] for e in a["events"]), [e["plan_id"] for e in a["events"]])
fs = FakeStream()
app.agent = fs
app._take = lambda k, n: 1
app._global_left = lambda: 200
app.lambda_handler(ev("POST", "/api/ask", {"prompt": "What did I spend last month?", "session_id": "a" * 20}), None)
tools = fs.kw.get("allowedTools", [])
check("P8", "A public question gets only the three cleanup tools and the public prompt", sorted(tools) == sorted(["@gateway/janitortools___list_queues", "@gateway/janitortools___plan_deletion", "@gateway/janitortools___delete_queue"]) and "systemPrompt" in fs.kw, fs.kw.get("allowedTools"))

# ---- owner mode off Lambda
app = load(in_lambda=False, owner_flag=True)
check("P9", "Outside Lambda with OWNER_MODE=1, owner mode is on", app.OWNER_MODE is True)
fs = FakeStream()
app.agent = fs
app.lambda_handler(ev("POST", "/api/ask", {"prompt": "hello", "session_id": "b" * 20}), None)
check("P10", "Owner mode does not override tools or prompt (the harness's own full set applies) and is not rate limited", "allowedTools" not in fs.kw and "systemPrompt" not in fs.kw, list(fs.kw))
app._gateway_call = lambda tool, args, target="janitortools", timeout=25: {"result": {"content": [{"text": json.dumps({"tool": tool, "target": target})}]}}
ok = json.loads(app.lambda_handler(ev("POST", "/api/live", {"tool": "scan_waste", "args": {}}), None)["body"])
bad = [app.lambda_handler(ev("POST", "/api/live", {"tool": t, "args": {}}), None)["statusCode"] for t in ("delete_queue", "plan_deletion", "rm -rf", "")]
check("P11", "Owner /api/live reaches read-only tools on the right target and refuses cleanup and unknown tools", ok == {"tool": "scan_waste", "target": "wastetools"} and bad == [400] * 4, [ok, bad])
print(f"\n{sum(results)}/{len(results)} passed")
sys.exit(0 if all(results) else 1)
