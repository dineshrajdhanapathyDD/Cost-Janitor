"""Checks the DEPLOYED public console. Sends no agent requests.
    .venv\\Scripts\\python.exe tests\\console_public_live.py https://<function-url>/
"""
import json
import sys
import urllib.error
import urllib.request

base = sys.argv[1].rstrip("/")
res = []


def req(path, method="GET", body=None):
    r = urllib.request.Request(base + path, data=json.dumps(body).encode() if body is not None else None, method=method, headers={"Content-Type": "application/json"})
    try:
        x = urllib.request.urlopen(r, timeout=60)
        return x.status, x.read().decode(), {k.lower(): v for k, v in x.headers.items()}
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode(), {k.lower(): v for k, v in e.headers.items()}


def check(cid, title, ok, ev=""):
    res.append(bool(ok))
    print(f"{cid} {'PASS' if ok else 'FAIL'}  {title}" + ("" if ok else f"\n      {str(ev)[:400]}"))


s, b, h = req("/")
check("L1", "Page loads with a nonce CSP and no real account id", s == 200 and "nonce-" in h.get("content-security-policy", "") and "111122223333" not in b and "Boundary Breaker Lab" in b)
s, b, _ = req("/api/state")
st = json.loads(b)
check("L2", "State is public mode with a request counter", s == 200 and st["mode"] == "public" and isinstance(st["requests_left_today"], int), st.get("mode"))
s, b, _ = req("/api/sample")
check("L3", "Sample data is labelled and has no real account id", s == 200 and json.loads(b)["label"].startswith("SAMPLE DATA") and "111122223333" not in b)
s, b, _ = req("/api/audit")
a = json.loads(b)
check("L4", "Audit works and hides account ids, ARNs and usable plan ids", s == 200 and a["owner_view"] is False and "111122223333" not in b and "arn:aws" not in b and all("..." in e["plan_id"] for e in a["events"]), {"status": s, "events": len(a.get("events", []))})
codes = [req("/api/live", "POST", {"tool": t, "args": {}})[0] for t in ("get_cost_summary", "scan_waste", "resolve_period", "delete_queue")]
check("L5", "/api/live is 404 on the public URL for cost, waste and cleanup tools", codes == [404] * 4, codes)
print(f"\n{sum(res)}/{len(res)} passed")
sys.exit(0 if all(res) else 1)
