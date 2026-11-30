// Read tool: only bounded listings. max_results is a required integer in the tool schema.
permit (
  principal,
  action == AgentCore::Action::"janitortools___list_queues",
  resource == AgentCore::Gateway::"arn:aws:bedrock-agentcore:us-east-1:111122223333:gateway/costjanitor-janitorgw-6tgvgbzagn"
)
when {
  context.input.max_results >= 1 &&
  context.input.max_results <= 20
};
