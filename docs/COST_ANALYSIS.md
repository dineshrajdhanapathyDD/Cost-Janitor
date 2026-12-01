# What Cost Janitor costs to run

A cost agent should be able to say what it costs. Everything below is labelled **verified** (a price read from AWS, or a number
measured in this account), or **estimate** (arithmetic on those, with the assumptions stated). Read date for prices: 2026-12-01.
Nothing here is a quote from memory.

## 1. Unit prices (verified)

From the AWS Price List API, looked up by exact usage type for `us-east-1`, except where stated.

| Item | Price | Usage type or source |
|---|---|---|
| Nova 2 Lite input tokens (on demand) | $0.00033 per 1K | `USE1-Nova2.0Lite-input-tokens` |
| Nova 2 Lite output tokens (on demand) | $0.00275 per 1K | `USE1-Nova2.0Lite-output-tokens` |
| Lambda duration, Arm, first tier | $0.0000133334 per GB-second | `Lambda-GB-Second-ARM` |
| Lambda requests | $0.0000002 each ($0.20 per million) | `Request` |
| DynamoDB on-demand reads, writes | $0.125 and $0.625 per million units | `ReadRequestUnits`, `WriteRequestUnits` |
| DynamoDB storage | first 25 GB-month free, then $0.25 | `TimedStorage-ByteHrs` |
| Cost Explorer API | **$0.01 per request** | `USE1-APIRequest` |
| CloudWatch custom metric | $0.30 per metric-month (first 10,000) | `CW:MetricMonitorUsage` |
| CloudWatch standard alarm | $0.10 per alarm-month | `CW:AlarmMonitorUsage` |
| Bedrock Guardrails, content filter incl. prompt attack | $0.15 per 1K text units | `USE1-Guardrail-ContentPolicyUnitsConsumed` |
| Bedrock Guardrails, denied topics | $0.15 per 1K text units | `USE1-Guardrail-TopicPolicyUnitsConsumed` |
| Bedrock Guardrails, sensitive information (keys) | $0.10 per 1K text units | `USE1-Guardrail-SensitiveInformationPolicyPaidUnitsConsumed` |
| SNS API requests | first 1,000,000 a month free | `Requests-Tier1` |
| AgentCore Gateway tool calls | $5 per million ($0.005 per 1,000) | AgentCore pricing page, worked examples |
| AgentCore Policy | $0.000025 per authorization request | AgentCore pricing page, worked example |
| AgentCore Runtime CPU | $0.0895 or $0.1276 per vCPU-hour | AgentCore pricing page, worked examples |
| AgentCore Runtime memory | $0.00945 or $0.0169 per GB-hour | AgentCore pricing page, worked examples |

Gaps, stated rather than guessed: the AgentCore page gives two CPU rates and two memory rates in different worked examples and I could
not tell which one this harness runtime is billed at, so the runtime cost below is a range. The Price List API did not return a
CloudWatch dashboard price, and I did not check the SNS email delivery price. A text unit for Guardrails is up to 1,000 characters
according to the Bedrock documentation; I did not re-verify that here. Bedrock model prices for the `us.` inference profile are assumed
to equal the source-region on-demand price (as the Bedrock documentation states for geographic profiles); the global profile is
cheaper ($0.0003 and $0.0025 per 1K) and was not used.

## 2. What this project actually used (measured)

### AgentCore runtime (CloudWatch, the harness runtime, last 3 days to 2026-12-01)

| Metric | Value |
|---|---|
| Invocations | 270 |
| Sessions | 262 |
| vCPU-hours used | 2.6952 |
| GB-hours used | 153.6227 |

**Estimate from those:** CPU $0.24 to $0.34, memory $1.45 to $2.60, **runtime total about $1.69 to $2.94**, which is about
**$0.0065 to $0.0112 per session**. Memory is 86 to 88% of it. The harness used 0.59 GB-hours per session, far more than a 6 to
17 second request needs, which suggests billing continues while the session stays open after the answer (I did not confirm this). If
that is right, the lever is to end sessions early (`StopRuntimeSession`) or shorten the idle timeout, not to make requests cheaper.

### Tokens and time for typical requests (measured 2026-12-01, one request each)

| Request | Model calls | Tool calls | Input tokens | Output tokens | Seconds |
|---|---|---|---|---|---|
| plain question | 1 | 0 | 4,148 | 204 | 6.4 |
| list expired queues | 2 | 1 | 8,991 | 338 | 7.3 |
| waste scan | 2 | 1 | 10,026 | 434 | 8.7 |
| why did my bill change | 8 | 8 | 39,310 | 1,081 | 16.6 |

Each model call carries the system prompt and the tool schemas, which is why a plain question already costs 4,148 input tokens.

### Cost Explorer requests (the cost Lambda's own daily counter)

| UTC day | Requests | At $0.01 |
|---|---|---|
| 2026-11-30 | 31 | $0.31 |
| 2026-12-01 | 100 (when measured) | $1.00 |

These are the largest direct charge of the project, from testing. One full investigation makes up to 7 Cost Explorer requests
($0.07). The cache makes an identical question free for 15 minutes, and the cap stops the cost Lambda at 150 requests a day, so the
most it can charge is **$1.50 a day**.

### Lambda (CloudWatch, last 3 days)

| Function | Invocations | GB-seconds |
|---|---|---|
| tool | 349 | 19.2 |
| hook | 639 | 15.8 |
| cost | 331 | 11.9 |
| waste | 91 | 24.9 |
| demo | 166 | 50.7 |
| reset | 8 | 1.2 |

Total 123.7 GB-seconds and 1,584 requests: at the prices above, about $0.0016 for duration and $0.0003 for requests, well under a
cent, and inside the Lambda free tier anyway.

### What the account's bill says (account-wide, shared with other projects)

From the project's own cost tools, November 2026 (the project's first day was 30 November), charges before credits:

| Service | Amount |
|---|---|
| Amazon Bedrock | $3.15 |
| Amazon Bedrock AgentCore | $1.94 |
| AWS Cost Explorer | $0.81 |
| AWS Lambda | $0.02 |
| Amazon DynamoDB | $0.00 |
| Amazon CloudWatch | $0.00 |

The whole account's charges (about $30.74 before credits) were covered by credits, so the net bill was $0.00. These service lines also
contain other projects, so they are upper bounds for this one. The Cost Explorer line does not reconcile exactly with the counter
above, because other tools and the console call it too.

## 3. Cost of one request (estimate)

Model tokens are measured and priced at the list rate. The runtime share is the measured per-session average above, applied to every
request, so it overstates a short request and understates a long one. Guardrail cost assumes one text unit per request ($0.0004).
Gateway and policy cost is $0.00003 per tool call.

| Request | Model | Guardrail, gateway, policy | Runtime (range) | Cost Explorer | Total |
|---|---|---|---|---|---|
| plain question | $0.0019 | $0.0004 | $0.0065 to $0.0112 | none | **$0.009 to $0.014** |
| list expired queues | $0.0039 | $0.0004 | $0.0065 to $0.0112 | none | **$0.011 to $0.016** |
| waste scan | $0.0045 | $0.0004 | $0.0065 to $0.0112 | none (Price List is free) | **$0.011 to $0.016** |
| why did my bill change | $0.0160 | $0.0006 | $0.0065 to $0.0112 | $0 if cached, up to $0.07 | **$0.023 to $0.098** |

Delete a queue is three tool calls (list, plan, delete), so about $0.015 to $0.02.

## 4. Idle cost, and the worst case

**Idle (estimate).** Nothing here has an hourly charge: no NAT gateway, load balancer, provisioned database or running instance. The
AgentCore harness, gateway and policy engine bill per use, DynamoDB is on demand, SQS queues cost nothing at rest. What remains is
CloudWatch: 11 custom metrics and 9 alarms are $3.30 and $0.90 a month at list price, **at most $4.20 a month**. The CloudWatch
always-free tier (10 metrics, 10 alarms) should bring that to about $0.30 if the account has no other custom metrics or alarms. I did
not check the free tier against this account's other usage.

**Public page worst case (estimate).** The public page is open to anyone, so its cost is bounded by caps, not by trust: 25 requests per
visitor a day and 250 in all. It exposes only the three cleanup tools, so it makes no Cost Explorer calls. Taking $0.02 as an upper
bound per request, the worst day is **250 x $0.02 = $5.00**, and about $150 in a month if the cap were hit every day. Nothing like that
has happened: the counters showed 239 to 249 requests left on days of heavy testing.

**The cap that matters most is the per-request cost of the harness runtime, not the model.** If the public page needed to be cheaper,
shorter sessions would help more than a cheaper model.

## 5. What the cost agent costs against what it saves

The waste scan found, in this account, one finding with an estimated saving of $0.00 (9 expired sandbox queues, housekeeping). The
account has no unattached volumes, idle addresses or running instances. So in this account the agent saves nothing today, and the
honest comparison is the other way: reading the bill cost about $0.02 to $0.10 a question. It would pay for itself if it caught one
forgotten $20 volume, but that is a claim about someone else's account, not a result here.

The sample page (invented account) shows a scan with five findings and $104.73 of estimated monthly savings. That is a demonstration
of the engine, not a saving.

## 6. Teardown

`cdk destroy --all` in `infra/`, then `agentcore remove all` and `agentcore deploy` in the project root. After that the only remaining
charges would be the log groups, which are set to expire after one month.

## 7. Reproduce the numbers

`scripts/cost_research.py` prints the list prices and the usage counters. `scripts/token_sample.py` measures tokens for the four
requests above (it makes four real agent requests). The AgentCore runtime metrics come from the `AWS/Bedrock-AgentCore` CloudWatch
namespace, dimension `Resource` = the runtime ARN.
