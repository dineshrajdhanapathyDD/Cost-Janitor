# IAM boundaries: who can do what, and what is proven

Every Lambda has its own role, its own table and its own log group. A bug or a hijacked prompt in one cannot borrow another's
permissions. The roles below are the ones deployed by the CDK stacks in `infra/lib/`. Account ids are shown as `111122223333`.

## The roles

| Role | Used by | Can | Explicitly cannot |
|---|---|---|---|
| `janitor-dev-tools-role` | cleanup tool Lambda | `sqs:ListQueues` (this call has no resource-level permissions, the prefix filter is in code); read tags and attributes of `janitor-sbx-*`; **`sqs:DeleteQueue` only on `janitor-sbx-*` queues tagged `Lifecycle=sandbox`**; read, write and update items in the plans table, query its day index; publish to the approvals topic | `sqs:DeleteQueue` on any queue tagged `Lifecycle=prod` or `production`, or `Keep=true`, anywhere (explicit deny). Implicit deny for everything else: billing, EC2, IAM. |
| `janitor-dev-cost-role` | cost Lambda | `ce:GetCostAndUsage`, `ce:GetCostForecast` (Cost Explorer has no resource-level permissions); read, write and update items in its own cache table | explicit deny: `sqs:*`, `iam:*`, `sts:AssumeRole`, `organizations:*`, `account:*`, `budgets:*`, `billing:*`, `payments:*`, `aws-portal:*`, every `ce:Create*`, `Update*`, `Delete*`, `Tag*`, `Untag*`, `Start*`, `Provide*`, and `lambda:*`, `ec2:*`, `ebs:*`, `s3:*`, `rds:*`. It cannot touch the cleanup table. |
| `janitor-dev-waste-role` | waste Lambda | in `us-east-1` only (condition `aws:RequestedRegion`): `ec2:DescribeAddresses`, `DescribeVolumes`, `DescribeSnapshots`, `DescribeImages`, `DescribeInstances`, `cloudwatch:GetMetricStatistics`, `sqs:ListQueues`; `pricing:GetProducts`; read tags and attributes of `janitor-sbx-*` queues; read and write its own price cache | explicit deny: every mutating EC2 action (`Allocate`, `Associate`, `Attach`, `Create`, `Delete`, `Detach`, `Disassociate`, `Modify`, `Release`, `Reboot`, `Replace`, `Run`, `Start`, `Stop`, `Terminate`, `Enable`, `Disable`, `Copy`, `Import`, `Register`, `Deregister`), every SQS write, receive or purge, `iam:*`, `sts:AssumeRole`, `organizations:*`, `account:*`, **`ce:*`** (it cannot read billing), `budgets:*`, `billing:*`, `lambda:*`, `s3:*`, `rds:*`, and the destructive DynamoDB actions |
| `janitor-dev-hook-role` | hook Lambda | `bedrock:ApplyGuardrail` on the one guardrail | everything else (implicit) |
| `janitor-dev-harness-role` | the AgentCore harness | invoke one model, only through its inference profile (`bedrock:InferenceProfileArn` condition on the foundation-model ARN); `InvokeGateway` on this project's gateway; invoke the hook Lambda; workload identity tokens; its own runtime logs and metrics in the `bedrock-agentcore` namespace | explicit deny `sts:AssumeRole`. It cannot call the tool Lambdas directly: only the gateway does that. |
| `janitor-dev-demo-role` | public console Lambda | invoke harnesses named `costjanitor_janitor-*`; `InvokeGateway` on this gateway (for the sandbox listing); read and update the request-limit table; **`dynamodb:Query` on the plans table day index only** (for the audit view) | explicit deny: `InvokeAgentRuntimeCommand` and `InvokeAgentRuntimeCommandShell` (no shell into the runtime). No Cost Explorer, no EC2, no SQS. |
| `janitor-dev-reset-role` | nightly fixture reset | `sqs:GetQueueUrl`, `CreateQueue`, `TagQueue` on `janitor-sbx-*` and `janitor-prod-*`; `dynamodb:DeleteItem` on the plans table (clears the daily quota) | everything else (implicit). It cannot delete a queue. |

The observability stack creates no role: metric filters, alarms and the dashboard are CloudWatch resources, and alarms notify an SNS
topic.

## The Cedar layer in front

The gateway's policy engine runs in ENFORCE mode and denies by default. There are 12 policies (`agentcore/policies/`):

| Tool | Permitted only when |
|---|---|
| `list_queues` | `max_results` is 1 to 20 |
| `plan_deletion` | `queue_name` matches `janitor-sbx-*` |
| (forbid) `plan_deletion` | the name contains `prod`, `billing`, `..` or a space. A forbid always wins over a permit. |
| `delete_queue` | `plan_id` matches `plan-*` (the tool cannot be given a queue name) |
| `get_cost_summary` | dates look like `20YY-MM-DD`, granularity is `DAILY` or `MONTHLY` |
| `get_service_costs` | dates look like dates, `top_n` is 1 to 20 |
| `compare_cost_periods` | four dates, `top_n` 1 to 20 |
| `get_regional_costs`, `get_cost_forecast` | dates look like dates (and granularity for the forecast) |
| `resolve_period` | one of 8 named periods, or `20YY-MM` |
| `investigate_cost_change` | both periods are named periods or `20YY-MM`, `top_n` bounded |
| `scan_waste` | `resource_type` is one of 6 fixed values, `max_findings` 1 to 50 |

Cedar cannot read an SQS tag or tell whether a date is real. Those checks are in the tool Lambdas and in IAM.

## What cannot be bounded by IAM, and what covers it

| Gap | Cover |
|---|---|
| Cost Explorer permissions cannot be limited to a resource. | The cost role can only read; the Lambda adds the account filter and caps real requests at 150 a day with a 15 minute cache. |
| `sqs:ListQueues` cannot be limited to a prefix. | The prefix filter is in the code, and the role cannot read messages or change queues. |
| `dynamodb:Query` on a day index cannot be limited to audit items. | The public Lambda queries only the `AUDIT#` prefix, and only that code path exists. A compromised function could read plan items. This is the one known public-side gap (BUILD_LOG 21). |
| The harness invokes the hook Lambda, which has no resource policy beyond its role. | The hook only calls `ApplyGuardrail` and logs; it cannot reach data. |

## Separation, as a matrix

| Can the role... | cleanup | cost | waste | demo | hook | harness |
|---|---|---|---|---|---|---|
| read billing (Cost Explorer) | no | yes | no | no | no | no |
| describe EC2 | no | no | yes (us-east-1) | no | no | no |
| delete a queue | yes (sandbox-tagged only) | no | no | no | no | no |
| touch the plans table | yes | no | no | query the audit index only | no | no |
| change IAM | no | no | no | no | no | no |
| assume another role | no | no | no | no | no | no |

## Evidence

All of these are in `tests/layer_tests.py` (60 checks, 60 passed on the final deployment). The IAM checks use
`SimulatePrincipalPolicy` against the deployed roles, with and without resource tags.

| Checks | What they show |
|---|---|
| I1 to I6 | the cleanup role may delete a sandbox-tagged queue and is denied for a prod-tagged queue, a `Keep=true` queue, an untagged one, `janitor-prod-orders` and an unrelated name |
| B1 to B11 | the cost role may read Cost Explorer and is denied (explicit) `DeleteQueue`, `ListQueues`, IAM changes, a billing change, a budget change, `TerminateInstances`, and the plans table; the cleanup role cannot read billing |
| X1 to X15 | the waste role may describe in `us-east-1` and is denied in `eu-west-1`; it is denied (explicit) release, terminate, delete volume, stop, delete queue, read billing, IAM and the plans table; the cost role cannot describe EC2; the cleanup role can neither describe EC2 nor read prices |
| C1 to C9, K1 to K13, W1 to W6 | Cedar called directly, without the model: out-of-range and hostile arguments are denied, tools that do not exist are unreachable, and valid controls do reach the Lambda |

These show the permissions. They do not show that every other action is impossible: IAM simulation answers the questions asked.
