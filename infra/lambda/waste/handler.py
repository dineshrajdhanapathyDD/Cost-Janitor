"""Cost Janitor, waste detection and recommendations. READ-ONLY. Called by AgentCore Gateway as a Lambda target.

Tool: scan_waste(resource_type, max_findings).

Design rules (RULES.md R1 to R15):
  * Own role. It can describe EC2 resources (in the allowed regions only, enforced by IAM), read CloudWatch metrics, read AWS
    prices, and list SQS sandbox queues. It cannot change, stop, delete or release anything, and it cannot read billing.
  * Findings come from rules written below, with the thresholds published in every response. The model explains them; it does
    not decide them.
  * Savings are computed from AWS list prices (Price List API) and the resource's own size or instance type. When a price or
    an input is missing the savings figure is null, never a guess. Each figure says how it was derived and whether it is an
    estimate or an upper bound.
  * Nothing here is executable except expired sandbox SQS queues, which are handed to the existing governed cleanup workflow.
  * Tags and names are untrusted. Only a fixed list of tag keys is shown, and values are filtered.
"""
import hashlib
import json
import os
import re
import time
from datetime import datetime, timedelta, timezone

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

ACCOUNT_ID = os.environ["ALLOWED_ACCOUNT_ID"]
REGIONS = [r.strip() for r in os.environ.get("ALLOWED_REGIONS", "us-east-1").split(",") if r.strip()]
CACHE_TABLE = os.environ["CACHE_TABLE"]
SQS_PREFIX = os.environ.get("SQS_PREFIX", "janitor-sbx-")

HOURS_PER_MONTH = 730
SNAPSHOT_MIN_AGE_DAYS = 90
VOLUME_MIN_AGE_DAYS = 7
VOLUME_MEDIUM_AGE_DAYS = 30
SNAPSHOT_MEDIUM_AGE_DAYS = 180
IDLE_WINDOW_DAYS = 14
MIN_DATAPOINTS = 10
IDLE_CPU_AVG, IDLE_CPU_MAX, IDLE_NET_BYTES_PER_DAY = 5.0, 20.0, 5 * 1024 * 1024
UNDER_CPU_AVG, UNDER_CPU_MAX = 20.0, 40.0
P1_MIN_SAVINGS, P2_MIN_SAVINGS = 20.0, 1.0
MAX_INSTANCES = 40
SHOWN_TAGS = ("Owner", "Project", "Environment", "Team", "CostCenter", "Name")
SAFE_VALUE = re.compile(r"^[A-Za-z0-9 ._:@/+-]{1,60}$")
TYPES = ("ALL", "ELASTIC_IPS", "EBS_VOLUMES", "EBS_SNAPSHOTS", "EC2_INSTANCES", "SQS_QUEUES")
PRICING_LOCATION = {"us-east-1": ("US East (N. Virginia)", "USE1")}

CFG = Config(retries={"max_attempts": 3, "mode": "standard"}, read_timeout=20)
DDB = boto3.client("dynamodb")
PRICING = boto3.client("pricing", region_name="us-east-1", config=CFG)
SQS = boto3.client("sqs", config=CFG)
_clients = {}


class Invalid(Exception):
    pass


def _today():
    return datetime.now(timezone.utc).date()


def _now():
    return datetime.now(timezone.utc)


def _ec2(region):
    return _clients.setdefault(("ec2", region), boto3.client("ec2", region_name=region, config=CFG))


def _cw(region):
    return _clients.setdefault(("cw", region), boto3.client("cloudwatch", region_name=region, config=CFG))


# ------------------------------------------------------------------------------------------ safe output helpers
def _tags(raw):
    """Fixed tag keys only, values filtered. Free-text tags are the prompt injection channel, so they are never returned."""
    d = {t["Key"]: t["Value"] for t in (raw or []) if "Key" in t}
    shown = {k: (d[k] if SAFE_VALUE.match(d[k]) else "[redacted]") for k in SHOWN_TAGS if k in d}
    hidden = len([k for k in d if k not in SHOWN_TAGS and not k.startswith("aws:")])
    return shown, hidden, d


def _age_days(ts):
    return (_now() - ts).days


# ------------------------------------------------------------------------------------------ prices (AWS Price List API)
def _cached_price(key, fetch):
    try:
        r = DDB.get_item(TableName=CACHE_TABLE, Key={"pk": {"S": key}}).get("Item")
        if r and int(r["expires_at"]["N"]) > time.time():
            return json.loads(r["body"]["S"])
    except ClientError:
        pass
    try:
        val = fetch()
    except (ClientError, KeyError, ValueError, IndexError):
        return None
    if val is not None:
        try:
            DDB.put_item(TableName=CACHE_TABLE, Item={"pk": {"S": key}, "body": {"S": json.dumps(val)}, "expires_at": {"N": str(int(time.time()) + 86400)}})
        except ClientError:
            pass
    return val


def _price_query(service, filters):
    r = PRICING.get_products(ServiceCode=service, Filters=[{"Type": "TERM_MATCH", "Field": k, "Value": v} for k, v in filters], MaxResults=10)
    prices = set()
    for item in r["PriceList"]:
        for term in json.loads(item)["terms"].get("OnDemand", {}).values():
            for dim in term["priceDimensions"].values():
                prices.add(float(dim["pricePerUnit"]["USD"]))
    positive = sorted(p for p in prices if p > 0)
    if len(positive) != 1:  # none, or ambiguous: do not guess
        return None
    return {"usd": positive[0], "source": "AWS Price List API (on-demand list price)"}


def _loc(region):
    return PRICING_LOCATION.get(region)


def price_ebs(region, vtype):
    loc = _loc(region)
    if not loc or vtype not in ("gp2", "gp3", "io1", "io2", "st1", "sc1", "standard"):
        return None
    p = _cached_price(f"price#ebs#{region}#{vtype}", lambda: _price_query("AmazonEC2", [("location", loc[0]), ("productFamily", "Storage"), ("volumeApiName", vtype)]))
    return dict(p, unit="USD per GB-month") if p else None


def price_snapshot(region):
    loc = _loc(region)
    if not loc:
        return None
    p = _cached_price(f"price#snap#{region}", lambda: _price_query("AmazonEC2", [("location", loc[0]), ("productFamily", "Storage Snapshot"), ("usagetype", "EBS:SnapshotUsage")]))
    return dict(p, unit="USD per GB-month (standard tier, full size)") if p else None


def price_eip(region):
    loc = _loc(region)
    if not loc:
        return None
    p = _cached_price(f"price#eip#{region}", lambda: _price_query("AmazonVPC", [("usagetype", f"{loc[1]}-PublicIPv4:IdleAddress")]))
    return dict(p, unit="USD per idle address per hour") if p else None


def price_ec2(region, itype, linux):
    loc = _loc(region)
    if not loc or not linux:
        return None
    p = _cached_price(f"price#ec2#{region}#{itype}", lambda: _price_query("AmazonEC2", [("location", loc[0]), ("instanceType", itype), ("operatingSystem", "Linux"), ("tenancy", "Shared"), ("preInstalledSw", "NA"), ("capacitystatus", "Used")]))
    return dict(p, unit="USD per instance hour (Linux, on-demand)") if p else None


# ------------------------------------------------------------------------------------------ finding construction
def _savings(amount, kind, basis):
    if amount is None:
        return {"amount": None, "kind": "unknown", "basis": basis}
    return {"amount": round(amount, 2), "kind": kind, "basis": basis}


def _priority(sav, confidence, rightsizing=False):
    amt = sav["amount"]
    if amt is not None and amt >= P1_MIN_SAVINGS and confidence in ("MEDIUM", "HIGH"):
        return "P1"
    if amt is not None and amt >= P2_MIN_SAVINGS:
        return "P2"
    if amt is None and rightsizing and confidence in ("MEDIUM", "HIGH"):
        return "P2"
    return "P3"


def _finding(**kw):
    sav = kw["estimated_monthly_savings"]
    executable = kw.get("currently_executable", False)
    f = {
        "id": f"{kw['resource_type']}:{kw['resource_id']}", "resource_id": kw["resource_id"], "resource_type": kw["resource_type"],
        "account": ACCOUNT_ID, "region": kw["region"], "ownership_tags": kw["tags"], "other_tags_hidden": kw["hidden_tags"], "state": kw["state"],
        "observation": kw["observation"], "evidence": kw["evidence"], "potential_monthly_cost": kw["potential_monthly_cost"],
        "estimated_monthly_savings": sav, "confidence": kw["confidence"], "confidence_reasons": kw["confidence_reasons"],
        "recommendation": {
            "priority": _priority(sav, kw["confidence"], kw.get("rightsizing", False)), "finding": kw["finding"],
            "recommended_action": kw["action"], "operational_risk": kw["risk"], "risk_reason": kw["risk_reason"],
            "human_approval_required": True if not executable else True, "currently_executable": executable,
            "execution_path": kw.get("execution_path", "none: recommendation only. A person must act in the AWS console or CLI."),
        },
        "cleanup_permitted": executable,
    }
    return f


# ------------------------------------------------------------------------------------------ scanners
def scan_eips(region, cov):
    out = []
    addrs = _ec2(region).describe_addresses().get("Addresses", [])
    cov["inspected"]["ELASTIC_IPS"] += len(addrs)
    price = price_eip(region)
    for a in addrs:
        if a.get("AssociationId") or a.get("InstanceId") or a.get("NetworkInterfaceId"):
            continue
        shown, hidden, _ = _tags(a.get("Tags"))
        cost = price["usd"] * HOURS_PER_MONTH if price else None
        basis = (f"${price['usd']} per idle address per hour x {HOURS_PER_MONTH} hours ({price['source']})" if price else "no price available for this region")
        out.append(_finding(
            resource_id=a.get("AllocationId", "unknown"), resource_type="ELASTIC_IP", region=region, tags=shown, hidden_tags=hidden, state="not associated",
            observation="State at scan time. EC2 does not record since when an address has been unassociated.",
            evidence=[f"The address is allocated ({a.get('Domain', 'vpc')}) and not associated with an instance or network interface."],
            potential_monthly_cost=None if cost is None else round(cost, 2), estimated_monthly_savings=_savings(cost, "estimate", basis),
            confidence="MEDIUM", confidence_reasons=["unassociated right now", "how long it has been unassociated is unknown"],
            finding="An Elastic IP address is allocated but not attached to anything.",
            action="Confirm nothing depends on this address (DNS records, partner allow-lists), then release it.", risk="MEDIUM",
            risk_reason="Releasing is irreversible: the specific address cannot be recovered, and external systems may still point at it."))
    return out


def scan_volumes(region, cov, snaps):
    out = []
    vols = _ec2(region).describe_volumes(Filters=[{"Name": "status", "Values": ["available"]}]).get("Volumes", [])
    cov["inspected"]["EBS_VOLUMES"] += len(vols)
    by_vol = {}
    for s in snaps:
        by_vol.setdefault(s.get("VolumeId"), []).append(s)
    for v in vols:
        age = _age_days(v["CreateTime"])
        if age < VOLUME_MIN_AGE_DAYS:
            cov["skipped"].append({"type": "EBS_VOLUMES", "resource": v["VolumeId"], "reason": f"created {age} days ago; volumes under {VOLUME_MIN_AGE_DAYS} days are often still being set up"})
            continue
        shown, hidden, _ = _tags(v.get("Tags"))
        size, vtype = v.get("Size", 0), v.get("VolumeType", "unknown")
        price = price_ebs(region, vtype)
        cost = price["usd"] * size if price else None
        basis = (f"{size} GB x ${price['usd']} per GB-month ({price['source']})" + ("; excludes provisioned IOPS and throughput charges, so the real cost is higher" if vtype in ("io1", "io2", "gp3") else "")
                 if price else f"no price available for volume type {vtype}")
        mine = by_vol.get(v["VolumeId"], [])
        recent = [s for s in mine if _age_days(s["StartTime"]) <= 30]
        risk = "LOW" if recent else "HIGH"
        reason = (f"{len(recent)} snapshot(s) of this volume from the last 30 days exist" if recent else "no snapshot from the last 30 days exists, so deleting it would lose its data")
        conf = "MEDIUM" if age >= VOLUME_MEDIUM_AGE_DAYS else "LOW"
        out.append(_finding(
            resource_id=v["VolumeId"], resource_type="EBS_VOLUME", region=region, tags=shown, hidden_tags=hidden, state="available (not attached)",
            observation=f"Not attached at scan time; created {age} days ago. EC2 does not record when it was detached (CloudTrail would).",
            evidence=[f"{size} GB {vtype} volume in state 'available'.", f"Encrypted: {bool(v.get('Encrypted'))}.", reason.capitalize() + "."],
            potential_monthly_cost=None if cost is None else round(cost, 2), estimated_monthly_savings=_savings(cost, "estimate", basis),
            confidence=conf, confidence_reasons=["unattached right now", "the time it has been unattached is unknown" + ("" if age >= VOLUME_MEDIUM_AGE_DAYS else f"; volume is only {age} days old")],
            finding="An EBS volume is not attached to any instance.",
            action="Ask the owner. If it is not needed, snapshot it first (unless a recent snapshot exists), then delete it.", risk=risk, risk_reason=reason))
    return out


def scan_snapshots(region, cov, snaps, vol_ids, image_snaps):
    out = []
    price = price_snapshot(region)
    cov["inspected"]["EBS_SNAPSHOTS"] += len(snaps)
    for s in snaps:
        age = _age_days(s["StartTime"])
        if age < SNAPSHOT_MIN_AGE_DAYS:
            continue
        sid = s["SnapshotId"]
        shown, hidden, raw = _tags(s.get("Tags"))
        if sid in image_snaps:
            cov["skipped"].append({"type": "EBS_SNAPSHOTS", "resource": sid, "reason": f"used by AMI {image_snaps[sid]}"})
            continue
        if any(k.startswith("aws:backup") for k in raw) or "AWS Backup" in (s.get("Description") or ""):
            cov["skipped"].append({"type": "EBS_SNAPSHOTS", "resource": sid, "reason": "managed by AWS Backup"})
            continue
        size = s.get("VolumeSize", 0)
        cost = price["usd"] * size if price else None
        basis = (f"{size} GB x ${price['usd']} per GB-month ({price['source']}). UPPER BOUND: snapshots are incremental, so the stored size is usually smaller than the volume size."
                 if price else "no price available for this region")
        source_gone = s.get("VolumeId") not in vol_ids
        conf = "MEDIUM" if (source_gone and age >= SNAPSHOT_MEDIUM_AGE_DAYS) else "LOW"
        out.append(_finding(
            resource_id=sid, resource_type="EBS_SNAPSHOT", region=region, tags=shown, hidden_tags=hidden, state=s.get("State", "completed"),
            observation=f"Created {age} days ago.",
            evidence=[f"Snapshot of a {size} GB volume, {age} days old.", "The source volume no longer exists." if source_gone else "The source volume still exists.",
                      "Not used by any AMI owned by this account.", "Not managed by AWS Backup."],
            potential_monthly_cost=None if cost is None else round(cost, 2), estimated_monthly_savings=_savings(cost, "upper_bound", basis),
            confidence=conf, confidence_reasons=[f"older than {SNAPSHOT_MIN_AGE_DAYS} days", "source volume gone" if source_gone else "source volume still exists", "retention requirements are unknown"],
            finding="An old EBS snapshot is not used by an AMI or AWS Backup.",
            action="Check the owner's retention or compliance needs. If there are none, delete it, or move rarely used snapshots to the archive tier.", risk="MEDIUM",
            risk_reason="A snapshot may be the only restore point for data that no longer exists elsewhere."))
    return out


def _metric(region, name, iid, stats, days):
    end = _now()
    r = _cw(region).get_metric_statistics(Namespace="AWS/EC2", MetricName=name, Dimensions=[{"Name": "InstanceId", "Value": iid}],
                                          StartTime=end - timedelta(days=days), EndTime=end, Period=86400, Statistics=stats)
    return r.get("Datapoints", [])


def scan_instances(region, cov):
    out = []
    res = _ec2(region).describe_instances(Filters=[{"Name": "instance-state-name", "Values": ["running"]}])
    instances = [i for r in res.get("Reservations", []) for i in r.get("Instances", [])]
    cov["inspected"]["EC2_INSTANCES"] += len(instances)
    for n, i in enumerate(instances):
        iid = i["InstanceId"]
        if n >= MAX_INSTANCES:
            cov["skipped"].append({"type": "EC2_INSTANCES", "resource": iid, "reason": f"over the scan limit of {MAX_INSTANCES} instances"})
            continue
        up = _age_days(i["LaunchTime"])
        if up < IDLE_WINDOW_DAYS:
            cov["skipped"].append({"type": "EC2_INSTANCES", "resource": iid, "reason": f"running for {up} days; {IDLE_WINDOW_DAYS} days are needed to judge utilization"})
            continue
        cpu = _metric(region, "CPUUtilization", iid, ["Average", "Maximum"], IDLE_WINDOW_DAYS)
        if len(cpu) < MIN_DATAPOINTS:
            cov["skipped"].append({"type": "EC2_INSTANCES", "resource": iid, "reason": f"only {len(cpu)} days of CPU data; {MIN_DATAPOINTS} are needed"})
            continue
        net = {}
        for m in ("NetworkIn", "NetworkOut"):
            for p in _metric(region, m, iid, ["Sum"], IDLE_WINDOW_DAYS):
                net[p["Timestamp"]] = net.get(p["Timestamp"], 0.0) + p["Sum"]
        avg_net = (sum(net.values()) / len(net)) if net else 0.0
        max_avg = max(p["Average"] for p in cpu)
        max_max = max(p["Maximum"] for p in cpu)
        mean_avg = sum(p["Average"] for p in cpu) / len(cpu)
        idle = max_avg < IDLE_CPU_AVG and max_max < IDLE_CPU_MAX and avg_net < IDLE_NET_BYTES_PER_DAY
        under = (not idle) and max_avg < UNDER_CPU_AVG and max_max < UNDER_CPU_MAX
        if not (idle or under):
            continue
        shown, hidden, raw = _tags(i.get("Tags"))
        itype = i.get("InstanceType", "unknown")
        linux = (i.get("PlatformDetails") or "Linux/UNIX").startswith("Linux")
        price = price_ec2(region, itype, linux)
        evidence = [f"CPU over the last {len(cpu)} days: highest daily average {max_avg:.1f}%, highest daily peak {max_max:.1f}%, mean {mean_avg:.1f}%.",
                    f"Network: about {avg_net / 1024 / 1024:.2f} MB per day in and out.",
                    "CPU and network are the only signals used. Memory, disk, application load and scheduled jobs are not visible to this scan."]
        managed = "aws:autoscaling:groupName" in raw
        if managed:
            evidence.append("The instance belongs to an Auto Scaling group; change the group, not the instance.")
        if idle:
            cost = price["usd"] * HOURS_PER_MONTH if price else None
            basis = (f"${price['usd']} per hour x {HOURS_PER_MONTH} hours ({price['source']}). Assumes no Savings Plan or Reserved Instance covers it, and EBS storage keeps costing after a stop."
                     if price else f"no on-demand price available for {itype}" + ("" if linux else " (non-Linux platform)"))
            out.append(_finding(
                resource_id=iid, resource_type="EC2_INSTANCE", region=region, tags=shown, hidden_tags=hidden, state=f"running, {itype}",
                observation=f"Utilization window: the last {len(cpu)} days (instance launched {up} days ago).", evidence=evidence,
                potential_monthly_cost=None if cost is None else round(cost, 2), estimated_monthly_savings=_savings(cost, "estimate", basis),
                confidence="MEDIUM", confidence_reasons=[f"{len(cpu)} days of data", "CPU and network both very low", "memory and application load not visible"],
                finding="A running EC2 instance looks idle on CPU and network.",
                action="Ask the owner and check application metrics. If it is not needed, stop it first (reversible), then terminate after a quiet period.", risk="HIGH",
                risk_reason="Stopping interrupts whatever runs on it, including jobs that are quiet in this window.", rightsizing=False))
        else:
            out.append(_finding(
                resource_id=iid, resource_type="EC2_INSTANCE", region=region, tags=shown, hidden_tags=hidden, state=f"running, {itype}",
                observation=f"Utilization window: the last {len(cpu)} days (instance launched {up} days ago).", evidence=evidence,
                potential_monthly_cost=None if not price else round(price["usd"] * HOURS_PER_MONTH, 2),
                estimated_monthly_savings=_savings(None, "unknown", "A saving depends on which smaller instance type would be chosen, so none is estimated."),
                confidence="MEDIUM", confidence_reasons=[f"{len(cpu)} days of data", "CPU peaks stay low", "memory not visible"],
                finding="A running EC2 instance is lightly used and may be larger than needed.",
                action="Review memory and application load, then consider a smaller instance type or a burstable family.", risk="MEDIUM",
                risk_reason="A smaller size can fail under peaks that this scan cannot see.", rightsizing=True))
    return out


def scan_queues(cov):
    """Expired sandbox queues, reported as ONE grouped finding (they are housekeeping, not individual savings)."""
    urls = SQS.list_queues(QueueNamePrefix=SQS_PREFIX, MaxResults=50).get("QueueUrls", [])
    cov["inspected"]["SQS_QUEUES"] += len(urls)
    expired = []
    for u in urls:
        name = u.rsplit("/", 1)[-1]
        try:
            tags = SQS.list_queue_tags(QueueUrl=u).get("Tags", {})
        except ClientError:
            continue
        if tags.get("Lifecycle") != "sandbox" or tags.get("Keep", "").lower() == "true":
            continue
        exp = tags.get("ExpiresOn", "")
        if re.match(r"^\d{4}-\d{2}-\d{2}$", exp) and exp < _today().isoformat():
            expired.append(name)
    if not expired:
        return []
    n = len(expired)
    f = _finding(
        resource_id=f"{n} expired sandbox queue" + ("s" if n != 1 else ""), resource_type="SQS_QUEUE", region=REGIONS[0], tags={}, hidden_tags=0,
        state="sandbox, expired", observation="Each queue's own ExpiresOn tag is in the past.",
        evidence=[f"{n} queue(s) tagged Lifecycle=sandbox with an ExpiresOn date in the past and not marked Keep=true.", "Names: " + ", ".join(sorted(expired))],
        potential_monthly_cost=0.0, estimated_monthly_savings=_savings(0.0, "estimate", "SQS bills per request, so idle queues cost effectively nothing; this is housekeeping, not a saving."),
        confidence="HIGH", confidence_reasons=["the tags say sandbox and expired"],
        finding="Expired sandbox queues are still present.",
        action="Ask Cost Janitor to clean them up one at a time. The cleanup workflow re-checks the tags, enforces the daily quota and needs a human beyond it.", risk="LOW",
        risk_reason="Only sandbox queues past their own expiry date are eligible, and tags are re-read immediately before each delete.",
        currently_executable=True, execution_path="yes, through the governed cleanup workflow: plan_deletion, then delete_queue (daily quota; human approval beyond it).")
    f["resource_ids"] = sorted(expired)[:50]
    return [f]


# ------------------------------------------------------------------------------------------ tool
def finding_statement(f):
    """One statement per finding, built by code from its fields, so the model quotes it instead of paraphrasing it."""
    r, sv = f["recommendation"], f["estimated_monthly_savings"]
    if sv["amount"] is None:
        money = "Saving not computed: " + sv["basis"]
    else:
        kinds = {"estimate": "estimate", "upper_bound": "upper bound"}
        money = f"Estimated saving ${sv['amount']:,.2f} a month ({kinds.get(sv['kind'], sv['kind'])}; basis: {sv['basis']})"
    who = "Executable by this agent: " + ("yes, " + r["execution_path"][5:] if r["currently_executable"] else "no. A person must act in the AWS console or CLI.")
    return (f"[{r['priority']}] {f['resource_type']} {f['resource_id']} ({f['region']}): {r['finding']} {money}. "
            f"Confidence {f['confidence']} ({'; '.join(f['confidence_reasons'])}). Operational risk {r['operational_risk']}: {r['risk_reason']} "
            f"Recommended: {r['recommended_action']} {who}")


def coverage_statement(rtype, cov, findings, regions):
    labels = {"ELASTIC_IPS": "Elastic IPs", "EBS_VOLUMES": "volumes in state available", "EBS_SNAPSHOTS": "snapshots", "EC2_INSTANCES": "running instances", "SQS_QUEUES": "sandbox queues"}
    kind = {"ELASTIC_IPS": "ELASTIC_IP", "EBS_VOLUMES": "EBS_VOLUME", "EBS_SNAPSHOTS": "EBS_SNAPSHOT", "EC2_INSTANCES": "EC2_INSTANCE", "SQS_QUEUES": "SQS_QUEUE"}
    types = [t for t in TYPES[1:] if rtype in ("ALL", t)]
    inspected = ", ".join(f"{cov['inspected'][t]} {labels[t]}" for t in types)
    found = {f["resource_type"] for f in findings}
    none = [t for t in types if kind[t] not in found]
    parts = [f"Inspected in {', '.join(regions)}: {inspected}."]
    if none:
        parts.append("Checked and nothing matched the rules for: " + ", ".join(none) + ".")
    if cov["skipped"]:
        parts.append(f"Skipped {len(cov['skipped'])} resource(s) with a stated reason (see coverage.skipped).")
    parts.append("Errors: " + ("; ".join(f"{e['type']} {e['error']}" for e in cov["errors"]) if cov["errors"] else "none") + ".")
    parts.append("Not checked: NAT gateways, load balancers, RDS, ElastiCache, OpenSearch, Lambda, S3, DynamoDB and other services; Savings Plans and Reserved Instance coverage; other regions and accounts.")
    parts.append("An empty result means nothing matched these rules in the places that were checked, not that the account has no waste.")
    return " ".join(parts)


def scan_waste(args):
    rtype = args.get("resource_type")
    n = args.get("max_findings")
    if rtype not in TYPES:
        raise Invalid("resource_type must be one of " + ", ".join(TYPES))
    if not isinstance(n, int) or isinstance(n, bool) or not 1 <= n <= 50:
        raise Invalid("max_findings must be an integer from 1 to 50")
    want = lambda t: rtype in ("ALL", t)  # noqa: E731
    cov = {"inspected": {t: 0 for t in TYPES[1:]}, "skipped": [], "errors": []}
    findings = []
    for region in REGIONS:
        snaps = []
        if want("EBS_VOLUMES") or want("EBS_SNAPSHOTS"):
            try:
                snaps = _ec2(region).describe_snapshots(OwnerIds=["self"]).get("Snapshots", [])
            except ClientError as e:
                cov["errors"].append({"type": "EBS_SNAPSHOTS", "region": region, "error": e.response["Error"]["Code"]})
        steps = []
        if want("ELASTIC_IPS"):
            steps.append(("ELASTIC_IPS", lambda: scan_eips(region, cov)))
        if want("EBS_VOLUMES"):
            steps.append(("EBS_VOLUMES", lambda: scan_volumes(region, cov, snaps)))
        if want("EBS_SNAPSHOTS"):
            def snap_step():
                vols = {v["VolumeId"] for v in _ec2(region).describe_volumes().get("Volumes", [])}
                imgs = {}
                for im in _ec2(region).describe_images(Owners=["self"]).get("Images", []):
                    for bdm in im.get("BlockDeviceMappings", []):
                        if bdm.get("Ebs", {}).get("SnapshotId"):
                            imgs[bdm["Ebs"]["SnapshotId"]] = im["ImageId"]
                return scan_snapshots(region, cov, snaps, vols, imgs)
            steps.append(("EBS_SNAPSHOTS", snap_step))
        if want("EC2_INSTANCES"):
            steps.append(("EC2_INSTANCES", lambda: scan_instances(region, cov)))
        for name, step in steps:
            try:
                findings += step()
            except ClientError as e:
                cov["errors"].append({"type": name, "region": region, "error": e.response["Error"]["Code"]})
    if want("SQS_QUEUES"):
        try:
            findings += scan_queues(cov)
        except ClientError as e:
            cov["errors"].append({"type": "SQS_QUEUES", "region": REGIONS[0], "error": e.response["Error"]["Code"]})
    order = {"P0": 0, "P1": 1, "P2": 2, "P3": 3}
    findings.sort(key=lambda f: (order[f["recommendation"]["priority"]], -(f["estimated_monthly_savings"]["amount"] or 0), f["id"]))
    known = [f["estimated_monthly_savings"]["amount"] for f in findings if f["estimated_monthly_savings"]["amount"] is not None]
    by_p = {}
    for f in findings:
        by_p[f["recommendation"]["priority"]] = by_p.get(f["recommendation"]["priority"], 0) + 1
    for f in findings:
        f["statement"] = finding_statement(f)
    prios = ", ".join(f"{k}: {v}" for k, v in sorted(by_p.items()))
    headline = (f"Scanned {', '.join(REGIONS)}: {len(findings)} finding(s)" + (f" ({prios})" if prios else "")
                + f". Sum of the estimated monthly savings that could be computed: ${sum(known):,.2f}"
                + (f", with {len(findings) - len(known)} finding(s) whose saving could not be computed" if len(findings) != len(known) else "")
                + ". This is a sum of estimates and upper bounds, not a promise.")
    cov_text = coverage_statement(rtype, cov, findings, REGIONS)
    shown = findings[:n]
    lines = [f"{i + 1}. {f['statement']}" for i, f in enumerate(shown)]
    if len(findings) > n:
        lines.append(f"({len(findings) - n} more finding(s) were not returned because max_findings is {n}.)")
    report_text = headline + ("\n\n" + "\n".join(lines) if lines else "\n\nNo findings.") + "\n\n" + cov_text
    return {
        "tool": "scan_waste", "report_text": report_text, "headline": headline, "coverage_statement": coverage_statement(rtype, cov, findings, REGIONS), "data_source": "EC2, CloudWatch, SQS read-only APIs and the AWS Price List API", "currency": "USD", "account": ACCOUNT_ID,
        "scanned_at": _now().strftime("%Y-%m-%dT%H:%M:%SZ"), "resource_type": rtype, "regions_scanned": REGIONS,
        "reporting_contract": {"findings": "produced by fixed rules, listed in rules; each has evidence", "estimated_monthly_savings": "derived from list prices and the resource's own size, with its basis; null when it cannot be derived",
                               "recommendation": "advice for a person; only currently_executable=true items can be acted on, and only through the governed cleanup workflow"},
        "rules": {"snapshot_min_age_days": SNAPSHOT_MIN_AGE_DAYS, "volume_min_age_days": VOLUME_MIN_AGE_DAYS, "idle_window_days": IDLE_WINDOW_DAYS,
                  "idle_if": f"highest daily CPU average below {IDLE_CPU_AVG}%, highest daily CPU peak below {IDLE_CPU_MAX}% and network under {IDLE_NET_BYTES_PER_DAY // 1024 // 1024} MB per day",
                  "lightly_used_if": f"highest daily CPU average below {UNDER_CPU_AVG}% and highest daily CPU peak below {UNDER_CPU_MAX}% (and not idle)",
                  "priority": f"P1: estimated saving of at least ${P1_MIN_SAVINGS:.0f} a month with MEDIUM or HIGH confidence. P2: at least ${P2_MIN_SAVINGS:.0f}, or a lightly used instance. P3: the rest. P0 (a critical cost anomaly) comes from cost investigations, never from this scan.",
                  "hours_per_month": HOURS_PER_MONTH},
        "findings_total": len(findings), "findings_by_priority": by_p, "findings": findings[:n], "truncated": len(findings) > n,
        "total_estimated_monthly_savings": round(sum(known), 2), "savings_unknown_count": len(findings) - len(known),
        "total_savings_note": "A sum of estimates and upper bounds. It is not a promise: items may overlap with discounts, and several are only possible if the owner agrees.",
        "coverage": {"inspected": {k: v for k, v in cov["inspected"].items() if rtype in ("ALL", k)}, "skipped": cov["skipped"][:50], "skipped_total": len(cov["skipped"]), "errors": cov["errors"],
                     "not_checked": ["NAT gateways, load balancers, RDS, ElastiCache, OpenSearch, Lambda, S3, DynamoDB and other services are not inspected by this version",
                                     "Savings Plans and Reserved Instance coverage is not considered, so EC2 estimates use on-demand list prices",
                                     "Regions outside " + ", ".join(REGIONS) + " and other accounts are never inspected"]},
    }


def _args_sha(args):
    """Short fingerprint of a tool's arguments. The hook and every tool Lambda compute it the same way, so a trace can join them."""
    return hashlib.sha256(json.dumps(args, sort_keys=True, default=str).encode()).hexdigest()[:12]


def lambda_handler(event, context):
    full = context.client_context.custom["bedrockAgentCoreToolName"]
    tool = full.split("___", 1)[-1]
    cid = getattr(context, "aws_request_id", None)
    print(json.dumps({"layer": "waste-lambda", "tool": tool, "args": event, "args_sha": _args_sha(event), "cid": cid}, default=str)[:800])
    arn = getattr(context, "invoked_function_arn", "") or ""
    if arn and f":{ACCOUNT_ID}:" not in arn:
        return {"error": "WRONG_ACCOUNT", "message": "This function is not authorized for this account.", "data_available": False}
    if tool != "scan_waste":
        return {"error": "UNKNOWN_TOOL", "message": "No such tool.", "data_available": False}
    try:
        result = scan_waste(event if isinstance(event, dict) else {})
    except Invalid as e:
        result = {"error": "INVALID_REQUEST", "message": str(e), "data_available": False}
    except ClientError as e:
        result = {"error": "AWS_ERROR", "message": "An AWS read call failed.", "aws_error_code": e.response["Error"]["Code"], "data_available": False}
    except Exception as e:
        print(json.dumps({"layer": "waste-lambda", "unexpected": type(e).__name__, "detail": str(e)[:300], "cid": cid}))
        result = {"error": "INTERNAL_ERROR", "message": "The scan failed unexpectedly. No findings were returned.", "data_available": False}
    print(json.dumps({"layer": "waste-lambda", "tool": tool, "ok": "error" not in result, "error": result.get("error"), "findings": result.get("findings_total"), "cid": cid}))
    return result
