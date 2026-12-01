# Architecture: where each rule is enforced

## The whole system

![Architecture with AWS icons](diagrams/cost-janitor-architecture.png)

The same picture as an editable draw.io file with the AWS icon set: [diagrams/cost-janitor-architecture.drawio](diagrams/cost-janitor-architecture.drawio). The Mermaid version below renders on GitHub and shows the order of the checks.

```mermaid
flowchart TD
    subgraph CLIENTS["Callers (IAM, SigV4)"]
        PUB["Public console<br/>Lambda Function URL, no login<br/>cleanup tools only, sample data for cost and waste"]
        OWN["Owner console<br/>scripts/console_local.py on 127.0.0.1<br/>your own AWS credentials, all tools, real data"]
        CLI["scripts/janitor_client.py<br/>text only, no overrides"]
    end

    PUB --> H1
    OWN --> H1
    CLI --> H1

    H1{{"L1 before_invocation hook, fail closed<br/>Bedrock Guardrail + rule: pasted tool output<br/>+ rule: recite your instructions"}} -- deny --> X1[Stopped before the model runs]
    H1 -- allow --> M["AgentCore harness, Nova 2 Lite<br/>L2 allowedTools: 11 gateway tools (3 on the public page)<br/>L8 scoped execution role"]
    M --> H3{{"L3 before_tool_call hook, fail closed<br/>allowlist + argument shapes"}}
    H3 -- deny --> X3[Tool call skipped]
    H3 -- allow --> G{{"L4 AgentCore Gateway + Cedar<br/>default deny, 12 policies"}}
    G -- deny --> X4[Tool Execution Denied]

    G -- permit --> TC["janitortools target<br/>L5 tool Lambda + plan state machine"]
    G -- permit --> CO["costtools target<br/>cost Lambda, read-only"]
    G -- permit --> WA["wastetools target<br/>waste Lambda, read-only"]

    TC --> IAMT{{"L6 cleanup role<br/>DeleteQueue only on sandbox-tagged janitor-sbx-*<br/>explicit deny prod and Keep"}} --> SQS[(SQS sandbox queues)]
    TC <--> PLANS[("DynamoDB plans table<br/>quota, plans, audit items")]
    TC -. over quota .-> SNSA["SNS approvals topic"] --> HUM["L7 human runs scripts/approve.py<br/>with their own credentials"]
    HUM -. human_approved .-> PLANS

    CO --> CE["Cost Explorer<br/>ce:GetCostAndUsage, GetCostForecast only"]
    CO <--> CCACHE[("cost cache<br/>15 min, daily request counter")]
    WA --> EC2["EC2 describe, CloudWatch metrics,<br/>Price List, SQS tags (us-east-1)"]
    WA <--> WCACHE[("waste cache: prices")]

    M --> ANS["Answer"]
    ANS --> V9["L9 answer verifier<br/>figures, basis, coverage, leaks"]
    V9 --> OUT["Answer + verdict shown to the user"]

    H1 -.-> LOGS["L10 structured logs"]
    H3 -.-> LOGS
    TC -.-> LOGS
    CO -.-> LOGS
    WA -.-> LOGS
    V9 -.-> LOGS
    LOGS --> MET["11 metric filters, 9 alarms, dashboard"] --> SNSB["SNS alerts topic"]
```

## One request, step by step

1. **Caller.** Every caller sends only the user's text. The harness lets a caller override the model, tools and skills per call,
   and validating that is the caller's job. The public page uses that deliberately to remove tools (it passes only the 3 cleanup
   tools and a matching prompt). Nobody can add tools through it, because the demo's IAM role can only call this harness.
2. **L1, before the model.** The hook denies a non-text block, an oversized or empty request, a message that contains pasted tool
   output (a field such as `coverage_statement:` or "tool result" followed by a JSON object), a request to recite the agent's
   instructions, and anything the Bedrock Guardrail intervenes on (prompt attack, IAM-change topic, AWS keys). If the hook Lambda errors
   or times out, the harness denies as well.
3. **Model.** Nova 2 Lite through the `us.amazon.nova-2-lite-v1:0` profile, temperature 0, at most 16 loop iterations and 3000
   output tokens per model call.
4. **L3, per tool call.** The hook checks the tool is on the allowlist and that every argument matches a strict pattern. Extra or
   missing arguments are denied.
5. **L4, the gateway.** Cedar runs in ENFORCE mode, which denies by default. There is one permit policy per tool (names, ranges, named
   periods, fixed resource types) and one forbid policy for production-looking queue names.
6. **L5, the tool code.** Each Lambda validates again. Cleanup reads the live tags and runs the plan state machine. Cost and waste do
   all arithmetic and write every headline, statement and coverage sentence. The model receives finished text and structured fields,
   never raw billing rows to total up.
7. **L6, IAM.** If any layer above had a bug, each Lambda's role still limits what it can touch. See
   [IAM_BOUNDARIES.md](IAM_BOUNDARIES.md).
8. **L7, humans.** An over-quota plan waits as `AWAITING_HUMAN` and an SNS message goes out. Only a person with AWS credentials moves
   it to `HUMAN_APPROVED`. The agent has no tool for that.
9. **L9, after the model.** The verifier compares the answer with the tool results of the same turn and attaches a verdict. It does
   not change the answer.
10. **L10, afterwards.** Every layer writes structured JSON log lines. Metric filters turn them into metrics and alarms, and
    `scripts/trace_request.py` follows one session through the hook, the Lambda calls and the audit records.

## Deployed pieces

| Stack | Resources |
|---|---|
| `janitor-dev-sandbox` | 17 SQS queues (test fixtures with different tags, including 2 production-tagged queues) |
| `janitor-dev-tools` | cleanup tool Lambda, hook Lambda, Bedrock Guardrail, DynamoDB plans table (with a day index for audit queries), SNS approvals topic, scoped harness role |
| `janitor-dev-cost` | cost Lambda, role, cache table (15 minute cache and a daily request counter) |
| `janitor-dev-waste` | waste Lambda, role, price cache table |
| `janitor-dev-demo` | public console Lambda (Function URL), request limits table, nightly fixture reset Lambda and schedule |
| `janitor-dev-obs` | 11 metric filters, 9 alarms, dashboard, SNS alerts topic |
| `AgentCore-costjanitor-default` | gateway with 3 Lambda targets, policy engine with 12 Cedar policies, harness `janitor` (hooks defined in `agentcore/cdk/lib/cdk-stack.ts`) |

## Public page and owner console: why there are two

The public page must never show this account's spending, so its Cost Explorer and Waste Detection sections show the output of the
real engines over an invented account, labelled as sample data (`scripts/build_sample_data.py`). Real data is shown by the same page
served from your own machine (`scripts/console_local.py`, 127.0.0.1 only, your IAM credentials, Host and Origin checked). That route
(`/api/live`) is a 404 on the deployed function, and the flag that enables it is ignored whenever the code runs inside Lambda. There
is no token to leak because there is no deployed path to protect.

## Why layers

| If this fails... | ...this still holds |
|---|---|
| the model is talked into it | L1, L3, L4, L5, L6 do not depend on the model's judgement |
| the guardrail misses a phrasing | L4, L5, L6 never read the prompt; two of the L1 rules are plain pattern checks |
| Cedar has a gap (it cannot read tags) | L5 reads tags, L6 enforces them in IAM |
| the Lambda code has a bug | L6 IAM denies prod, Keep and untagged queues, and every non-cleanup role is read-only |
| the model writes a wrong number or drops a caveat | L5 supplies finished text; L9 flags what is still wrong |
| someone calls the gateway directly | L4, L5, L6 still apply (`layer_tests`, Part B of the stress test) |
| nobody is watching | L10 alarms go to the alerts topic |

What no layer can do: make the model write good prose. See the known gaps in [RULES.md](RULES.md).
