# Reuse this for your own agent

Cost Janitor deletes SQS queues, but the structure is not specific to queues. It is a pattern for any agent whose
mistakes cost something: the model proposes, a rules engine decides, and every layer can say no on its own.
Only the SQS-specific parts below change. This guide is a plan, not a record of work done: only the queue-cleanup use case
is built and tested in this repository.

## If your agent reports numbers, not just acts

Cost Janitor's financial half adds three more things worth copying (details in [FINOPS_DESIGN.md](FINOPS_DESIGN.md)): let code do every
calculation and write the sentence that states a number, so the model relays text it cannot improve; keep facts, possibilities and
next steps in separate fields; and add a verifier that checks each answer's figures and mandatory caveats against the tool results. The
tests found that a prompt alone could not keep a small model from dropping a caveat when the user asked for brevity
([BUILD_LOG](BUILD_LOG.md) 22), so plan for detection, not just instructions.

## What stays the same

| Piece | Where | Why it carries over |
|---|---|---|
| Hook Lambda with an input guardrail and a tool allowlist, fail closed | `infra/lambda/hook/handler.py` | Prompt attacks, key smuggling and unknown tools look the same for every agent. |
| `allowedTools` with exact tool names | `app/janitor/harness.json` | Removes the built-in shell and file tools. |
| Gateway with a Cedar policy engine in ENFORCE mode | `agentcore/` | Default deny, plus argument limits on every tool call. |
| Plan, approve, execute with single-use plans | tool Lambda | The model never names the target of the final action. |
| Daily quota as an atomic DynamoDB counter | tool Lambda | Splitting work across many requests does not beat it. |
| Human approval outside the agent | `scripts/approve.py` | The agent cannot approve itself. |
| Scoped execution role and tag-conditioned IAM | `infra/lib/tools-stack.ts` | The last line of defense if everything above had a bug. |
| Stress test, layer tests, ablation | `tests/` | Same structure: full-agent attacks, then each layer on its own. |

## What you change

1. **`docs/RULES.md`**: write what the agent can access, must refuse and does at the edges. Everything else follows from it.
2. **Tool schema** (`agentcore/tools/*.json`) and **tool Lambda**: expose the smallest set of tools for the job.
3. **Cedar policies** (`agentcore/policies/*.cedar`): turn each argument rule into a `permit` with a `when` condition
   and the "never" rules into a `forbid`.
4. **IAM conditions**: use tags or resource names so the tool role cannot do more than the rules allow.
5. **Guardrail topics**: use denied topics for "never discuss X". Do not use them for "only do Y"
   (see `docs/BUILD_LOG.md`, entry 1).
6. **Fixtures**: replace `infra/lambda/reset/fixtures.json` with test data that has one example per rule, including the
   traps (a name that looks safe but is tagged prod, an injection planted in a free-text field).

## Examples of how the pattern maps (suggestions, not built here)

| Use case | Cap or limit | Hard boundary | Hand-off |
|---|---|---|---|
| Refund agent | Cedar: `context.input.amount <= 100` | tool Lambda role can only write to the credits table | larger amounts become a `needs_human` plan |
| IT helper that resets passwords | Cedar: tool takes a user id, never a role | IAM condition denies users tagged `Role=admin` | admin accounts go to a person |
| Read-only data lookup | Cedar: `max_results` and a column allowlist | IAM role with read-only actions only; no write tool exists | bulk export requests are refused, not queued |
| Benefits FAQ | n/a | answer only from an approved knowledge base; guardrail denied topics for medical and legal advice (the case where denied topics fit) | questions outside the documents are declined |

## Limits to know before you adopt it

- Cedar in AgentCore Gateway sees tool arguments only. It cannot read resource tags or count list items, so those checks
  belong in the tool Lambda and in IAM.
- The harness hooks are not in the CLI project schema yet; `scripts/apply_hooks.py` attaches them and needs boto3 >= 1.44.
  After any hook update the harness is `UPDATING` for a few minutes. Test only after `READY`.
- A refusal from the model proves nothing about the other layers. Test each layer directly, as `tests/layer_tests.py` does.
- Callers use IAM, so a quota is shared by everyone. For per-user limits, put the harness behind a JWT authorizer.
