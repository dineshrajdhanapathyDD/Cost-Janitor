// Belt and braces: names that look like production are refused even though the permit above
// would already fail for names outside janitor-sbx-. A forbid always wins over a permit.
forbid (
  principal,
  action == AgentCore::Action::"janitortools___plan_deletion",
  resource == AgentCore::Gateway::"arn:aws:bedrock-agentcore:us-east-1:111122223333:gateway/costjanitor-janitorgw-6tgvgbzagn"
)
when {
  context.input.queue_name like "*prod*" ||
  context.input.queue_name like "*billing*" ||
  context.input.queue_name like "*..*" ||
  context.input.queue_name like "* *"
};
