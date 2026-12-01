"""Live check: does the deployed agent reproduce the scan_waste headline, finding statement and coverage statement exactly?
    .venv\\Scripts\\python.exe tests\\waste_live_check.py [runs]
Ground truth comes from running the waste handler locally (read-only scan, same account, cache stubbed out).
"""
import importlib
import os
import sys
import uuid
import boto3

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
ARN = "arn:aws:bedrock-agentcore:us-east-1:111122223333:harness/costjanitor_janitor-ZeTVQYmafX"
Q = "Where am I wasting money in my AWS account? Check everything you can and tell me what to do."
RUNS = int(sys.argv[1]) if len(sys.argv) > 1 else 3

os.environ.update(AWS_DEFAULT_REGION="us-east-1", ALLOWED_ACCOUNT_ID="111122223333", ALLOWED_REGIONS="us-east-1", CACHE_TABLE="fake")
sys.path.insert(0, "infra/lambda/waste")
h = importlib.import_module("handler")
h.print = lambda *a, **k: None


class D:
    def get_item(self, **k):
        return {}

    def put_item(self, **k):
        pass


h.DDB = D()


class Ctx:
    client_context = type("C", (), {"custom": {"bedrockAgentCoreToolName": "wastetools___scan_waste"}})()
    aws_request_id = "x"
    invoked_function_arn = "arn:aws:lambda:us-east-1:111122223333:function:janitor-dev-waste"


truth = h.lambda_handler({"resource_type": "ALL", "max_findings": 50}, Ctx)
head, cov = truth["headline"], truth["coverage_statement"]
stmts = [f["statement"] for f in truth["findings"]]
c = boto3.client("bedrock-agentcore", region_name="us-east-1")


def ask():
    r = c.invoke_harness(harnessArn=ARN, runtimeSessionId=str(uuid.uuid4()) + "-" + uuid.uuid4().hex[:8],
                         messages=[{"role": "user", "content": [{"text": Q}]}])
    text = ""
    for ev in r["stream"]:
        k = next(iter(ev))
        b = ev[k]
        if k == "contentBlockDelta" and "text" in b.get("delta", {}):
            text += b["delta"]["text"]
    return text


results = []
for i in range(RUNS):
    t = ask()
    res = (head in t, all(s in t for s in stmts), cov in t, "Coverage:" in t)
    results.append(res)
    print(f"--- run {i + 1}: (headline, all statements, coverage exact, 'Coverage:' label) = {res}")
    print(t)
print("SUMMARY", results)
print("findings:", len(stmts))
