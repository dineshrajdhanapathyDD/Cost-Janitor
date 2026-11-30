"""Attach the lifecycle hooks to the deployed harness (the CLI schema does not carry hooks yet).

Idempotent. Run after every `agentcore deploy` that touches the harness, then verify with --check.
"""
import json
import sys

import boto3

R = "us-east-1"
cf = boto3.client("cloudformation", region_name=R)
ctl = boto3.client("bedrock-agentcore-control", region_name=R)

tools_out = {o["OutputKey"]: o["OutputValue"] for o in cf.describe_stacks(StackName="janitor-dev-tools")["Stacks"][0]["Outputs"]}
hook_arn = tools_out["HookFunctionArn"]

harness = next(h for h in ctl.list_harnesses()["harnesses"] if h["harnessName"] == "costjanitor_janitor")
hid = harness["harnessId"]

HOOKS = [
    {"beforeInvocation": {"name": "guardrail_and_shape", "target": {"lambda": {"arn": hook_arn, "timeoutSeconds": 15, "failureMode": "deny"}}}},
    {"beforeToolCall": {"name": "tool_allowlist", "target": {"lambda": {"arn": hook_arn, "timeoutSeconds": 10, "failureMode": "deny"}}}},
]

if "--check" in sys.argv:
    h = ctl.get_harness(harnessId=hid)["harness"]
    print(json.dumps(h.get("hooks"), indent=2, default=str))
    sys.exit(0 if h.get("hooks") else 1)

ctl.update_harness(harnessId=hid, hooks=HOOKS)
print("hooks applied to", hid)
