"""Run the waste scan against the REAL account with the developer's credentials (price cache faked). Read-only and free.

    .venv\\Scripts\\python.exe tests\\waste_real.py
"""
import importlib
import json
import os
import sys

import boto3

acct = boto3.client("sts").get_caller_identity()["Account"]
os.environ.update(AWS_DEFAULT_REGION="us-east-1", ALLOWED_ACCOUNT_ID=acct, ALLOWED_REGIONS="us-east-1", CACHE_TABLE="fake")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "infra", "lambda", "waste"))
h = importlib.import_module("handler")
h.print = lambda *a, **k: None


class FakeDDB:
    def __init__(self):
        self.i = {}

    def get_item(self, TableName, Key, **kw):
        return {"Item": self.i[Key["pk"]["S"]]} if Key["pk"]["S"] in self.i else {}

    def put_item(self, TableName, Item):
        self.i[Item["pk"]["S"]] = Item


h.DDB = FakeDDB()


class Ctx:
    client_context = type("C", (), {"custom": {"bedrockAgentCoreToolName": "wastetools___scan_waste"}})()
    aws_request_id = "real-test"
    invoked_function_arn = f"arn:aws:lambda:us-east-1:{acct}:function:janitor-dev-waste"


out = {}
for rtype in ("ALL",):
    r = h.lambda_handler({"resource_type": rtype, "max_findings": 50}, Ctx)
    out[rtype] = r
    print(json.dumps({k: r.get(k) for k in ("error", "message", "findings_total", "findings_by_priority", "total_estimated_monthly_savings", "savings_unknown_count", "regions_scanned")}))
    print("inspected:", r.get("coverage", {}).get("inspected"))
    print("skipped:", [(s["type"], s["resource"], s["reason"][:70]) for s in r.get("coverage", {}).get("skipped", [])])
    print("errors:", r.get("coverage", {}).get("errors"))
    for f in r.get("findings", []):
        print(" -", f["recommendation"]["priority"], f["resource_type"], f["resource_id"], "| savings", f["estimated_monthly_savings"]["amount"], f["estimated_monthly_savings"]["kind"], "| conf", f["confidence"], "| exec", f["recommendation"]["currently_executable"])
json.dump(out, open(os.path.join(os.path.dirname(__file__), "results", "waste_real.json"), "w"), indent=2, default=str)
