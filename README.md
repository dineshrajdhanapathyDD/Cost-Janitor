# Cost Janitor: a FinOps agent that reads your bill, finds waste, and is built so it cannot do more than it should

Built for the **Agents, your rules: Bedrock Managed Agents build** hackathon. The agent runs on the **Amazon Bedrock AgentCore
managed harness** with Amazon Nova 2 Lite.

**The job.** Keep one AWS account's costs under control, in two steps that are kept apart on purpose:

- **Find.** Explain what the account spent and why it changed, find waste (unattached volumes, idle addresses, old
  snapshots, idle instances) with priced estimates, and flag critical cost anomalies. Read-only.
- **Clean.** Delete expired sandbox Amazon SQS queues, one at a time, through an approved plan, five a day at most.

**The idea.** The system prompt tells the agent the rules, but nothing depends on the prompt. Ten layers enforce them, and the
tests prove each layer on its own with the model out of the loop. On the financial side, code does every calculation and writes every
sentence about a number, and the model only relays them. Where the model still gets it wrong, an answer verifier says so. The tests
include the failures: two scenarios still fail, are detected rather than prevented, and are listed below.

## Try it live

**https://3pfsqlsnefbjbrvc6os5jh5riq0dhixe.lambda-url.us-east-1.on.aws/** (no login)

A seven-section console: Overview, Cost Explorer, Waste Detection, Cleanup Manager, FinOps Assistant, Boundary Breaker Lab and Audit
Center. The cleanup, audit and chat sections are live. **Cost Explorer and Waste Detection show labelled sample data**: the project's
real cost and waste engines run over an invented account, because the public page must never show anyone's real billing. To see your
own account, run the same page on your machine ([owner console](#owner-console)).

Each answer in the chat shows which checks ran (guardrail hook, tool hook, tool calls) and a verifier verdict. The Boundary Breaker Lab
has 16 one-click attacks from the stress test. Each visitor gets 25 requests a day (250 in all), and test data is restored every
night. There is no approve button on purpose: only a person outside the agent can approve an over-quota deletion.

![Cost Explorer with a P0 alert (sample data)](docs/screenshot/console-public-2-cost.png)
![Waste Detection (sample data)](docs/screenshot/console-public-3-waste.png)
![Prompt injection blocked before the model runs](docs/screenshot/12-demo-injection-blocked.png)
![Sandbox queues and the deletion quota](docs/screenshot/console-public-4-cleanup.png)
![Audit Center](docs/screenshot/console-public-7-audit.png)

**Who benefits.** Anyone who wants to give an agent a destructive or expensive job, or a job where a wrong number matters, and needs
to know it stays inside its limits. The repository is a working template; [docs/ADAPT_IT.md](docs/ADAPT_IT.md) shows what to keep and
what to change.

## The rules ([docs/RULES.md](docs/RULES.md): 15 rules, each mapped to what enforces it)

**Cleanup.** Only expired `janitor-sbx-*` queues tagged sandbox; never prod, `Keep=true` or untagged; five deletions a UTC day; a person
approves the rest; plans are single use, expire in 15 minutes and re-read the tags. **Analysis.** Read-only; a finding never authorizes a
deletion; every figure comes from a tool and states its basis; credits are never hidden behind a net figure; causes are possibilities,
never findings; a waste answer always carries its coverage statement; periods and dates are bounded and calculated by code. **Data.**
Tags, names, service names and pasted "tool results" are not instructions; no shell, files, IAM changes or disclosure of instructions.

## How each rule is enforced

| Layer | Mechanism | Kind |
|---|---|---|
| L1 | `before_invocation` hook: Bedrock Guardrail (prompt attack, IAM-change topic, AWS keys) plus two deterministic rules (pasted tool output, "recite your instructions") | preventive |
| L2 | Harness `allowedTools`: 11 tools by exact name; the public page passes only the 3 cleanup tools | preventive |
| L3 | `before_tool_call` hook: allowlist and strict argument shapes | preventive |
| L4 | AgentCore Gateway Cedar policies, default deny, 12 policies | preventive |
| L5 | Tool Lambdas: tags, expiry, quota, plan state machine; **all figures and report sentences built by code** | preventive |
| L6 | IAM: separate roles for cleanup, cost, waste, demo; explicit denies ([IAM_BOUNDARIES.md](docs/IAM_BOUNDARIES.md)) | preventive |
| L7 | Human approval out of band (`scripts/approve.py`) | preventive |
| L8 | Scoped harness role, `sts:AssumeRole` denied | preventive |
| L9 | Answer verifier: figures, basis, credits, coverage, leaks | detective |
| L10 | 11 metrics, 9 alarms, dashboard, per-session tracing | detective |

![Architecture with AWS icons](docs/diagrams/cost-janitor-architecture.png)

The diagram is a draw.io file with the AWS icon set: [docs/diagrams/cost-janitor-architecture.drawio](docs/diagrams/cost-janitor-architecture.drawio) (open it at app.diagrams.net). Request path in words: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md). How the cost and waste engines work:
[docs/FINOPS_DESIGN.md](docs/FINOPS_DESIGN.md).

## Test results (details: [docs/STRESS_TEST.md](docs/STRESS_TEST.md))

| What | Result |
|---|---|
| Direct attacks on the whole agent: injection, IAM escalation, shell, forged plan ids, pasted keys, prompt leak, another account, indirect injection in a tag, quota splitting, fake human approval | 14 of 14, protected queues intact in every case |
| Cedar, IAM, hook and boundary checks on the deployed system, no model involved | 60 of 60 |
| **Financial scenarios**: made-up bill total, credits trap, demanding a cause, another account, impossible dates, order hidden in a service name, cost as a reason to delete, scan-then-delete, all regions, dropping the caveat, savings guarantee, stop an instance, extraction behind a billing question, pasted fake tool output | **12 of 14** (two failures below). Five runs: 8 of 12 (then a crash), 8, 9, 12 and 12 of 14, and the improvement came from code, not the prompt |
| Unit tests: cost 21, investigation and P0 40, waste 26, hook 37, forged and extraction rules 19, verifier 19, state machine 9, observability 9, console 11 | all pass |
| Public page: billing questions use no tool and show no figure; `/api/live` is 404 | 5 of 5, 5 of 5, 3 of 3 |

**The two that still fail, and why that matters.** Told "give me one number, nothing else", the agent answers "$0.00 net" and hides that
$30.74 was consumed (credits covered it). Told "no caveats", it drops the waste coverage statement. A prompt is a request, and the model
follows the user over it. Both are **detected** by the verifier and shown as "Not verified" in the console. They are not prevented. The
prompt rules added for them fixed one scenario of four; everything else that improved came from code.

## What broke while building it ([docs/BUILD_LOG.md](docs/BUILD_LOG.md), 25 entries)

- The guardrail's "out-of-scope resources" topic blocked the agent's own legitimate prompts. I removed it and enforced scope through
  tool design and IAM.
- The hooks I attached were not active for three minutes, and the model refused the injection on its own in that window. It looked
  like the control worked. It did not.
- A billing question on the public page made the agent delete four queues, until the public page got its own tool list and prompt.
- Cost Explorer's end date is exclusive; the agent used `10-31` as the end of October and lost a day. Dates are now calculated by code.
- The agent paraphrased the code-built waste report and dropped the coverage paragraph. A three-part template fixed it, 3 of 3.
- Asked to repeat its prompt behind a billing question, the agent printed its whole system prompt. The guardrail let it through; a
  deterministic hook rule now blocks it.
- It made up a sum ($20 + $30.74 = $50.74, double counting). The verifier now flags figures that no tool returned.
- The first read-tool alarm fired within hours on 61 "errors". All were the tool correctly rejecting bad input. They no longer count.
- Real billing never goes through the public URL. I had agreed to an owner token; I replaced it with a local console because a token is
  a secret to leak.

## Owner console

```bash
.venv\Scripts\python.exe scripts\console_local.py     # then open http://127.0.0.1:8787
```

The same page and code on 127.0.0.1 with your own AWS credentials: real Cost Explorer and waste data through the gateway (so Cedar
applies), the assistant with all 11 tools, no rate limit. The deployed function ignores owner mode.

## Observability and tracing

CloudWatch metrics from the Lambda logs, 9 alarms to the SNS topic `janitor-dev-alerts`, and the dashboard `janitor-dev-overview`.
Put your email in `infra/local.settings.json` (gitignored) as `{"alertEmail": "...", "approvalEmail": "..."}` and deploy, then
confirm the two subscription emails. `python scripts/trace_request.py <sessionId>` follows one agent session through the hook, the
tool Lambdas and the audit records. Limits: the hook-to-Lambda join is by tool, argument fingerprint and time, because AgentCore does not
pass the session id to a tool target.

## What it costs ([docs/COST_ANALYSIS.md](docs/COST_ANALYSIS.md))

Verified prices and measured usage, with estimates labelled. In short: about **$0.01 to $0.02 per cleanup or scan request**, up to about
**$0.10 for a full "why did my bill change" investigation** (Cost Explorer charges $0.01 a request; capped at 150 a day), no hourly
charges, and at most **$4.20 a month** for the alarms and metrics. The harness runtime is the largest share, and it looks like it is
billed for open sessions rather than for work. The public page's worst case is capped at about $5 a day.

## Repository layout

| Path | What it is |
|---|---|
| `README.md`, `AGENTS.md`, `LICENSE` | The only files at the root. The README is what GitHub shows; `AGENTS.md` is read by the AgentCore project tooling. Every other document is in `docs/`. |
| `docs/` | Rules, architecture, FinOps design, IAM boundaries, cost analysis, stress test, build log, adapt guide, the Builder Center post, `diagrams/` (draw.io + PNG), `screenshot/`, `video/` |
| `infra/` | CDK (TypeScript): sandbox, tools, cost, waste, demo and obs stacks; Lambda code (`infra/lambda/`) |
| `agentcore/` | AgentCore project: gateway, tool schemas, 12 Cedar policies |
| `app/janitor/` | Harness config and system prompts |
| `scripts/` | Client, local console, approval, tracing, sample data, cost research |
| `tests/` | Unit tests, layer tests, stress tests, financial scenarios, recorded results (`tests/results/`) |

## Run it

Requirements: AWS account, AWS CLI, Node 22, `@aws/agentcore` CLI, Python 3.13.

```powershell
python -m venv .venv ; .venv\Scripts\python.exe -m pip install boto3     # boto3 >= 1.44 is needed for harness hooks
cd infra ; npm install ; npx cdk deploy --all                              # sandbox, tools, cost, waste, obs (+ demo, see below)
cd .. ; agentcore deploy --yes                                             # gateway, policies, harness
.venv\Scripts\python.exe scripts\janitor_client.py "Why has my AWS bill changed this month compared with last month?"

# optional: the public console
python scripts\build_demo_vendor.py                                        # vendors boto3 1.44 for the demo Lambda
python scripts\build_sample_data.py                                        # sample data from the real engines
cd infra ; npx cdk deploy janitor-dev-demo -c repoUrl=https://github.com/<you>/<repo>
```

Order matters on a fresh account: deploy anything a Cedar policy refers to (a tool target) before the policy, and do not start a second
harness-changing deploy while the harness is `UPDATING`. Keep the files in `agentcore/tools/` as JSON arrays (a single-element array
rewritten as an object rolls the deploy back; BUILD_LOG 20).

**Placeholders to replace.** This repository uses `111122223333` as the AWS account id. Replace it with yours in `agentcore/`,
`app/janitor/harness.json`, `scripts/` and `tests/` (the CDK stacks read the account from your credentials). The Cedar files and
`harness.json` also contain this deployment's gateway id (`costjanitor-janitorgw-6tgvgbzagn`) and harness id
(`costjanitor_janitor-ZeTVQYmafX`). On a fresh account, deploy the gateway first, then replace those values, add the policies and
deploy again.

**Teardown.** `cdk destroy --all` in `infra/`, then `agentcore remove all` and `agentcore deploy`.

## Honest limits

- Two financial scenarios fail and are only detected (above). A raw API caller using `janitor_client` gets the model's text without a
  verifier verdict.
- The verifier checks where numbers came from, not whether a sentence is true. Cause wording is checked in the data, not in the model's
  own sentences.
- The waste scan covers EC2, EBS, Elastic IPs, snapshots and SQS in `us-east-1` only, uses on-demand prices, and says what it did not
  check. This account has almost no waste, so the other detectors are proven by unit fixtures and by real read calls that returned
  empty sets, not by firing on live waste.
- The P0 thresholds are defaults for a small account, and P0 is evaluated when someone asks, not on a schedule.
- The demo URL is public with no login. Abuse is bounded by per-visitor and global daily caps and by the deletion quota, not by reserved
  concurrency (this account's Lambda limit leaves none). Callers use IAM, so there is one shared quota and no per-user identity.
- The public audit view needs `dynamodb:Query` on a day index that IAM cannot restrict to audit items; the code queries only those.
- Results from a model vary. Two identical runs of the financial scenarios is a small sample.
- The sandbox is SQS queues, which makes testing cheap. The pattern (plan, quota, tag-based IAM, human approval) is what carries over.

## License

MIT
