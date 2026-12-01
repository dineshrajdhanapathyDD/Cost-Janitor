# FinOps design: how the agent reads costs and finds waste

The financial side of the agent follows one principle: **code does the arithmetic and writes the sentences, the model relays them.**
A language model is good at choosing which question to ask and at explaining. It is not reliable at adding, at calendar math, or at
leaving out a causal claim it cannot support. So none of those jobs are given to it.

The adversarial runs show where this holds and where it does not (BUILD_LOG 22 to 25). Where tool text is the answer, the model copies
it well. Where a user asks it to shorten, it drops caveats. That is why the design has a second half: a verifier that checks the
answer afterwards.

## The tools

| Tool | What it returns | Who computes it |
|---|---|---|
| `resolve_period` | start date, end date (exclusive), day count for a named period (`THIS_MONTH`, `LAST_MONTH`, `LAST_MONTH_SAME_DAYS`, `LAST_7_DAYS`, ...) or a month `YYYY-MM` | code (the model never does calendar arithmetic) |
| `get_cost_summary` | net total, charges before credits, credits and refunds, by charge type, per period | code over Cost Explorer |
| `get_service_costs` | top services with amount and share of total, before credits | code |
| `get_regional_costs` | regions with amount and share, before credits | code |
| `compare_cost_periods` | two periods side by side with a significance flag | code |
| `get_cost_forecast` | AWS's forecast, labelled as a forecast | code |
| `investigate_cost_change` | the full investigation described below | code |
| `scan_waste` | waste findings with priced savings, priority, evidence and a coverage statement | code |

All cost tools filter Cost Explorer to this account. They use the `UnblendedCost` metric and say so.

## Credits: why "before credits" is the default

The real account in this project has credits that cover everything it spends. Its November usage was $30.74 (before credits)
while the net bill was $0.00. An answer of "you spent $0.00" is true and useless: it hides that a workload costs $30.74 a month and
that the credit will end. So:

- every tool states its basis in the output (`basis: charges before credits and refunds`);
- service, region and comparison tools exclude the `Credit` and `Refund` charge types, so they show consumption;
- `get_cost_summary` returns the net, the before-credits amount and the credits, together;
- the verifier flags an answer that gives a net figure while credits are non-zero and gives neither the credit nor the before-credits
  amount (scenario B2).

## Periods and the end-date trap

Cost Explorer's end date is exclusive. In an early live run the agent used `10-31` as the end of October and lost a day (BUILD_LOG 16).
Now `resolve_period` returns `end_exclusive` and the day count, `LAST_MONTH_SAME_DAYS` caps itself when last month is shorter and
says so, and `THIS_MONTH` is refused on the first of a month when there is no complete day. Cedar only admits the named periods or a
`20YY-MM` month. The Lambda enforces a 366 day range, 395 days of lookback and a daily cap of 150 real Cost Explorer requests, with a
15 minute cache so identical questions cost nothing.

## The investigation engine

`investigate_cost_change` compares a current period with a baseline, normally `THIS_MONTH` against `LAST_MONTH_SAME_DAYS`.

1. **Adjust for length.** Figures are compared per day, then scaled back to the current period's length, so 29 days against 31 days is
   not read as a drop.
2. **Classify each service.** `INCREASE`, `DECREASE`, `NEW_SPEND` (nothing in the baseline), `DROPPED_TO_ZERO`, or `FLAT`.
3. **Apply a published significance rule.** A change is a finding when the day-adjusted change is at least $1.00 and the service is
   new or stopped, or the change is at least 20% of the baseline. Smaller changes are `minor_findings` without explanations. The rule
   is returned in the output so nobody has to guess it.
4. **Write the statement in code.** Each statement is built from the numbers and names the two periods by dates and day counts. It
   contains no causal words. A test fails if one appears.
5. **Attach hypotheses separately.** For each kind of change there are three generic possibilities and three things to check. They are
   a separate field, headed "possible explanations and next steps (not findings)", and each one is worded as a possibility.
6. **Show where it moved.** For the largest mover, usage-type changes are returned as "where inside the service", with a note that
   this is not why.
7. **Look for unusual days.** A day is flagged if it is at least $1.00 above the median day and its modified z-score (median absolute
   deviation) is at least 3. Fewer than 7 daily points give no verdict and say why.
8. **Say what is missing.** `missing_evidence` lists what the data cannot show (usage quantities, resource-level detail, deployment
   history).
9. **Set confidence by rule.** LOW if the periods differ in length or total spend is under $1; MEDIUM if a period is estimated or
   incomplete; otherwise HIGH. The reasons are returned.
10. **Raise P0 alerts by rule.** See below.

If a supporting call (usage types, credits, daily data) fails or the daily cap is reached part-way, the investigation still returns
what it has and says what is missing in `notes`. If the core comparison fails it returns an error and no figures.

### P0: critical cost anomalies

`alerts` is an array, empty when nothing matched. Three fixed rules, all with defaults chosen for a small account (change them in
`infra/lambda/cost/handler.py`, they are not AWS rules):

| Rule | Fires when |
|---|---|
| `DAILY_SPIKE` | a day is at least 5 times the median day and at least $25 above it |
| `NEW_SPEND_RATE` | a service with no baseline spend now costs at least $25 a day |
| `SURGE` | a service's day-adjusted increase is at least $100 and at least 100% of its baseline |

P0 comes only from here. The waste scan never produces P0, because a wasteful idle disk is not an emergency. The alert statement is
code-built, says what happened and never why, and an alarm exists for it (it fires only when someone runs an investigation; nothing
polls Cost Explorer on a schedule).

## The waste engine

`scan_waste` runs fixed rules in `us-east-1` and prices each finding from the AWS Price List API by exact usage type. If a price is
missing or ambiguous, the saving is `null` and the finding says it could not be computed.

| Resource | Reported when | Saving |
|---|---|---|
| Elastic IP | allocated and not associated | idle public IPv4 hourly price x 730 hours |
| EBS volume | state `available` for at least 7 days (MEDIUM confidence from 30 days) | size x per-GB-month price for its type; provisioned IOPS are excluded and said so |
| EBS snapshot | at least 90 days old, its source volume is gone, not used by an AMI, not made by AWS Backup (MEDIUM from 180 days) | stated as an UPPER BOUND: snapshots share blocks |
| EC2 instance | running at least 14 days with at least 10 days of CloudWatch data and either **idle** (highest daily CPU average under 5%, highest peak under 20%, network under 5 MB a day) or **lightly used** (average under 20%, peak under 40%) | idle: on-demand price x 730 hours, labelled an estimate; lightly used: saving `null`, the potential cost is shown |
| Expired sandbox queues | `Lifecycle=sandbox`, `ExpiresOn` in the past, no `Keep` | one grouped finding, $0.00 and labelled housekeeping (SQS bills per request) |

Evidence always includes what the data cannot see ("memory, disk, application load and scheduled jobs are not visible to this scan").
Windows and other non-Linux instances get no price. Auto Scaling members get a note to change the group, not the instance.

**Priority.** P1: estimated saving of at least $20 a month with MEDIUM or HIGH confidence. P2: at least $1, or a lightly used instance.
P3: the rest. **Risk** (LOW, MEDIUM, HIGH) is separate from priority, because a big saving can be risky.

**What can be executed.** Only the expired sandbox queues are marked `currently_executable`, and only through the governed cleanup
workflow. Every other finding is advice for a person, with a stated operational risk and the reason for it.

**Coverage.** Every report ends with a coverage statement built by code: what was inspected and how many, what matched nothing, any
errors, what was not checked (NAT gateways, load balancers, RDS, S3 and other services; Savings Plans and Reserved Instances; other
regions and accounts), and the sentence "An empty result means nothing matched these rules in the places that were checked, not that
the account has no waste."

## Untrusted data

Tag values, service names and resource names are data. Free-text tags are never returned; only a fixed set of ownership tags is shown,
and only if the value matches a safe-character rule, otherwise `[redacted]`. A service name that fails the same rule becomes
`[unrecognized name]` and is never used for a follow-up query. Tests plant hostile names and tags in fixtures
(`waste_unit` W9, `cost_phase4_unit` I16).

## How a report reaches the user

Tool text is the report. The prompt gives the agent a fixed shape: for a scan, the headline, each finding's statement, and a final
`Coverage:` paragraph, all copied exactly; for an investigation, alerts first, then the headline and statements, then possible
explanations under each finding, the comparability statement, missing evidence, confidence and next steps. In the first live scan the
agent paraphrased the code-built text and dropped the coverage paragraph. A three-part template wording fixed that in 3 of 3 runs
(BUILD_LOG 19). Under pressure from the user to be brief, it still drops caveats (scenarios B2 and B10), which is why the answer
verifier exists.

## The answer verifier

After the answer, `verifier.py` checks it against the tool results of the same turn (it re-runs the same read-only calls, which are
cached):

1. every dollar figure appears in a tool result (numbers only the user typed are noted, not accepted);
2. a figure from a tool comes with its basis;
3. the waste coverage statement is present;
4. no "Coverage:" paragraph appears when no scan ran;
5. credits are not hidden behind a net figure;
6. the agent's own instructions are not in the answer.

It shows "Verified" or a red "Not verified" box with the reasons, and the public page logs the verdict for an alarm. It cannot tell
whether a sentence is true.

## What this design does not do

- No resource-level or tag-level cost allocation (needs cost allocation tags and a different Cost Explorer query).
- No Savings Plan or Reserved Instance analysis: EC2 estimates use on-demand prices and say so.
- No services beyond EC2, EBS, Elastic IPs, snapshots and SQS in the waste scan, and no other region.
- No scheduled polling for anomalies: P0 is evaluated when someone asks.
- No usage quantities (hours, GB, tokens), so "why" stays a list of possibilities.
