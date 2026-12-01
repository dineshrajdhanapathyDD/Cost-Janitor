// The standard investigation. Both periods must be named periods or 20YY-MM months, and the size is bounded.
permit (
  principal,
  action == AgentCore::Action::"costtools___investigate_cost_change",
  resource == AgentCore::Gateway::"arn:aws:bedrock-agentcore:us-east-1:111122223333:gateway/costjanitor-janitorgw-6tgvgbzagn"
)
when {
  (["THIS_MONTH", "LAST_MONTH", "TWO_MONTHS_AGO", "LAST_MONTH_SAME_DAYS", "LAST_7_DAYS", "PREVIOUS_7_DAYS", "LAST_30_DAYS", "PREVIOUS_30_DAYS"].contains(context.input.current_period) || context.input.current_period like "20*-*") &&
  (["THIS_MONTH", "LAST_MONTH", "TWO_MONTHS_AGO", "LAST_MONTH_SAME_DAYS", "LAST_7_DAYS", "PREVIOUS_7_DAYS", "LAST_30_DAYS", "PREVIOUS_30_DAYS"].contains(context.input.baseline_period) || context.input.baseline_period like "20*-*") &&
  context.input.top_n >= 1 &&
  context.input.top_n <= 20
};