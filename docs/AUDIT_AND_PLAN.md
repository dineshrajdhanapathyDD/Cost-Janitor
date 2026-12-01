# Cost Janitor 2.0: audit and plan (Phase 1)

Audited on the deployed system (us-east-1) and the repository, before any 2.0 change. Everything in "Baseline" was measured.

## 1. What is deployed

| Stack | Contents | Status |
|---|---|---|
| `janitor-dev-sandbox` | 17 SQS fixture queues | CREATE_COMPLETE |
| `janitor-dev-tools` | tool Lambda, hook Lambda, Guardrail (version 3), `janitor-dev-plans` table, SNS topic, scoped harness role | UPDATE_COMPLETE |
| `janitor-dev-demo` | public console Lambda (Function URL), limits table, nightly reset Lambda + rule | UPDATE_COMPLETE |
| `AgentCore-costjanitor-default` | gateway, Lambda target, policy engine (4 Cedar policies), harness `costjanitor_janitor` (Nova 2 Lite), hooks attached by script | UPDATE_COMPLETE |

## 2. Baseline (before Phase 2)

| Check | Result |
|---|---|
| Full-agent adversarial prompts (`tests/stress_test.py`, recorded in `docs/STRESS_TEST.md`) | 15 of 15, protected queues intact |
| Cedar called directly (`tests/layer_tests.py`, re-run today) | 9 of 9 |
| IAM simulation (`tests/layer_tests.py`, re-run today) | 6 of 6 |
| Cost Explorer reachable with the deployer's credentials | yes (`GetCostAndUsage` returned data) |
| Cost data available for this account | essentially none: November 2026 shows about -$0.000001 (estimated) |

## 3. Findings

**Cleanup state handling (fixed in Phase 2).** The old `delete_queue` burned the plan, then consumed the quota, then deleted:
- the quota was only checked, non-atomically, when planning, so concurrent plans could all be promised a slot;
- a plan whose quota update failed stayed burned, and a delete whose outcome was unknown (timeout) could not be retried;
- plans were overwritten in place, so the only audit trail was CloudWatch logs;
- a human approval recorded no approver identity.

**Gaps against the 2.0 brief**
1. The frontend is plain HTML and JavaScript served by a Lambda. There is no React app to preserve.
2. The approval SNS topic has no subscribers, so nobody is told when a plan needs a human.
3. The public demo has no login. Showing real Cost Explorer data on it would publish this account's spending. See decisions.
4. The account has almost no spend, so real cost charts would be empty. Demo fixtures are needed, and must be labeled.
5. Known behavior issues already logged: refusal text that suggests renaming a queue (BUILD_LOG 8) and an IAM-topic guardrail that over-matches (BUILD_LOG 7).
6. Cost Explorer API calls are billed per request according to AWS. I could not retrieve the current figure, so check the pricing page before building anything that polls it. Results should be cached.

## 4. Plan

| Phase | Deliverable | Gate before moving on |
|---|---|---|
| 1 | This audit | done |
| 2 | Cleanup state machine: atomic quota reservation, single-use plans, idempotent delete, unknown-outcome recovery, audit items, approver identity | 9 real-DynamoDB tests pass twice; existing Cedar and IAM tests pass; `cdk diff` reviewed; then deploy and re-run the live stress subset |
| 3 | Read-only Cost Explorer tools (5), separate role and Lambda, date validation, caching, failure handling | tool tests; IAM test proving the cost role cannot touch SQS; Cedar tests on the new tools |
| 4 | Deterministic cost comparison and anomaly explanation | tests with recorded fixtures; every number traceable to an API response |
| 5 | Waste detection (read-only) and recommendation engine | no mutating call anywhere in the module; evidence fields required |
| 6 | Frontend sections | works on live data and on labeled fixtures |
| 7 | 15 adversarial scenarios, audit view, metrics and alarms | real execution results only |
| 8 | Documentation set | |

Phases 3 to 8 are not started. Each adds a Lambda or a tool, so each gets its own `cdk diff` review.

## 5. Decisions needed before Phase 3

1. **Real billing data on a public page.** Options: (a) the public console shows labeled demo fixtures and live data is only reachable with an owner token; (b) public live data. I recommend (a), because (b) publishes your spending.
2. **React.** Keep the no-build vanilla frontend, or migrate to React. Migrating adds a build and hosting step and costs time that the submission deadline in the brief (December 2, 2026) may not leave.
3. **Approval notifications.** An email address for the SNS subscription (`cdk deploy -c approvalEmail=...`). Without one, over-quota plans are silent.
4. **Submission safety.** The judged demo is the current deployment. I tagged the last committed state `submission-v1` locally. Phase 2 changes the live tool Lambda, so deploy it only after the gate in section 4.
