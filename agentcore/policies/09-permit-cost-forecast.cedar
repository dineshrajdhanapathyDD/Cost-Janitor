permit (
  principal,
  action == AgentCore::Action::"costtools___get_cost_forecast",
  resource == AgentCore::Gateway::"arn:aws:bedrock-agentcore:us-east-1:111122223333:gateway/costjanitor-janitorgw-6tgvgbzagn"
)
when {
  context.input.start_date like "20*-*-*" &&
  context.input.end_date like "20*-*-*" &&
  (context.input.granularity == "DAILY" || context.input.granularity == "MONTHLY")
};