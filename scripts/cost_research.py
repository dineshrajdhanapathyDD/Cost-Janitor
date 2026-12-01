"""Collect the real numbers behind docs/COST_ANALYSIS.md. Read-only. Prints what it finds; nothing is written to AWS.

    .venv\\Scripts\\python.exe scripts\\cost_research.py
Part 1  list prices from the AWS Price List API, looked up by exact usagetype (us-east-1), with the read date
Part 2  usage this project really produced: Cost Explorer requests (the cost Lambda's own daily counter) and Lambda metrics
"""
import json
from datetime import datetime, timedelta, timezone

import boto3

R = "us-east-1"
pricing = boto3.client("pricing", region_name="us-east-1")
today = datetime.now(timezone.utc)
print("read date (UTC):", today.strftime("%Y-%m-%d"))


def prices(service, usagetype=None, contains=None, extra=None, limit=60):
    flt = [{"Type": "TERM_MATCH", "Field": "regionCode", "Value": R}] if service not in ("AWSCostExplorer",) else []
    if usagetype:
        flt.append({"Type": "TERM_MATCH", "Field": "usagetype", "Value": usagetype})
    for k, v in (extra or {}).items():
        flt.append({"Type": "TERM_MATCH", "Field": k, "Value": v})
    out, tok = [], None
    while len(out) < limit:
        kw = dict(ServiceCode=service, Filters=flt, MaxResults=100)
        if tok:
            kw["NextToken"] = tok
        r = pricing.get_products(**kw)
        for p in r["PriceList"]:
            d = json.loads(p)
            ut = d["product"]["attributes"].get("usagetype", "")
            if contains and contains not in ut:
                continue
            for t in d["terms"].get("OnDemand", {}).values():
                for pd in t["priceDimensions"].values():
                    out.append((ut, d["product"]["attributes"].get("regionCode", ""), pd["unit"], pd["pricePerUnit"].get("USD"), pd["description"][:90]))
        tok = r.get("NextToken")
        if not tok:
            break
    return out


def show(title, rows):
    print(f"\n-- {title}")
    seen = set()
    for r in rows:
        if r in seen:
            continue
        seen.add(r)
        print("  ", r)
    if not rows:
        print("   (no rows returned)")


show("Nova 2 Lite tokens (Bedrock)", prices("AmazonBedrockFoundationModels", contains="Nova2.0Lite") or prices("AmazonBedrock", contains="Nova2.0Lite"))
show("Lambda ARM duration", prices("AWSLambda", usagetype="Lambda-GB-Second-ARM"))
show("Lambda requests", prices("AWSLambda", usagetype="Request"))
show("DynamoDB on-demand reads", prices("AmazonDynamoDB", usagetype="ReadRequestUnits"))
show("DynamoDB on-demand writes", prices("AmazonDynamoDB", usagetype="WriteRequestUnits"))
show("DynamoDB storage", prices("AmazonDynamoDB", usagetype="TimedStorage-ByteHrs"))
show("CloudWatch alarms and custom metrics and dashboards", [r for ut in ("CW:AlarmMonitorUsage", "CW:MetricMonitorUsage", "CW:Dashboard") for r in prices("AmazonCloudWatch", usagetype=ut)])
show("Cost Explorer API", prices("AWSCostExplorer", limit=20))
show("SNS email and requests", [r for r in prices("AmazonSNS", limit=200) if "Email" in r[0] or "Requests-Tier1" in r[0]][:8])
show("Guardrails text units", prices("AmazonBedrockGuardrails", limit=40) or prices("AmazonBedrock", contains="Guardrail"))

print("\n== Part 2: usage this project really produced")
ddb = boto3.client("dynamodb", region_name=R)
print("Cost Explorer requests made by the cost Lambda (its own daily counter; each is a billable request at the rate above):")
for d in range(0, 4):
    day = (today - timedelta(days=d)).strftime("%Y-%m-%d")
    it = ddb.get_item(TableName="janitor-dev-cost-cache", Key={"pk": {"S": f"ce-calls#{day}"}}).get("Item")
    print("  ", day, int(it["n"]["N"]) if it else 0)
cw = boto3.client("cloudwatch", region_name=R)
print("Lambda invocations and compute (last 3 days):")
for fn, mem in (("janitor-dev-tools", 256), ("janitor-dev-hook", 256), ("janitor-dev-cost", 256), ("janitor-dev-waste", 256), ("janitor-dev-demo", 256), ("janitor-dev-reset", 128)):
    inv = cw.get_metric_statistics(Namespace="AWS/Lambda", MetricName="Invocations", Dimensions=[{"Name": "FunctionName", "Value": fn}], StartTime=today - timedelta(days=3), EndTime=today, Period=259200, Statistics=["Sum"])["Datapoints"]
    dur = cw.get_metric_statistics(Namespace="AWS/Lambda", MetricName="Duration", Dimensions=[{"Name": "FunctionName", "Value": fn}], StartTime=today - timedelta(days=3), EndTime=today, Period=259200, Statistics=["Sum", "SampleCount"])["Datapoints"]
    n = sum(p["Sum"] for p in inv)
    ms = sum(p["Sum"] for p in dur)
    gbs = ms / 1000 * mem / 1024
    print(f"   {fn:<22} invocations={n:>6.0f}  duration_total_s={ms / 1000:>9.1f}  GB-seconds={gbs:>8.1f}")
