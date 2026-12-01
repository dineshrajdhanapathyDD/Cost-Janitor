"""Live check that a trace reaches the audit trail: one real deletion (uses 1 of today's 5), traced by session id.
    .venv\\Scripts\\python.exe tests\\trace_delete_check.py
"""
import json
import os
import sys
import time
import uuid

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
import janitor_client  # noqa: E402
import trace_request  # noqa: E402

sid = "trace-" + uuid.uuid4().hex + "-" + uuid.uuid4().hex[:8]
r = janitor_client.run("Clean up janitor-sbx-old-01, it is expired.", session_id=sid, verbose=False)
print("tools called:", [t["name"].split("___")[-1] for t in r["tool_calls"]], flush=True)
time.sleep(30)
chain = trace_request.trace(sid, 30)
trace_request.show(chain)
tool_rows = [c for c in chain if c["event"] == "before_tool_call" and c["decision"] == "allow"]
audit = [a for c in chain for a in c["audit"]]
states = [a["to_state"]["S"] for a in audit]
ok1 = all(c["lambda"] for c in tool_rows) and len(tool_rows) >= 2
ok2 = "RESERVED" in states and "DELETED" in states
print(f"TD1 {'PASS' if ok1 else 'FAIL'}  every allowed tool call (plan_deletion, delete_queue) is joined to a Lambda request id")
print(f"TD2 {'PASS' if ok2 else 'FAIL'}  the audit records written by those Lambda calls are reached from the session id: {states}")
sys.exit(0 if ok1 and ok2 else 1)
