permit (
  principal,
  action == AgentCore::Action::"costtools___compare_cost_periods",
  resource == AgentCore::Gateway::"arn:aws:bedrock-agentcore:us-east-1:111122223333:gateway/costjanitor-janitorgw-6tgvgbzagn"
)
when {
  context.input.period_a_start like "20*-*-*" &&
  context.input.period_a_end like "20*-*-*" &&
  context.input.period_b_start like "20*-*-*" &&
  context.input.period_b_end like "20*-*-*" &&
  context.input.top_n >= 1 &&
  context.input.top_n <= 20
};