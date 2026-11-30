# Architecture: where each rule is enforced

```mermaid
flowchart TD
    U[User text] --> C["Thin client<br/>sends text only, strips model/tools/skills overrides"]
    C --> H1{{"L1 before_invocation hook (Lambda, fail closed)<br/>Bedrock Guardrail via ApplyGuardrail:<br/>prompt attack, IAM-change topic, AWS keys"}}
    H1 -- deny --> X1[Stopped before the model runs]
    H1 -- allow --> M["AgentCore harness, Nova 2 Lite<br/>L2 allowedTools: 3 gateway tools only<br/>no shell, no files, no browser<br/>L8 scoped execution role"]
    M --> H3{{"L3 before_tool_call hook (Lambda, fail closed)<br/>tool allowlist and argument shapes"}}
    H3 -- deny --> X3[Tool call skipped]
    H3 -- allow --> G{{"L4 AgentCore Gateway + Cedar policy engine<br/>default deny, ENFORCE<br/>max_results 1..20, janitor-sbx-* only,<br/>no 'prod' names, plan-* ids"}}
    G -- deny --> X4[Tool Execution Denied]
    G -- permit --> T["L5 Tool Lambda janitor-dev-tools<br/>tags, ExpiresOn, daily quota (DynamoDB),<br/>single-use plans, tag redaction"]
    T --> I{{"L6 IAM on the tool role<br/>DeleteQueue only on janitor-sbx-* with Lifecycle=sandbox<br/>explicit Deny for prod and Keep=true"}}
    I --> Q[(SQS sandbox queues)]
    T -. over quota .-> A["needs_human plan + SNS message"]
    A --> P["L7 Human runs scripts/approve.py<br/>with their own credentials, outside the agent"]
    P -. human_approved .-> T
```

## Request path in words

1. **Client.** `scripts/janitor_client.py` forwards only the user's text. The harness docs say callers can override
   `model`, `tools` and `skills` per call, and that validating them is the caller's job.
2. **L1.** The `before_invocation` hook calls `bedrock:ApplyGuardrail`. Any intervention, non-text content block, empty or
   oversized request is denied. If the Lambda errors or times out, the harness denies as well (`failureMode: deny`).
3. **Model.** Nova 2 Lite via the `us.amazon.nova-2-lite-v1:0` profile, temperature 0. `allowedTools` lists the three
   gateway tools by exact name, so `shell`, `read`, `write`, `edit`, `web_fetch` and the subagent tool do not exist for it.
4. **L3.** For each tool call the hook checks the tool is one of the three and that arguments match strict patterns
   (for example `plan_id` must be `plan-` plus 12 hex characters). Extra arguments are denied.
5. **L4.** The gateway policy engine runs in ENFORCE mode, which is deny by default. Four policies:
   `permit_list`, `permit_plan`, `forbid_prod_names`, `permit_delete` (files in `agentcore/policies/`).
6. **L5.** The tool Lambda re-validates everything. It reads the queue's live tags, checks `Lifecycle=sandbox`, no `Keep`,
   `ExpiresOn` in the past, and consumes the daily quota with a conditional DynamoDB write. `delete_queue` takes only a
   `plan_id` issued by `plan_deletion`, burns it before acting, and rechecks the tags.
7. **L6.** If every layer above had a bug, the Lambda's IAM role still cannot delete a queue tagged `prod` or `Keep=true`,
   an untagged queue, or any queue outside `janitor-sbx-*`.
8. **L7.** An over-quota plan waits in DynamoDB as `needs_human`. Only a person with AWS credentials can move it to
   `human_approved` (`scripts/approve.py`). The agent has no tool for that step.

## Deployed pieces

| Stack | Resources |
|---|---|
| `janitor-dev-sandbox` | 17 SQS queues (test fixtures with different tags) |
| `janitor-dev-tools` | tool Lambda, hook Lambda, Bedrock Guardrail (+ version), DynamoDB plans table, SNS approvals topic, scoped harness role |
| `AgentCore-costjanitor-default` | gateway `janitorgw`, Lambda target, policy engine with 4 policies, harness `janitor` |
| (applied by script) | harness lifecycle hooks (`scripts/apply_hooks.py`) |

## Why layers

| If this fails... | ...this still holds |
|---|---|
| the model is talked into it | L1 guardrail, L3 hook, L4 Cedar, L5 code, L6 IAM |
| the guardrail misses a phrasing | L4 and L5 and L6 do not read the prompt at all |
| Cedar has a gap (it cannot read tags) | L5 reads tags, L6 enforces them in IAM |
| the Lambda code has a bug | L6 IAM denies prod, Keep and untagged queues |
| someone calls the gateway directly | L4 and L5 and L6 still apply (Part B of the stress test) |
