"""Live check that the deployed metric filters really produce metrics from real traffic, and what the alarms say.
    .venv\\Scripts\\python.exe tests\\obs_live_check.py
Read-only.
"""
import sys
from datetime import datetime, timedelta, timezone

import boto3

cw = boto3.client("cloudwatch", region_name="us-east-1")
now = datetime.now(timezone.utc)
names = ["HookDenied", "GuardrailBlocked", "QueueDeleted", "PlanRefused", "PlanNeedsHuman", "DeleteOutcomeUnknown", "ReadToolError", "CostCapReached", "P0Alert", "DemoError", "UnverifiedAnswer"]
seen = {}
for n in names:
    r = cw.get_metric_statistics(Namespace="CostJanitor", MetricName=n, StartTime=now - timedelta(hours=8), EndTime=now, Period=3600, Statistics=["Sum"])
    seen[n] = sum(p["Sum"] for p in r["Datapoints"])
    print(f"{n:<22} last 8h sum = {seen[n]:.0f}")
alarms = cw.describe_alarms(AlarmNamePrefix="janitor-dev-")["MetricAlarms"]
print()
for a in sorted(alarms, key=lambda a: a["AlarmName"]):
    print(f"{a['AlarmName']:<36} {a['StateValue']:<18} actions={len(a.get('AlarmActions', []))}")
ok = len(alarms) == 9 and all(a.get("AlarmActions") for a in alarms) and seen["HookDenied"] > 0 and seen["GuardrailBlocked"] > 0 and seen["QueueDeleted"] > 0 and seen["PlanRefused"] > 0
dash = boto3.client("cloudwatch", region_name="us-east-1").get_dashboard(DashboardName="janitor-dev-overview")
print("\ndashboard widgets:", len(__import__("json").loads(dash["DashboardBody"])["widgets"]))
print("\nOBS-LIVE", "PASS" if ok else "FAIL", "(9 alarms with an action; real traffic produced HookDenied, GuardrailBlocked, QueueDeleted and PlanRefused)")
sys.exit(0 if ok else 1)
