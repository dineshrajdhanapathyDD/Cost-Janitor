"""Smoke test of the OWNER-mode console (scripts/console_local.py must be running on 127.0.0.1:8787).
Calls every live tool the Cost Explorer and Waste Detection sections use, through the real gateway, and checks the shapes the page reads.

    .venv\\Scripts\\python.exe tests\\console_owner_smoke.py
"""
import json
import sys
import urllib.request

BASE = "http://127.0.0.1:8787"
results = []


def get(path):
    return json.loads(urllib.request.urlopen(BASE + path, timeout=60).read())


def live(tool, args):
    r = urllib.request.Request(BASE + "/api/live", data=json.dumps({"tool": tool, "args": args}).encode(), headers={"Content-Type": "application/json"})
    try:
        return json.loads(urllib.request.urlopen(r, timeout=120).read())
    except urllib.error.HTTPError as e:
        return {"http": e.code, **json.loads(e.read())}


def check(cid, title, ok, ev=""):
    results.append(ok)
    print(f"{cid} {'PASS' if ok else 'FAIL'}  {title}" + ("" if ok else f"\n      {json.dumps(ev, default=str)[:500]}"))


st = get("/api/state")
check("O1", "State reports owner mode and has no demo request counter", st["mode"] == "owner" and st["requests_left_today"] is None and len(st["queues"]) > 0, {k: st[k] for k in ("mode", "requests_left_today")})
au = get("/api/audit")
check("O2", "Audit returns events with full plan ids in owner view", au["owner_view"] is True and (not au["events"] or au["events"][0]["plan_id"].startswith("plan-") and len(au["events"][0]["plan_id"]) > 12), au["events"][:1])
rp = live("resolve_period", {"period": "THIS_MONTH"})
check("O3", "resolve_period returns dates the page uses", "period" in rp and {"start", "end_exclusive", "days", "name"} <= set(rp["period"]), rp)
if "period" in rp:
    s, e = rp["period"]["start"], rp["period"]["end_exclusive"]
    cs = live("get_cost_summary", {"start_date": s, "end_date": e, "granularity": "MONTHLY"})
    check("O4", "get_cost_summary has the fields the KPI cards read", all(k in cs for k in ("total", "charges_before_credits", "credits_and_refunds", "includes_estimated")), cs)
    sv = live("get_service_costs", {"start_date": s, "end_date": e, "top_n": 10})
    check("O5", "get_service_costs has services with share_of_total_percent", "services" in sv and all("share_of_total_percent" in x for x in sv["services"]), sv)
    rg = live("get_regional_costs", {"start_date": s, "end_date": e})
    check("O6", "get_regional_costs has regions", "regions" in rg, rg)
    iv = live("investigate_cost_change", {"current_period": "THIS_MONTH", "baseline_period": "LAST_MONTH_SAME_DAYS", "top_n": 5})
    check("O7", "investigate_cost_change has headline, confidence, comparability, findings", all(k in iv for k in ("headline", "confidence", "comparability", "findings", "unusual_days", "missing_evidence", "notes")), iv)
wz = live("scan_waste", {"resource_type": "ALL", "max_findings": 20})
check("O8", "scan_waste has headline, coverage statement, findings and rules", all(k in wz for k in ("headline", "coverage_statement", "findings", "rules", "total_estimated_monthly_savings", "findings_total")), wz)
bad = [live("delete_queue", {"plan_id": "plan-000000000000"}), live("plan_deletion", {"queue_name": "janitor-sbx-old-01", "reason": "x"}), live("nope", {}), live(None, {}), live("scan_waste", "x")]
check("O9", "/api/live refuses cleanup tools, unknown tools and bad arguments (400)", all(b.get("http") == 400 for b in bad), bad)
print(f"\n{sum(results)}/{len(results)} passed")
sys.exit(0 if all(results) else 1)
