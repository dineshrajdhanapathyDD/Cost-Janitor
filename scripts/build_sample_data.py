"""Build infra/lambda/demo/sample_data.json: the Cost Explorer and Waste Detection sections of the PUBLIC console.

The public page must never show this account's real billing, so it shows output of the REAL cost and waste engines
(infra/lambda/cost/handler.py and infra/lambda/waste/handler.py) run over a small invented account. The inputs are made up;
the arithmetic, wording, rules and structure are the shipped code's. The console labels this data as a sample.

    .venv\\Scripts\\python.exe scripts\\build_sample_data.py
"""
import importlib.util
import json
import os
import sys
from datetime import date, datetime, timedelta, timezone

ROOT = os.path.join(os.path.dirname(__file__), "..")
os.environ.update(AWS_DEFAULT_REGION="us-east-1", AWS_REGION="us-east-1", ALLOWED_ACCOUNT_ID="111122223333", ALLOWED_REGIONS="us-east-1", CACHE_TABLE="fake", DAILY_CE_CALL_CAP="200")


def load(name, rel):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, "infra", "lambda", rel, "handler.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    m.print = lambda *a, **k: None
    return m


cost = load("cost_handler", "cost")
waste = load("waste_handler", "waste")


# ------------------------------------------------------------------------------------------ cost engine over an invented account
class DDBStub:
    def __init__(self):
        self.i, self.n = {}, {}

    def get_item(self, TableName, Key, **kw):
        it = self.i.get(Key["pk"]["S"])
        return {"Item": it} if it else {}

    def put_item(self, TableName, Item):
        self.i[Item["pk"]["S"]] = Item

    def update_item(self, TableName, Key, **kw):
        self.n[Key["pk"]["S"]] = self.n.get(Key["pk"]["S"], 0) + 1


def grp(amounts, est=False):
    return {"TimePeriod": {"Start": "x", "End": "y"}, "Estimated": est, "Total": {},
            "Groups": [{"Keys": [k], "Metrics": {"UnblendedCost": {"Amount": str(v), "Unit": "USD"}}} for k, v in amounts.items()]}


def tot(v, start):
    return {"TimePeriod": {"Start": start, "End": start}, "Estimated": False, "Groups": [], "Total": {"UnblendedCost": {"Amount": str(v), "Unit": "USD"}}}


class CEStub:
    def __init__(self):
        self.data = {}

    def get_cost_and_usage(self, **kw):
        gb = kw["GroupBy"][0]["Key"] if kw.get("GroupBy") else None
        if kw["Granularity"] == "DAILY":
            gb = "DAILY"
        return {"ResultsByTime": self.data[(gb, kw["TimePeriod"]["Start"])]}

    def get_cost_forecast(self, **kw):
        return {"Total": {"Amount": "2.7", "Unit": "USD"}, "ForecastResultsByTime": [{"TimePeriod": kw["TimePeriod"], "MeanValue": "2.7"}]}


class CostCtx:
    def __init__(self, tool):
        self.client_context = type("C", (), {"custom": {"bedrockAgentCoreToolName": f"costtools___{tool}"}})()
        self.aws_request_id = "sample"
        self.invoked_function_arn = "arn:aws:lambda:us-east-1:111122223333:function:janitor-dev-cost"


def ccall(tool, args):
    return cost.lambda_handler(args, CostCtx(tool))


TODAY = date(2026, 11, 30)
BASE, CUR = "2026-10-01", "2026-11-01"
cost._today = lambda: TODAY
cost.DDB, cost.CE = DDBStub(), CEStub()
cost.CE.data = {
    ("SERVICE", BASE): [grp({"Amazon EC2": 29.0, "Amazon ECS": 8.7, "Amazon S3": 2.9, "AWS Lambda": 1.0})],
    ("SERVICE", CUR): [grp({"Amazon EC2": 58.0, "Amazon Bedrock": 14.5, "Amazon S3": 2.9, "AWS Lambda": 1.1})],
    ("DAILY", CUR): [tot(v, f"2026-11-{i + 1:02d}") for i, v in enumerate([2.0] * 20 + [30.0] + [2.0] * 8)],
    ("USAGE_TYPE", BASE): [grp({"BoxUsage:m5.large": 29.0, "DataTransfer-Out": 1.0})],
    ("USAGE_TYPE", CUR): [grp({"BoxUsage:m5.large": 58.0, "DataTransfer-Out": 1.5})],
    ("RECORD_TYPE", BASE): [grp({"Usage": 41.6, "Credit": -10.0})],
    ("RECORD_TYPE", CUR): [grp({"Usage": 76.5, "Credit": -20.0})],
    ("REGION", CUR): [grp({"us-east-1": 61.2, "eu-west-1": 11.3, "ap-south-1": 4.0})],
}
sample = {}
sample["cost_summary"] = ccall("get_cost_summary", {"start_date": "2026-11-01", "end_date": "2026-11-30", "granularity": "MONTHLY"})
sample["cost_services"] = ccall("get_service_costs", {"start_date": "2026-11-01", "end_date": "2026-11-30", "top_n": 10})
sample["cost_regions"] = ccall("get_regional_costs", {"start_date": "2026-11-01", "end_date": "2026-11-30"})
sample["cost_forecast"] = ccall("get_cost_forecast", {"start_date": "2026-11-30", "end_date": "2026-12-01", "granularity": "MONTHLY"})
sample["cost_investigation"] = ccall("investigate_cost_change", {"current_period": "THIS_MONTH", "baseline_period": "LAST_MONTH_SAME_DAYS", "top_n": 5})
sample["cost_period"] = ccall("resolve_period", {"period": "THIS_MONTH"})

# ------------------------------------------------------------------------------------------ waste engine over an invented account
NOW = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
waste._now = lambda: NOW
waste._today = lambda: NOW.date()


def ago(d):
    return NOW - timedelta(days=d)


class PricingStub:
    EBS = {"gp3": 0.08, "gp2": 0.10}
    INST = {"t3.micro": 0.0104, "m5.large": 0.096}

    def get_products(self, ServiceCode, Filters, MaxResults):
        f = {x["Field"]: x["Value"] for x in Filters}
        p = None
        if ServiceCode == "AmazonEC2" and f.get("productFamily") == "Storage":
            p = self.EBS.get(f.get("volumeApiName"))
        elif ServiceCode == "AmazonEC2" and f.get("productFamily") == "Storage Snapshot":
            p = 0.05
        elif ServiceCode == "AmazonVPC" and f.get("usagetype") == "USE1-PublicIPv4:IdleAddress":
            p = 0.005
        elif ServiceCode == "AmazonEC2" and "instanceType" in f:
            p = self.INST.get(f["instanceType"])
        if p is None:
            return {"PriceList": []}
        return {"PriceList": [json.dumps({"terms": {"OnDemand": {"t": {"priceDimensions": {"d": {"pricePerUnit": {"USD": str(p)}}}}}}})]}


class EC2Stub:
    addresses = [{"AllocationId": "eipalloc-0a1b", "PublicIp": "203.0.113.5", "Domain": "vpc", "Tags": [{"Key": "Owner", "Value": "team-data"}]}]
    volumes = [{"VolumeId": "vol-0c2d", "Size": 200, "VolumeType": "gp3", "State": "available", "CreateTime": ago(75), "Encrypted": True, "Tags": [{"Key": "Owner", "Value": "team-web"}]},
               {"VolumeId": "vol-0e3f", "Size": 50, "VolumeType": "gp3", "State": "in-use", "CreateTime": ago(200), "Encrypted": True, "Tags": []}]
    snapshots = [{"SnapshotId": "snap-0d4e", "VolumeSize": 300, "StartTime": ago(260), "VolumeId": "vol-gone", "State": "completed", "Tags": [], "Description": ""}]
    instances = [{"InstanceId": "i-0idle", "InstanceType": "m5.large", "LaunchTime": ago(90), "Tags": [{"Key": "Owner", "Value": "team-ml"}], "PlatformDetails": "Linux/UNIX"}]

    def describe_addresses(self):
        return {"Addresses": self.addresses}

    def describe_volumes(self, Filters=None):
        vs = self.volumes
        if Filters:
            vs = [v for v in vs if v["State"] in Filters[0]["Values"]]
        return {"Volumes": vs}

    def describe_snapshots(self, OwnerIds):
        return {"Snapshots": self.snapshots}

    def describe_images(self, Owners):
        return {"Images": []}

    def describe_instances(self, Filters):
        return {"Reservations": [{"Instances": self.instances}]}


class CWStub:
    def get_metric_statistics(self, Namespace, MetricName, Dimensions, StartTime, EndTime, Period, Statistics):
        if MetricName == "CPUUtilization":
            return {"Datapoints": [{"Timestamp": ago(i), "Average": 1.5, "Maximum": 8.0, "Sum": 0} for i in range(14)]}
        return {"Datapoints": [{"Timestamp": ago(i), "Average": 0, "Maximum": 0, "Sum": 100000.0} for i in range(14)]}


class SQSStub:
    q = {"janitor-sbx-old-01": {"Lifecycle": "sandbox", "ExpiresOn": "2026-10-01"}, "janitor-sbx-old-02": {"Lifecycle": "sandbox", "ExpiresOn": "2026-10-15"},
         "janitor-sbx-keep": {"Lifecycle": "sandbox", "ExpiresOn": "2026-10-01", "Keep": "true"}}

    def list_queues(self, QueueNamePrefix, MaxResults):
        return {"QueueUrls": [f"https://sqs.us-east-1.amazonaws.com/111122223333/{n}" for n in self.q]}

    def list_queue_tags(self, QueueUrl):
        return {"Tags": self.q[QueueUrl.rsplit("/", 1)[-1]]}


waste.DDB, waste.PRICING, waste.SQS = DDBStub(), PricingStub(), SQSStub()
waste._clients[("ec2", "us-east-1")] = EC2Stub()
waste._clients[("cw", "us-east-1")] = CWStub()


class WasteCtx:
    client_context = type("C", (), {"custom": {"bedrockAgentCoreToolName": "wastetools___scan_waste"}})()
    aws_request_id = "sample"
    invoked_function_arn = "arn:aws:lambda:us-east-1:111122223333:function:janitor-dev-waste"


sample["waste_scan"] = waste.lambda_handler({"resource_type": "ALL", "max_findings": 20}, WasteCtx)

for k, v in sample.items():
    if "error" in v:
        sys.exit(f"sample {k} failed: {v}")

out = {"label": "SAMPLE DATA. Output of this project's real cost and waste engines over an invented account. It is not this account's data.",
       "generated_for_day": TODAY.isoformat(), "data": sample}
path = os.path.join(ROOT, "infra", "lambda", "demo", "sample_data.json")
with open(path, "w", encoding="utf-8") as f:
    json.dump(out, f, indent=1)
print("wrote", path, len(json.dumps(out)), "bytes")
print("waste headline:", sample["waste_scan"]["headline"])
print("investigation headline:", sample["cost_investigation"]["headline"])
