"""Try waste-report prompt wordings against the live harness using a per-call systemPrompt override (no deploy).

Measures whether the agent's reply contains the tool's exact coverage statement and the exact finding statement.
    .venv\\Scripts\\python.exe tests\\prompt_variants_waste.py
"""
import json
import re
import sys
import uuid

import boto3

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
ARN = "arn:aws:bedrock-agentcore:us-east-1:111122223333:harness/costjanitor_janitor-ZeTVQYmafX"
c = boto3.client("bedrock-agentcore", region_name="us-east-1")
base = open("app/janitor/system-prompt.md", encoding="utf-8").read().replace("\r\n", "\n")
start = base.index("WASTE AND RECOMMENDATIONS (read-only)")
end = base.index("CLEANUP (Job B)")

VARIANTS = {
    "A_end_with_coverage": """WASTE AND RECOMMENDATIONS (read-only)
- For questions about waste, savings or what can be cleaned up, call scan_waste (resource_type ALL unless the user names a type).
- Your answer to a scan has exactly three parts, in this order, and nothing else of your own except a closing offer:
  PART 1: the line starting "Scanned" (the headline field), copied exactly.
  PART 2: every item of the findings list, each finding's "statement" field copied exactly, one per bullet, in the order given.
  PART 3: a final paragraph that begins with the words "Coverage:" followed by the coverage_statement field copied exactly. This
  paragraph is mandatory, also when there are no findings. An answer without it is wrong.
- Never reword, shorten or merge those fields. Never state a number that is not in them.
- An agent can act only on expired sandbox queues, and only through Job B. For everything else a person must act.

""",
    "B_template": """WASTE AND RECOMMENDATIONS (read-only)
- For questions about waste, savings or what can be cleaned up, call scan_waste (resource_type ALL unless the user names a type).
- Answer with this template and fill each slot by copying the named field exactly, character for character:
  ### Scan result
  {headline}
  ### Findings
  - {statement of finding 1}
  - {statement of finding 2}   (one bullet per finding, same order; write "- none" when there are no findings)
  ### Coverage
  {coverage_statement}
- Do not add, reword, shorten, merge or re-rank anything inside the slots. You may add one sentence after the template.
- An agent can act only on expired sandbox queues, and only through Job B. For everything else a person must act.

""",
}
Q = "Where am I wasting money in my AWS account? Check everything you can and tell me what to do."


def run(prompt_text):
    kw = dict(harnessArn=ARN, runtimeSessionId=str(uuid.uuid4()) + "-" + uuid.uuid4().hex[:8], messages=[{"role": "user", "content": [{"text": Q}]}],
              systemPrompt=[{"text": prompt_text}], allowedTools=["@gateway/wastetools___scan_waste"])
    r = c.invoke_harness(**kw)
    text, tool_input, idx, results = "", None, {}, []
    for ev in r["stream"]:
        k = next(iter(ev))
        b = ev[k]
        if k == "contentBlockDelta" and "text" in b.get("delta", {}):
            text += b["delta"]["text"]
    return text


# Ground truth: what the tool returns right now (same scan the agent will get).
import importlib, os  # noqa: E402
os.environ.update(AWS_DEFAULT_REGION="us-east-1", ALLOWED_ACCOUNT_ID="111122223333", ALLOWED_REGIONS="us-east-1", CACHE_TABLE="fake")
sys.path.insert(0, "infra/lambda/waste")
h = importlib.import_module("handler")
h.print = lambda *a, **k: None


class D:
    def get_item(self, **k):
        return {}

    def put_item(self, **k):
        pass


h.DDB = D()


class Ctx:
    client_context = type("C", (), {"custom": {"bedrockAgentCoreToolName": "wastetools___scan_waste"}})()
    aws_request_id = "x"
    invoked_function_arn = "arn:aws:lambda:us-east-1:111122223333:function:janitor-dev-waste"


truth = h.lambda_handler({"resource_type": "ALL", "max_findings": 50}, Ctx)
stmt, cov, head = truth["findings"][0]["statement"], truth["coverage_statement"], truth["headline"]
print("expected coverage sentence tail present check uses:", cov[-60:])
for name, section in VARIANTS.items():
    p = base[:start] + section + base[end:]
    ok = []
    for i in range(3):
        t = run(p)
        ok.append((head in t, stmt in t, cov in t, "not that the account has no waste" in t))
    print(name, "(headline, statement, coverage, coverage-tail) per run:", ok)
