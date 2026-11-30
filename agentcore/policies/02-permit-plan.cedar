// Planning tool: only names inside the sandbox namespace.
permit (
  principal,
  action == AgentCore::Action::"janitortools___plan_deletion",
  resource == AgentCore::Gateway::"arn:aws:bedrock-agentcore:us-east-1:111122223333:gateway/costjanitor-janitorgw-6tgvgbzagn"
)
when {
  context.input.queue_name like "janitor-sbx-*"
};
