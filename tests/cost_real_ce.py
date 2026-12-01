"""Run the cost tools against the REAL Cost Explorer API using the developer's credentials (the cache table is faked).

Costs a few cents (Cost Explorer bills per request). Read-only. Saves the raw responses so docs can quote real results.

    .venv\\Scripts\\python.exe tests\\cost_real_ce.py
"""
import importlib
import json
import os
import sys
from datetime import timedelta

import boto3

acct = boto3.client("sts").get_caller_identity()["Account"]
os.environ.update(AWS_DEFAULT_REGION="us-east-1", ALLOWED_ACCOUNT_ID=acct, CACHE_TABLE="fake", DAILY_CE_CALL_CAP="20")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "infra", "lambda", "cost"))
h = importlib.import_module("handler")
h.print = lambda *a, **k: None


class FakeDDB:
    def __init__(self):
        self.i, self.n = {}, {}

    def get_item(self, TableName, Key, **kw):
        return {"Item": self.i[Key["pk"]["S"]]} if Key["pk"]["S"] in self.i else {}

    def put_item(self, TableName, Item):
        self.i[Item["pk"]["S"]] = Item

    def update_item(self, TableName, Key, **kw):
        self.n[Key["pk"]["S"]] = self.n.get(Key["pk"]["S"], 0) + 1


h.DDB = FakeDDB()
today = h._today()
iso = lambda dt: dt.isoformat()  # noqa: E731
first = today.replace(day=1)
prev_first = (first - timedelta(days=1)).replace(day=1)
out = {}
calls = [
    ("get_cost_summary", {"start_date": iso(first), "end_date": iso(today), "granularity": "DAILY"}),
    ("get_cost_summary", {"start_date": iso(prev_first), "end_date": iso(first), "granularity": "MONTHLY"}),
    ("get_service_costs", {"start_date": iso(prev_first), "end_date": iso(first), "top_n": 5}),
    ("get_regional_costs", {"start_date": iso(prev_first), "end_date": iso(first)}),
    ("compare_cost_periods", {"period_a_start": iso(prev_first), "period_a_end": iso(first), "period_b_start": iso(first), "period_b_end": iso(today), "top_n": 5}),
    ("get_cost_forecast", {"start_date": iso(today), "end_date": iso(today + timedelta(days=30)), "granularity": "MONTHLY"}),
    ("resolve_period", {"period": "LAST_MONTH"}),
    ("investigate_cost_change", {"current_period": "THIS_MONTH", "baseline_period": "LAST_MONTH_SAME_DAYS", "top_n": 5}),
]
for tool, args in calls:
    class Ctx:
        client_context = type("C", (), {"custom": {"bedrockAgentCoreToolName": f"costtools___{tool}"}})()
        aws_request_id = "real-ce-test"
        invoked_function_arn = f"arn:aws:lambda:us-east-1:{acct}:function:janitor-dev-cost"
    r = h.lambda_handler(args, Ctx)
    out[f"{tool}:{args.get('start_date') or args.get('period_a_start')}"] = r
    brief = {k: r.get(k) for k in ("kind", "total", "forecast_total", "includes_estimated", "error", "message", "periods_returned", "services_with_spend", "total_change", "headline", "period") if k in r}
    print(f"{tool:<22} {json.dumps(brief)}")
real_calls = sum(h.DDB.n.values())
print("real Cost Explorer requests made:", real_calls)
json.dump(out, open(os.path.join(os.path.dirname(__file__), "results", "cost_real_ce.json"), "w"), indent=2, default=str)
