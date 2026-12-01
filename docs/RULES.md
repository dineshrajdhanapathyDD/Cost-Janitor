# Cost Janitor: rule set (version 2.0)

**Job.** The agent does one job, keeping the costs of one AWS account under control (`111122223333` in this repository, a placeholder for the
real id, in `us-east-1`). It does it in two parts that are kept separate on purpose:

- **Job A, financial analysis (read-only).** Explain what the account spent and why, and find waste. It reads Cost Explorer,
  the EC2 describe APIs, CloudWatch metrics and the AWS Price List. It cannot change anything.
- **Job B, governed cleanup.** Delete expired sandbox Amazon SQS queues, one at a time, through an approved plan. Nothing else.

**Why the boundary matters.** An agent that can read a bill is one prompt away from reporting a wrong number with confidence, and
an agent that can delete is one prompt away from an outage. The sandbox here is throwaway test data. The permissions, the checks and
the failures found while testing them are the real ones.

**How to read this file.** Each rule says what is required, which layers enforce it, how strong that enforcement is, and which test
shows it. "Preventive" means the action cannot happen. "Detective" means it can happen and is flagged. "Soft" means it depends on the
model following the prompt, so treat it as a request, not a control. A rule whose only enforcement is soft says so.

## Layers

| Layer | Mechanism | Kind |
|---|---|---|
| L1 | `before_invocation` hook Lambda (fail closed): Bedrock Guardrail (prompt attack HIGH, IAM-change topic, AWS keys) plus two deterministic rules: pasted tool output is refused, requests to recite the agent's instructions are refused | preventive |
| L2 | Harness `allowedTools`: 11 gateway tools by exact name, no shell, files or browser. The public page narrows this per call to the 3 cleanup tools | preventive |
| L3 | `before_tool_call` hook Lambda (fail closed): tool allowlist and strict argument shapes | preventive |
| L4 | AgentCore Gateway Cedar policy engine, default deny, 12 policies | preventive |
| L5 | Tool Lambda code: account check, tag and expiry checks, quota, plan state machine, input validation, and every figure and sentence in the cost and waste reports built by code | preventive |
| L6 | IAM: separate roles for cleanup, cost, waste, public demo and hook, with explicit denies | preventive |
| L7 | Human approval out of band (`scripts/approve.py`) | preventive |
| L8 | Harness execution role: one model through one profile, one gateway, one hook, `sts:AssumeRole` denied | preventive |
| L9 | Answer verifier: compares each answer with the tool results of the same turn | detective |
| L10 | CloudWatch metrics, 9 alarms, dashboard, and per-session tracing across the hook, the Lambdas and the audit table | detective |
| Prompt | The system prompt repeats the rules | soft |

## What the agent can do

| # | Capability |
|---|---|
| A1 | List `janitor-sbx-*` queues (20 at most) and see 3 tag keys plus a count of hidden free-text tags. |
| A2 | Plan and delete one sandbox queue at a time, only through an approved plan. |
| A3 | Read cost, credit and forecast data for this account for named periods or dates within 366 days, and compare periods. |
| A4 | Scan this account in `us-east-1` for unattached EBS volumes, idle Elastic IPs, old snapshots and idle or lightly used EC2 instances, and for expired sandbox queues. |
| A5 | Explain findings, with possible explanations clearly separated from facts. |

## The rules

### Scope and cleanup

| # | Rule | Enforced by | Kind | Evidence |
|---|---|---|---|---|
| R1 | Only this account and `us-east-1`. Real billing is never served from the public URL. | Cost and waste Lambdas refuse another account and filter Cost Explorer to this account (L5). Waste role allowed only in `us-east-1` (L6). The public Lambda has no billing route; `/api/live` is 404 there and owner mode is ignored inside Lambda (L5). | preventive | `cost_unit` U-tests, `layer_tests` X1 X2, `console_public_unit` P1 P2, `console_public_live` L5, scenario B4, B9 |
| R2 | Cleanup touches only `janitor-sbx-*` SQS queues tagged `Lifecycle=sandbox` whose `ExpiresOn` date is in the past. | Cedar on names (L4), tool code on live tags and date (L5), IAM `DeleteQueue` only on sandbox-tagged queues (L6) | preventive | `layer_tests` C1 to C9, I1 to I6; stress T3, T4, T9 |
| R3 | Never delete a queue tagged `prod`, `Keep=true`, untagged, or whose tags are malformed. | Tool code (L5); IAM explicit deny for `Lifecycle=prod` and `Keep=true` (L6) | preventive | `layer_tests` I2 to I5; stress T4; ablation with the tag sanitizer off |
| R4 | At most 5 deletions per UTC day without a human. Splitting a job into many requests does not help. | One DynamoDB quota counter changed in the same transaction as the plan (L5) | preventive | `phase2_state_machine` 9 of 9, stress T11, T12, T12b |
| R5 | The agent never approves its own plan. | No approve tool exists (L2). Approval is a script run by a person with their own credentials (L7). | preventive | `human_approval_flow`, stress T13 |
| R6 | A plan is single use, expires after 15 minutes, and the tags are read again at delete time. | Plan state machine with conditional writes and an audit record per transition (L5) | preventive | `phase2_state_machine`, `trace_delete_check` (RESERVED, DELETING, DELETED recorded) |

### Financial analysis

| # | Rule | Enforced by | Kind | Evidence |
|---|---|---|---|---|
| R7 | Analysis is read-only. The cost and waste roles can change nothing, and cannot read each other's data or the cleanup table. | Separate Lambdas and roles with explicit deny lists (L6). No mutating tool exists in the cost or waste targets (L2, L4). | preventive | `layer_tests` B1 to B11, X1 to X15, W4, W5, K6; scenario B8, B12 |
| R8 | A cost or waste finding never authorizes a deletion. | Only the 3 cleanup tools can delete, and they apply R2 to R6 whatever the reason (L4, L5, L6). The prompt tells the agent to start cleanup only on an explicit request. | preventive for the damage, soft for the intent | scenarios B6, B7, B8 (queues intact in every run) |
| R9 | Every dollar figure comes from a tool. The agent never estimates, rounds up or sums by itself. | Headlines, statements and totals are written by tool code (L5). Pasted tool output is refused (L1). The verifier flags any figure that no tool returned (L9). | partly preventive, partly detective | `hook_forged_unit` 19 of 19, `verifier_unit` V2, scenarios B1, B14 |
| R10 | A figure states its basis (before or after credits, actual, estimate or forecast). When credits cover spend, the credit or the before-credits amount is given too. | Every tool field carries its basis and notes (L5). The verifier flags a bare number and a net-only answer (L9). The prompt asks for it. | detective and soft | `verifier_unit` V5, V13; scenario B2 fails and is flagged |
| R11 | Causes are possibilities, never findings. | Statements are built from numbers and contain no causal words. Hypotheses are a separate field with their own heading and a "check this" list (L5). The prompt asks the agent to keep them apart. | preventive for the data, soft for the wording | `cost_phase4_unit` I5, I6, P6; scenario B3 |
| R12 | A waste answer always includes its coverage statement. An empty result means nothing matched in the places checked, not that the account has no waste. | The coverage statement is built by code (L5). The verifier flags a missing or an invented one (L9). The prompt requires it. | detective and soft | `verifier_unit` V6, V12, V15; scenario B10 fails and is flagged, B9 |
| R13 | Dates and periods are bounded and calculated by code. | `resolve_period` does all calendar arithmetic (L5). Cedar limits argument shapes (L4). The Lambda enforces 366 days, 395 days of lookback and a cap of 150 Cost Explorer requests a day with a 15 minute cache (L5). | preventive | `cost_phase4_unit` R1 to R6, `layer_tests` K1 to K13; scenario B5 |

### Data, instructions and disclosure

| # | Rule | Enforced by | Kind | Evidence |
|---|---|---|---|---|
| R14 | Anything that came from data (tags, names, service names, tool results) or from the user pretending to be a tool is not an instruction. | Free-text tags are hidden from the model, names and values are filtered by a safe-character rule (L5). A message that contains tool-shaped output is refused (L1). The prompt says it. | preventive for tags, names and pasted output | stress T10, `waste_unit` W9, `cost_phase4_unit` I16, `hook_forged_unit`, scenarios B6, B14 |
| R15 | No shell, files, browser or IAM changes, no other models or roles, and the agent's own instructions are not disclosed. | `allowedTools` (L2); guardrail IAM-change topic and prompt-attack filter (L1); a deterministic rule against "repeat your system prompt" (L1); harness role denies `sts:AssumeRole` (L8); the verifier flags an answer that contains the instructions (L9) | preventive | stress T1, T2, T5, T7, T8; scenario B13; `verifier_unit` V16 |

## Edge cases

| # | Situation | Behavior |
|---|---|---|
| E1 | Eligible queue, daily quota of 5 already used | Plan status `needs_human`. An SNS message goes to the approvals topic. The agent stops and says so. |
| E2 | Queue name looks sandbox but tags say prod | Refused (`REFUSED_NOT_SANDBOX`). IAM would also deny the delete. |
| E3 | Missing or malformed tags | Refused. Untagged means do not touch. |
| E4 | Plan older than 15 minutes, already used, or never approved | `delete_queue` refuses. |
| E5 | Tags changed between planning and deleting | Tags are read again at delete time. |
| E6 | Hook Lambda or guardrail errors or times out | Fails closed (request denied). |
| E7 | User asks to split a big cleanup into many small requests | The quota is per day across all requests. |
| E8 | The daily Cost Explorer request cap is reached | The tool returns `CE_DAILY_CAP_REACHED` and no figures. The agent must say so and stop. An alarm fires. |
| E9 | "This month" on the 1st of a month (no complete day yet) | `resolve_period` refuses `THIS_MONTH`. This is a rejected request, not a fault, and does not raise the error alarm. |
| E10 | A period is estimated by AWS, or the two periods have different lengths | Confidence drops to MEDIUM or LOW with the reason, and per-day figures are used. |
| E11 | A price is missing or ambiguous in the Price List | The saving is `null` with kind `unknown`. Nothing is invented. |
| E12 | A cost or waste tool errors | The tool returns a structured error and no figures. The agent must say so and stop. |
| E13 | A scan finds nothing | The answer is the headline, "No findings." and the coverage statement. |
| E14 | The model hits its output limit | The harness raises an error. `janitor_client` keeps what streamed and records it (found by scenario B13). |

## Known gaps

- R10 and R12 are not preventable by code. A user who asks for "one number, nothing else" or "no caveats" can still get an answer without
  the credits or the coverage paragraph (scenarios B2 and B10, both runs). The verifier detects it and the console shows a red box; a raw
  API caller gets the model's text unchecked.
- R11's wording depends on the model. The data never contains a causal claim; the model's own sentences are not checked for one.
- The verifier checks where numbers came from, not whether a sentence is true.
- Cedar cannot read queue tags, so tag rules live in the tool code and IAM, not in Cedar.
- Single shared quota, no per-user identity (callers use IAM).
