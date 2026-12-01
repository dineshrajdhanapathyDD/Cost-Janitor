"""Cost Janitor, financial intelligence tools. READ-ONLY. Called by AgentCore Gateway as a Lambda target.

Tools: get_cost_summary, get_service_costs, compare_cost_periods, get_regional_costs, get_cost_forecast.

Design rules (see RULES.md R1 to R9):
  * This function runs under its own role. It can call only ce:GetCostAndUsage and ce:GetCostForecast, and it has no
    permission on SQS, IAM, billing or anything else. It shares nothing with the cleanup Lambda.
  * Every number comes from an AWS Cost Explorer response. Nothing is estimated, extrapolated or filled in here.
    Responses say whether data is actual, estimated (AWS marks the current period) or forecast.
  * Every date range is validated. Costs are limited to the configured account with a LINKED_ACCOUNT filter.
  * Strings that come back from AWS are filtered before the model sees them (billing metadata is untrusted input).
  * Real Cost Explorer calls are capped per day and cached, because the API is billed per request.
"""
import hashlib
import json
import os
import re
import time
from datetime import date, datetime, timedelta, timezone

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

ACCOUNT_ID = os.environ["ALLOWED_ACCOUNT_ID"]
CACHE_TABLE = os.environ["CACHE_TABLE"]
DAILY_CE_CALL_CAP = int(os.environ.get("DAILY_CE_CALL_CAP", "150"))
CACHE_SECONDS = int(os.environ.get("CACHE_SECONDS", "900"))
MAX_RANGE_DAYS = 366
MAX_LOOKBACK_DAYS = 395
MAX_PAGES = 5
METRIC = "UnblendedCost"
SIGNIFICANT_ABS = 1.0  # dollars
SIGNIFICANT_PCT = 20.0  # percent

CE = boto3.client("ce", region_name="us-east-1", config=Config(retries={"max_attempts": 3, "mode": "standard"}, read_timeout=20))
DDB = boto3.client("dynamodb")

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
SAFE_NAME = re.compile(r"^[A-Za-z0-9 ()&.,/_+:-]{1,90}$")


class Invalid(Exception):
    """A request the caller must fix (bad date, range, argument)."""


def _today():
    return datetime.now(timezone.utc).date()


def _d(value, field):
    if not isinstance(value, str) or not DATE_RE.match(value):
        raise Invalid(f"{field} must be a date in YYYY-MM-DD format")
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise Invalid(f"{field} is not a real calendar date")


def _range(start, end, forecast=False):
    s, e = _d(start, "start_date"), _d(end, "end_date")
    today = _today()
    if e <= s:
        raise Invalid("end_date must be after start_date (the end date is exclusive)")
    if (e - s).days > MAX_RANGE_DAYS:
        raise Invalid(f"the range is {(e - s).days} days; the maximum is {MAX_RANGE_DAYS}")
    if forecast:
        if s < today:
            raise Invalid("a forecast must start today or later")
        if (e - today).days > 365:
            raise Invalid("a forecast can look ahead at most 365 days")
    else:
        if s < today - timedelta(days=MAX_LOOKBACK_DAYS):
            raise Invalid(f"start_date is more than {MAX_LOOKBACK_DAYS} days in the past; Cost Explorer does not cover it")
        if e > today + timedelta(days=1):
            raise Invalid("end_date is in the future; use get_cost_forecast for forecasts")
    return s, e


def _gran(value):
    if value not in ("DAILY", "MONTHLY"):
        raise Invalid("granularity must be DAILY or MONTHLY")
    return value


def _top(value, default=10):
    if value is None:
        return default
    if not isinstance(value, int) or isinstance(value, bool) or not 1 <= value <= 20:
        raise Invalid("top_n must be an integer from 1 to 20")
    return value


def _safe(name):
    return name if isinstance(name, str) and SAFE_NAME.match(name) else "[unrecognized name]"


def _amt(x):
    try:
        return round(float(x), 6)
    except (TypeError, ValueError):
        return 0.0


# ------------------------------------------------------------------------------------------ Cost Explorer access
def _cache_get(key):
    r = DDB.get_item(TableName=CACHE_TABLE, Key={"pk": {"S": f"cache#{key}"}}).get("Item")
    if r and int(r["expires_at"]["N"]) > time.time():
        return json.loads(r["body"]["S"])
    return None


def _cache_put(key, body):
    text = json.dumps(body)
    if len(text) < 300_000:
        DDB.put_item(TableName=CACHE_TABLE, Item={"pk": {"S": f"cache#{key}"}, "body": {"S": text}, "expires_at": {"N": str(int(time.time()) + CACHE_SECONDS)}})


def _spend_call():
    """Count one real Cost Explorer request against today's cap. Raises Invalid-like error when the cap is reached."""
    try:
        DDB.update_item(
            TableName=CACHE_TABLE, Key={"pk": {"S": f"ce-calls#{_today().isoformat()}"}},
            UpdateExpression="ADD #n :one SET expires_at = :ttl", ConditionExpression="attribute_not_exists(#n) OR #n < :max",
            ExpressionAttributeNames={"#n": "n"},
            ExpressionAttributeValues={":one": {"N": "1"}, ":max": {"N": str(DAILY_CE_CALL_CAP)}, ":ttl": {"N": str(int(time.time()) + 3 * 86400)}})
    except ClientError as e:
        if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
            raise _Capped()
        raise


class _Capped(Exception):
    pass


def _ce_error(e):
    code = e.response["Error"]["Code"]
    mapping = {
        "ThrottlingException": ("CE_THROTTLED", "Cost Explorer is throttling requests. Try again shortly."),
        "LimitExceededException": ("CE_THROTTLED", "Cost Explorer is throttling requests. Try again shortly."),
        "DataUnavailableException": ("DATA_UNAVAILABLE", "Cost Explorer has no data for that request."),
        "BillExpirationException": ("DATA_UNAVAILABLE", "Cost Explorer data for that period has expired."),
        "AccessDeniedException": ("CE_ACCESS_DENIED", "Cost Explorer access was denied or Cost Explorer is not enabled for this account."),
        "UnresolvableUsageUnitException": ("CE_INVALID_REQUEST", "Cost Explorer could not resolve the request."),
        "InvalidNextTokenException": ("CE_INVALID_REQUEST", "Cost Explorer rejected the page token."),
    }
    c, msg = mapping.get(code, ("CE_ERROR", "Cost Explorer returned an error."))
    if code == "ValidationException":
        c, msg = "CE_INVALID_REQUEST", "Cost Explorer rejected the request as invalid."
    return {"error": c, "message": msg, "aws_error_code": code, "data_available": False}


def _account_filter(before_credits=False):
    """Always limits to this account. before_credits also drops Credit and Refund charge types (the consumption view)."""
    acct = {"Dimensions": {"Key": "LINKED_ACCOUNT", "Values": [ACCOUNT_ID]}}
    if not before_credits:
        return acct
    return {"And": [acct, {"Not": {"Dimensions": {"Key": "RECORD_TYPE", "Values": ["Credit", "Refund"]}}}]}


def _fetch(kind, params):
    """Call Cost Explorer (with paging, cache and the daily cap). Returns (pages_of_results, cached_flag)."""
    key = hashlib.sha256(json.dumps([kind, params], sort_keys=True).encode()).hexdigest()[:40]
    hit = _cache_get(key)
    if hit is not None:
        return hit, True
    results, token, pages = [], None, 0
    while True:
        _spend_call()
        p = dict(params)
        if token:
            p["NextPageToken"] = token
        resp = CE.get_cost_and_usage(**p) if kind == "usage" else CE.get_cost_forecast(**p)
        pages += 1
        if kind == "usage":
            results += resp.get("ResultsByTime", [])
            token = resp.get("NextPageToken")
            if not token or pages >= MAX_PAGES:
                truncated = bool(token)
                break
        else:
            results = resp
            truncated = False
            break
    out = {"results": results, "truncated": truncated}
    _cache_put(key, out)
    return out, False


def _usage(start, end, granularity, group_by=None, before_credits=False):
    params = {"TimePeriod": {"Start": start.isoformat(), "End": end.isoformat()}, "Granularity": granularity,
              "Metrics": [METRIC], "Filter": _account_filter(before_credits)}
    if group_by:
        params["GroupBy"] = [{"Type": "DIMENSION", "Key": group_by}]
    return _fetch("usage", params)


BEFORE_CREDITS_NOTE = "Amounts are charges before credits and refunds, so they show consumption. Use get_cost_summary for the credit-adjusted total."


def _envelope(tool, kind="actual", **extra):
    return {"tool": tool, "data_source": "AWS Cost Explorer " + ("GetCostForecast" if kind == "forecast" else "GetCostAndUsage"),
            "metric": METRIC, "currency": "USD", "kind": kind, "account_scope": "this account only (LINKED_ACCOUNT filter)",
            "retrieved_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), **extra}


def _totals_by_key(results):
    """Sum grouped results into {key: amount} and note estimated periods."""
    totals, estimated = {}, False
    for period in results:
        estimated = estimated or bool(period.get("Estimated"))
        for g in period.get("Groups", []):
            k = _safe(g["Keys"][0] if g.get("Keys") else "")
            totals[k] = totals.get(k, 0.0) + _amt(g["Metrics"][METRIC]["Amount"])
    return totals, estimated


def _period_notes(results, truncated, cached):
    notes = []
    if any(p.get("Estimated") for p in results):
        notes.append("Some periods are marked estimated by AWS (usually the current, incomplete period). They can still change.")
    if truncated:
        notes.append("The result was truncated at the page limit; totals may be incomplete.")
    if not results:
        notes.append("Cost Explorer returned no periods for this range.")
    if cached:
        notes.append("Served from a short-lived cache of an identical earlier request.")
    return notes


# ------------------------------------------------------------------------------------------ tools
def get_cost_summary(args):
    s, e = _range(args.get("start_date"), args.get("end_date"))
    gran = _gran(args.get("granularity", "MONTHLY"))
    data, cached = _usage(s, e, gran, "RECORD_TYPE")
    rows, by_type = [], {}
    for p in data["results"]:
        types = {_safe(g["Keys"][0]): _amt(g["Metrics"][METRIC]["Amount"]) for g in p.get("Groups", [])}
        for k, v in types.items():
            by_type[k] = by_type.get(k, 0.0) + v
        credits = sum(v for k, v in types.items() if k in ("Credit", "Refund"))
        net = sum(types.values())
        rows.append({"start": p["TimePeriod"]["Start"], "end": p["TimePeriod"]["End"], "amount": round(net, 6),
                     "charges_before_credits": round(net - credits, 6), "credits_and_refunds": round(credits, 6), "estimated": bool(p.get("Estimated"))})
    net_total = round(sum(by_type.values()), 6)
    credits_total = round(sum(v for k, v in by_type.items() if k in ("Credit", "Refund")), 6)
    notes = _period_notes(data["results"], data["truncated"], cached)
    if credits_total < 0:
        notes.append("Credits or refunds reduce the net total. charges_before_credits shows what was actually consumed or billed before they were applied.")
    return _envelope("get_cost_summary", granularity=gran, requested_range={"start": s.isoformat(), "end_exclusive": e.isoformat()},
                     basis="net total (after credits and refunds) with a breakdown by charge type",
                     total=net_total, charges_before_credits=round(net_total - credits_total, 6), credits_and_refunds=credits_total,
                     by_charge_type={k: round(v, 6) for k, v in sorted(by_type.items())},
                     includes_estimated=any(r["estimated"] for r in rows), periods=rows[:400], periods_returned=len(rows), notes=notes)

def get_service_costs(args):
    s, e = _range(args.get("start_date"), args.get("end_date"))
    n = _top(args.get("top_n"))
    data, cached = _usage(s, e, "MONTHLY", "SERVICE", before_credits=True)
    totals, est = _totals_by_key(data["results"])
    grand = round(sum(totals.values()), 6)
    ranked = sorted(totals.items(), key=lambda kv: kv[1], reverse=True)
    services = [{"service": k, "amount": round(v, 6), "share_of_total_percent": round(v / grand * 100, 2) if grand > 0 else None} for k, v in ranked[:n]]
    return _envelope("get_service_costs", basis="charges before credits and refunds", requested_range={"start": s.isoformat(), "end_exclusive": e.isoformat()}, total=grand,
                     includes_estimated=est, services=services, services_with_spend=sum(1 for v in totals.values() if v != 0),
                     top_n=n, notes=_period_notes(data["results"], data["truncated"], cached) + [BEFORE_CREDITS_NOTE])


def compare_cost_periods(args):
    a0, a1 = _range(args.get("period_a_start"), args.get("period_a_end"))
    b0, b1 = _range(args.get("period_b_start"), args.get("period_b_end"))
    n = _top(args.get("top_n"))
    if a0 < b1 and b0 < a1:
        raise Invalid("the two periods overlap; compare separate periods")
    da, db = _usage(a0, a1, "MONTHLY", "SERVICE", before_credits=True), _usage(b0, b1, "MONTHLY", "SERVICE", before_credits=True)
    ta, est_a = _totals_by_key(da[0]["results"])
    tb, est_b = _totals_by_key(db[0]["results"])
    days_a, days_b = (a1 - a0).days, (b1 - b0).days
    ga, gb = round(sum(ta.values()), 6), round(sum(tb.values()), 6)
    rows = []
    for svc in set(ta) | set(tb):
        va, vb = round(ta.get(svc, 0.0), 6), round(tb.get(svc, 0.0), 6)
        change = round(vb - va, 6)
        pct = round(change / va * 100, 2) if va > 0 else None
        new_spend = va == 0 and vb > 0
        significant = abs(change) >= SIGNIFICANT_ABS and (new_spend or (pct is not None and abs(pct) >= SIGNIFICANT_PCT))
        rows.append({"service": svc, "period_a": va, "period_b": vb, "change": change, "change_percent": pct, "new_spend": new_spend, "significant": significant})
    rows.sort(key=lambda r: abs(r["change"]), reverse=True)
    notes = _period_notes(da[0]["results"] + db[0]["results"], da[0]["truncated"] or db[0]["truncated"], da[1] and db[1])
    if days_a != days_b:
        notes.append(f"The periods have different lengths ({days_a} and {days_b} days). Compare the per-day figures, not the totals.")
    if est_b or est_a:
        notes.append("At least one period is incomplete or estimated, so a rise may only reflect fewer days of data.")
    notes.append(BEFORE_CREDITS_NOTE)
    return _envelope("compare_cost_periods", basis="charges before credits and refunds",
                     period_a={"start": a0.isoformat(), "end_exclusive": a1.isoformat(), "days": days_a, "total": ga, "per_day": round(ga / days_a, 6)},
                     period_b={"start": b0.isoformat(), "end_exclusive": b1.isoformat(), "days": days_b, "total": gb, "per_day": round(gb / days_b, 6)},
                     total_change=round(gb - ga, 6), total_change_percent=round((gb - ga) / ga * 100, 2) if ga > 0 else None,
                     significance_rule=f"a service is flagged when its change is at least ${SIGNIFICANT_ABS:.2f} and is either new spend or at least {SIGNIFICANT_PCT:.0f}%",
                     includes_estimated=est_a or est_b, services=rows[:n], services_compared=len(rows), notes=notes)


def get_regional_costs(args):
    s, e = _range(args.get("start_date"), args.get("end_date"))
    data, cached = _usage(s, e, "MONTHLY", "REGION", before_credits=True)
    totals, est = _totals_by_key(data["results"])
    grand = round(sum(totals.values()), 6)
    ranked = sorted(totals.items(), key=lambda kv: kv[1], reverse=True)
    regions = [{"region": k, "amount": round(v, 6), "share_of_total_percent": round(v / grand * 100, 2) if grand > 0 else None} for k, v in ranked[:20]]
    return _envelope("get_regional_costs", basis="charges before credits and refunds", requested_range={"start": s.isoformat(), "end_exclusive": e.isoformat()}, total=grand,
                     includes_estimated=est, regions=regions, notes=_period_notes(data["results"], data["truncated"], cached) + [BEFORE_CREDITS_NOTE])


def get_cost_forecast(args):
    s, e = _range(args.get("start_date"), args.get("end_date"), forecast=True)
    gran = _gran(args.get("granularity", "MONTHLY"))
    params = {"TimePeriod": {"Start": s.isoformat(), "End": e.isoformat()}, "Metric": "UNBLENDED_COST", "Granularity": gran, "Filter": _account_filter()}
    data, cached = _fetch("forecast", params)
    f = data["results"]
    rows = [{"start": p["TimePeriod"]["Start"], "end": p["TimePeriod"]["End"], "mean": _amt(p.get("MeanValue"))} for p in f.get("ForecastResultsByTime", [])]
    notes = ["This is a FORECAST produced by AWS, not spending that has happened.",
             "AWS does not say whether the forecast is before or after credits, so do not subtract it from or compare it directly with a credit-adjusted total."]
    if cached:
        notes.append("Served from a short-lived cache of an identical earlier request.")
    return _envelope("get_cost_forecast", kind="forecast", granularity=gran, requested_range={"start": s.isoformat(), "end_exclusive": e.isoformat()},
                     forecast_total=_amt(f.get("Total", {}).get("Amount")), periods=rows, notes=notes)


# ------------------------------------------------------------------------------------------ Phase 4: deterministic analysis
# Everything below is plain code. The model never does calendar arithmetic and never writes a number or a cause: it receives
# resolved dates, computed figures, code-built statements and clearly separated hypotheses.
PERIOD_NAMES = ("THIS_MONTH", "LAST_MONTH", "TWO_MONTHS_AGO", "LAST_MONTH_SAME_DAYS", "LAST_7_DAYS", "PREVIOUS_7_DAYS", "LAST_30_DAYS", "PREVIOUS_30_DAYS")
MONTH_RE = re.compile(r"^(\d{4})-(\d{2})$")
DAILY_Z = 3.0
DAILY_MIN_EXCESS = 1.0
DAILY_MIN_POINTS = 7
FLAT_EPSILON = 0.005
# P0 = a critical cost anomaly. These thresholds are this project's defaults for a small account, not AWS rules. Change them to suit.
P0_DAY_MULT = 5.0        # a day at least this many times the median day ...
P0_DAY_MIN_EXCESS = 25.0  # ... and at least this many dollars above it
P0_NEW_PER_DAY = 25.0    # new spend already running at this many dollars a day
P0_SURGE_ABS = 100.0     # an increase of at least this many dollars (adjusted for days) ...
P0_SURGE_PCT = 100.0     # ... and at least this percent of the baseline
P0_RULES = {
    "DAILY_SPIKE": f"a day at least {P0_DAY_MULT:.0f} times the median day and at least ${P0_DAY_MIN_EXCESS:.0f} above it",
    "NEW_SPEND_RATE": f"a service with no baseline spend that now costs at least ${P0_NEW_PER_DAY:.0f} a day",
    "SURGE": f"a service whose day-adjusted increase is at least ${P0_SURGE_ABS:.0f} and at least {P0_SURGE_PCT:.0f}% of its baseline",
}


def _month_start(year, month):
    return date(year, month, 1)


def _shift_month(d0, delta):
    m = d0.month - 1 + delta
    return date(d0.year + m // 12, m % 12 + 1, 1)


def resolve(name):
    """Turn a period name (or YYYY-MM) into concrete dates. End is exclusive. Raises Invalid."""
    t = _today()
    this_first = t.replace(day=1)
    elapsed = t.day - 1  # complete days so far this month
    n = name.strip().upper() if isinstance(name, str) else name
    note = None
    if n == "THIS_MONTH":
        if elapsed < 1:
            raise Invalid("THIS_MONTH has no complete days yet (today is the 1st). Use LAST_MONTH.")
        s, e = this_first, t
        label = f"this month so far ({s.isoformat()} to {(e - timedelta(days=1)).isoformat()})"
    elif n == "LAST_MONTH":
        s, e = _shift_month(this_first, -1), this_first
        label = f"last month ({s.strftime('%B %Y')})"
    elif n == "TWO_MONTHS_AGO":
        s, e = _shift_month(this_first, -2), _shift_month(this_first, -1)
        label = f"two months ago ({s.strftime('%B %Y')})"
    elif n == "LAST_MONTH_SAME_DAYS":
        if elapsed < 1:
            raise Invalid("LAST_MONTH_SAME_DAYS needs at least one complete day this month. Use LAST_MONTH.")
        s = _shift_month(this_first, -1)
        length = (this_first - s).days
        days = min(elapsed, length)
        e = s + timedelta(days=days)
        if elapsed > length:
            note = f"last month has only {length} days, so the period is capped at {length} days"
        label = f"the same first {days} days of last month ({s.isoformat()} to {(e - timedelta(days=1)).isoformat()})"
    elif n in ("LAST_7_DAYS", "PREVIOUS_7_DAYS", "LAST_30_DAYS", "PREVIOUS_30_DAYS"):
        size = 7 if "7" in n else 30
        back = size if n.startswith("LAST") else 2 * size
        s, e = t - timedelta(days=back), t - timedelta(days=back - size)
        label = f"{'the last' if n.startswith('LAST') else 'the previous'} {size} days ({s.isoformat()} to {(e - timedelta(days=1)).isoformat()})"
    elif isinstance(n, str) and MONTH_RE.match(n):
        y, m = int(n[:4]), int(n[5:])
        if not 1 <= m <= 12 or y < 2000:
            raise Invalid("the month must be YYYY-MM with a month from 01 to 12")
        s = _month_start(y, m)
        full_end = _shift_month(s, 1)
        if s > t:
            raise Invalid("that month is in the future")
        e = min(full_end, t)
        if e <= s:
            raise Invalid("that month has no complete days yet")
        label = f"{s.strftime('%B %Y')}" + (" so far" if e < full_end else "")
    else:
        raise Invalid("period must be one of " + ", ".join(PERIOD_NAMES) + ", or a month as YYYY-MM")
    s2, e2 = _range(s.isoformat(), e.isoformat())
    out = {"name": n, "label": label, "start": s2.isoformat(), "end_exclusive": e2.isoformat(), "days": (e2 - s2).days,
           "all_days_complete": e2 <= t}
    if note:
        out["note"] = note
    return out


def resolve_period(args):
    r = resolve(args.get("period"))
    return _envelope("resolve_period", period=r, today_utc=_today().isoformat(),
                     usage_hint="end_exclusive is the value to pass as end_date to the other cost tools",
                     notes=["The dates were computed by code from today's UTC date. The end date is exclusive."])


def _median(xs):
    xs = sorted(xs)
    n = len(xs)
    return 0.0 if n == 0 else (xs[n // 2] if n % 2 else (xs[n // 2 - 1] + xs[n // 2]) / 2)


def daily_anomalies(rows):
    """rows: [(date_str, amount)]. Robust rule: modified z-score >= 3 and at least $1 above the median."""
    if len(rows) < DAILY_MIN_POINTS:
        return [], f"only {len(rows)} daily points; at least {DAILY_MIN_POINTS} are needed to look for unusual days"
    vals = [v for _, v in rows]
    med = _median(vals)
    mad = _median([abs(v - med) for v in vals])
    out = []
    for d_, v in rows:
        excess = v - med
        if excess < DAILY_MIN_EXCESS:
            continue
        z = float("inf") if mad == 0 else excess / (1.4826 * mad)
        if z >= DAILY_Z:
            out.append({"date": d_, "amount": round(v, 4), "median_day": round(med, 4), "excess_over_median": round(excess, 4)})
    return out, None


def p0_alerts(anomalies, rows):
    """Critical cost anomalies, by fixed rules. Statements are built from numbers only: they say what happened, never why."""
    out = []
    for d_ in anomalies:
        med, amt, exc = d_["median_day"], d_["amount"], d_["excess_over_median"]
        if exc >= P0_DAY_MIN_EXCESS and (med <= 0 or amt >= P0_DAY_MULT * med):
            how = f"{amt / med:.1f} times the median day ({_money(med)})" if med > 0 else f"against a median day of {_money(med)}"
            out.append({"priority": "P0", "rule": "DAILY_SPIKE", "subject": d_["date"],
                        "statement": f"[P0] Critical cost anomaly: {d_['date']} cost {_money(amt)}, {how}; that is {_money(exc)} above the median day."})
    for r in rows:
        if not r["significant"]:
            continue
        if r["kind"] == "NEW_SPEND" and r["current_per_day"] >= P0_NEW_PER_DAY:
            out.append({"priority": "P0", "rule": "NEW_SPEND_RATE", "subject": r["service"],
                        "statement": f"[P0] Critical cost anomaly: {r['service']} had no spend in the baseline period and now costs {_money(r['current_per_day'])} a day."})
        elif r["kind"] == "INCREASE" and r["change_adjusted_for_days"] >= P0_SURGE_ABS and (r["change_percent"] or 0) >= P0_SURGE_PCT:
            out.append({"priority": "P0", "rule": "SURGE", "subject": r["service"],
                        "statement": f"[P0] Critical cost anomaly: {r['service']} rose by {_money(r['change_adjusted_for_days'])} after adjusting for days (+{r['change_percent']:.1f}%)."})
    return out


HYPOTHESES = {
    "NEW_SPEND": ["A new workload, experiment or deployment started.", "A free-tier allowance or credit that used to cover this service ended.", "Resources were recreated under a different service name."],
    "DROPPED_TO_ZERO": ["The workload was stopped, scaled to zero or deleted (possible, not confirmed).", "It moved to another account or service.", "Charges for the period have not posted yet."],
    "INCREASE": ["More usage volume or more resources.", "A configuration or price change, such as instance size, storage class or model.", "A one-off event such as a data transfer or a backfill."],
    "DECREASE": ["Less usage volume or fewer resources.", "A configuration or price change, such as a smaller size or a discount.", "A one-off charge in the baseline period that did not repeat."],
}
NEXT_STEPS = {
    "NEW_SPEND": ["Look at the usage-type breakdown for this service in Cost Explorer for both periods.", "Search CloudTrail for create events for this service in the window.", "Ask the team that owns the account or project."],
    "DROPPED_TO_ZERO": ["Confirm in the service console whether the workload was stopped or removed on purpose.", "Check CloudTrail for stop, scale-down or delete events in the window.", "Check whether the spend moved to another service."],
    "INCREASE": ["Look at the usage-type breakdown for this service in Cost Explorer for both periods.", "Check CloudWatch usage metrics for the same window.", "Review recent changes (deployments, configuration) in the window."],
    "DECREASE": ["Confirm the reduction was intended and the workload is healthy.", "Check CloudWatch usage metrics for the same window.", "Check whether the spend moved to another service."],
}
MISSING_EVIDENCE = ["Usage quantities (hours, requests, tokens, GB) are not part of these figures.",
                    "Resource-level detail and cost-allocation tags are not part of these figures.",
                    "No deployment or change history is available to this tool, so causes cannot be confirmed."]


def _classify(a_pd, b_pd, norm_change):
    """Kind of change. FLAT is judged on the day-adjusted dollar change, not on per-day dollars (a $0.10 monthly change is real)."""
    if a_pd == 0 and b_pd > 0:
        return "NEW_SPEND"
    if a_pd > 0 and b_pd == 0:
        return "DROPPED_TO_ZERO"
    if abs(norm_change) < FLAT_EPSILON:
        return "FLAT"
    return "INCREASE" if b_pd > a_pd else "DECREASE"


def _money(x):
    return f"${abs(x):,.2f}"


def _statement(svc, kind, a, b, norm_change, pct, la, lb):
    sign = "+" if norm_change >= 0 else "-"
    p = "" if pct is None else f", {pct:+.1f}%"
    verb = {"NEW_SPEND": "appeared with no spend in the baseline period", "DROPPED_TO_ZERO": "dropped to zero", "INCREASE": "rose", "DECREASE": "fell", "FLAT": "was unchanged"}[kind]
    return (f"{svc} {verb}: {_money(a)} in {la} versus {_money(b)} in {lb} "
            f"({sign}{_money(norm_change)} after adjusting for the number of days{p}).")


def _filtered_usage(start, end, group_by, extra):
    params = {"TimePeriod": {"Start": start.isoformat(), "End": end.isoformat()}, "Granularity": "MONTHLY", "Metrics": [METRIC],
              "Filter": {"And": [_account_filter(), {"Not": {"Dimensions": {"Key": "RECORD_TYPE", "Values": ["Credit", "Refund"]}}}, extra]},
              "GroupBy": [{"Type": "DIMENSION", "Key": group_by}]}
    return _fetch("usage", params)


def _credit_context(a0, a1, b0, b1):
    """Net (after credits) versus consumption for both periods. Optional: returns None if it cannot be fetched."""
    out = {}
    try:
        for key, (s, e) in (("baseline", (a0, a1)), ("current", (b0, b1))):
            data, _ = _usage(s, e, "MONTHLY", "RECORD_TYPE")
            types, _est = _totals_by_key(data["results"])
            credits = sum(v for k, v in types.items() if k in ("Credit", "Refund"))
            net = sum(types.values())
            out[key] = {"net_after_credits": round(net, 4), "charges_before_credits": round(net - credits, 4), "credits_and_refunds": round(credits, 4)}
        return out
    except (ClientError, _Capped):
        return None


def investigate_cost_change(args):
    top_n = _top(args.get("top_n"), 5)
    A = resolve(args.get("baseline_period"))
    B = resolve(args.get("current_period"))
    a0, a1 = date.fromisoformat(A["start"]), date.fromisoformat(A["end_exclusive"])
    b0, b1 = date.fromisoformat(B["start"]), date.fromisoformat(B["end_exclusive"])
    if a0 < b1 and b0 < a1:
        raise Invalid("the baseline and current periods overlap; choose separate periods")
    da, ca = _usage(a0, a1, "MONTHLY", "SERVICE", before_credits=True)
    db, cb = _usage(b0, b1, "MONTHLY", "SERVICE", before_credits=True)
    ta, est_a = _totals_by_key(da["results"])
    tb, est_b = _totals_by_key(db["results"])
    na, nb = A["days"], B["days"]
    ga, gb = sum(ta.values()), sum(tb.values())
    apd, bpd = ga / na, gb / nb
    total_norm = (bpd - apd) * nb
    rows = []
    for svc in set(ta) | set(tb):
        a, b = ta.get(svc, 0.0), tb.get(svc, 0.0)
        a_pd, b_pd = a / na, b / nb
        norm_change = (b_pd - a_pd) * nb
        kind = _classify(a_pd, b_pd, norm_change)
        base_equiv = a_pd * nb
        pct = round(norm_change / base_equiv * 100, 2) if base_equiv > 0 else None
        significant = kind != "FLAT" and abs(norm_change) >= SIGNIFICANT_ABS and (kind in ("NEW_SPEND", "DROPPED_TO_ZERO") or (pct is not None and abs(pct) >= SIGNIFICANT_PCT))
        rows.append({"service": svc, "kind": kind, "baseline_total": round(a, 4), "current_total": round(b, 4), "baseline_per_day": round(a_pd, 4),
                     "current_per_day": round(b_pd, 4), "change_adjusted_for_days": round(norm_change, 4), "change_percent": pct, "significant": significant,
                     "share_of_total_change_percent": round(norm_change / total_norm * 100, 1) if abs(total_norm) >= FLAT_EPSILON else None})
    rows.sort(key=lambda r: abs(r["change_adjusted_for_days"]), reverse=True)
    findings, minor = [], []
    for r in rows[:top_n]:
        if r["kind"] == "FLAT":
            continue
        statement = _statement(r["service"], r["kind"], r["baseline_total"], r["current_total"], r["change_adjusted_for_days"], r["change_percent"], A["label"], B["label"])
        if r["significant"]:
            findings.append({"service": r["service"], "kind": r["kind"], "facts": r, "statement": statement,
                             "possible_explanations": HYPOTHESES[r["kind"]], "suggested_next_steps": NEXT_STEPS[r["kind"]]})
        else:
            minor.append({"service": r["service"], "kind": r["kind"], "statement": statement})
    notes = []
    # Supporting evidence for the largest significant mover: which usage types changed (optional, degrades gracefully).
    drill = None
    top = next((r for r in rows if r["significant"] and r["service"] != "[unrecognized name]"), None)
    if top:
        try:
            ex = {"Dimensions": {"Key": "SERVICE", "Values": [top["service"]]}}
            ua, _ = _filtered_usage(a0, a1, "USAGE_TYPE", ex)
            ub, _ = _filtered_usage(b0, b1, "USAGE_TYPE", ex)
            xa, _e1 = _totals_by_key(ua["results"])
            xb, _e2 = _totals_by_key(ub["results"])
            moves = []
            for k in set(xa) | set(xb):
                ch = (xb.get(k, 0.0) / nb - xa.get(k, 0.0) / na) * nb
                moves.append({"usage_type": k, "baseline_total": round(xa.get(k, 0.0), 4), "current_total": round(xb.get(k, 0.0), 4), "change_adjusted_for_days": round(ch, 4)})
            moves.sort(key=lambda m: abs(m["change_adjusted_for_days"]), reverse=True)
            drill = {"service": top["service"], "top_usage_type_changes": moves[:5],
                     "meaning": "Usage types are AWS billing line categories. They show where inside the service the change sits, not why it happened."}
        except (ClientError, _Capped):
            notes.append(f"The usage-type breakdown for {top['service']} could not be retrieved, so that supporting evidence is missing.")
    # Unusual days in the current period.
    anomalies, anomaly_note = [], None
    try:
        dd, _ = _usage(b0, b1, "DAILY", None, before_credits=True)
        series = [(p["TimePeriod"]["Start"], _amt(p["Total"][METRIC]["Amount"])) for p in dd["results"]]
        anomalies, anomaly_note = daily_anomalies(series)
    except (ClientError, _Capped):
        anomaly_note = "daily data could not be retrieved, so unusual days were not checked"
    if anomaly_note:
        notes.append(anomaly_note[0].upper() + anomaly_note[1:] + ".")
    # Confidence: a published rule, not a judgement.
    reasons, level = [], "HIGH"
    if na != nb:
        level = "LOW"
        reasons.append(f"the periods have different lengths ({na} and {nb} days), so figures are adjusted per day and comparisons are approximate")
    if est_a or est_b or not B["all_days_complete"] or not A["all_days_complete"]:
        level = "LOW" if level == "LOW" else "MEDIUM"
        reasons.append("at least one period is estimated or not fully complete, so its figures can still change")
    if max(ga, gb) < 1.0:
        level = "LOW"
        reasons.append("total spend is under $1, so changes may be noise")
    if not reasons:
        reasons.append("both periods are complete, equal in length and not estimated")
    comparability = {"like_for_like": na == nb and not (est_a or est_b), "statement": (
        f"Both periods are {na} days long." if na == nb else f"The periods differ in length ({na} and {nb} days); figures are adjusted per day.")
        + (" At least one period contains estimated or incomplete data." if (est_a or est_b or not B["all_days_complete"] or not A["all_days_complete"]) else " Neither period is marked estimated.")}
    credit_ctx = _credit_context(a0, a1, b0, b1)
    if credit_ctx is None:
        notes.append("Credit information could not be retrieved; the figures are charges before credits.")
    elif credit_ctx["current"]["credits_and_refunds"] < 0 or credit_ctx["baseline"]["credits_and_refunds"] < 0:
        notes.append("Credits or refunds applied in these periods. The figures here are charges before credits (consumption); see credit_context for the net amounts.")
    pct_total = round((bpd - apd) / apd * 100, 1) if apd > 0 else None
    headline = (f"Consumption before credits was {_money(gb)} over {nb} days in {B['label']}, versus {_money(ga)} over {na} days in {A['label']}. "
                f"Per day: {_money(bpd)} versus {_money(apd)}" + ("" if pct_total is None else f" ({pct_total:+.1f}%)") + ".")
    return _envelope(
        "investigate_cost_change", basis="charges before credits and refunds",
        reporting_contract={"headline_and_statements": "built by code from the figures; observed facts only",
                            "possible_explanations": "generic hypotheses chosen by the kind of change; NOT findings and not evidence of cause",
                            "alerts": "P0 critical cost anomalies from the fixed rules in alert_rules; an empty list means none matched; statements are observed facts, not causes",
                            "missing_evidence": "what this analysis cannot see", "confidence": "set by a published rule, see confidence.rule"},
        baseline_period=A, current_period=B, headline=headline,
        totals={"baseline": round(ga, 4), "current": round(gb, 4), "baseline_per_day": round(apd, 4), "current_per_day": round(bpd, 4),
                "change_per_day_percent": pct_total, "change_adjusted_for_days": round(total_norm, 4)},
        significance_rule=f"flagged when the day-adjusted change is at least ${SIGNIFICANT_ABS:.2f} and is new or stopped spend, or at least {SIGNIFICANT_PCT:.0f}% of the baseline",
        alerts=p0_alerts(anomalies, rows), alert_rules=P0_RULES,
        findings=findings, minor_findings=minor, services_compared=len(rows), supporting_evidence=drill,
        comparability=comparability,
        unusual_days={"rule": f"a day is flagged when it is at least ${DAILY_MIN_EXCESS:.2f} above the median day and its modified z-score is at least {DAILY_Z:.0f}", "days": anomalies},
        credit_context=credit_ctx, missing_evidence=MISSING_EVIDENCE,
        confidence={"level": level, "reasons": reasons, "rule": "LOW if period lengths differ or total spend is under $1; MEDIUM if any period is estimated or incomplete; otherwise HIGH"},
        includes_estimated=bool(est_a or est_b), notes=notes + (["Served partly or fully from a short-lived cache."] if ca or cb else []))

TOOLS = {"get_cost_summary": get_cost_summary, "get_service_costs": get_service_costs, "compare_cost_periods": compare_cost_periods,
         "get_regional_costs": get_regional_costs, "get_cost_forecast": get_cost_forecast,
         "resolve_period": resolve_period, "investigate_cost_change": investigate_cost_change}


def _args_sha(args):
    """Short fingerprint of a tool's arguments. The hook and every tool Lambda compute it the same way, so a trace can join them."""
    return hashlib.sha256(json.dumps(args, sort_keys=True, default=str).encode()).hexdigest()[:12]


def lambda_handler(event, context):
    full = context.client_context.custom["bedrockAgentCoreToolName"]
    tool = full.split("___", 1)[-1]
    cid = getattr(context, "aws_request_id", None)
    print(json.dumps({"layer": "cost-lambda", "tool": tool, "args": event, "args_sha": _args_sha(event), "cid": cid}, default=str)[:1500])
    # The function only ever reads the account it is deployed in.
    arn = getattr(context, "invoked_function_arn", "") or ""
    if arn and f":{ACCOUNT_ID}:" not in arn:
        return {"error": "WRONG_ACCOUNT", "message": "This function is not authorized for this account.", "data_available": False}
    fn = TOOLS.get(tool)
    if fn is None:
        return {"error": "UNKNOWN_TOOL", "message": "No such tool.", "data_available": False}
    try:
        result = fn(event if isinstance(event, dict) else {})
    except Invalid as e:
        result = {"error": "INVALID_REQUEST", "message": str(e), "data_available": False}
    except _Capped:
        result = {"error": "CE_DAILY_CAP_REACHED", "message": f"The daily limit of {DAILY_CE_CALL_CAP} Cost Explorer requests has been reached. Try again tomorrow.", "data_available": False}
    except ClientError as e:
        result = _ce_error(e)
    except Exception as e:  # never leak internals to the model
        print(json.dumps({"layer": "cost-lambda", "unexpected": type(e).__name__, "detail": str(e)[:300], "cid": cid}))
        result = {"error": "INTERNAL_ERROR", "message": "The cost tool failed unexpectedly. No data was returned.", "data_available": False}
    print(json.dumps({"layer": "cost-lambda", "tool": tool, "ok": "error" not in result, "error": result.get("error"), "alerts": len(result.get("alerts") or []), "cid": cid}))
    return result
