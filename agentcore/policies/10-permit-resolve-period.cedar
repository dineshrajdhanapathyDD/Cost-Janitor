// Free, read-only helper. Only the named periods, or a month written 20YY-MM. The tool Lambda checks that the month is real.
permit (
  principal,
  action == AgentCore::Action::"costtools___resolve_period",
  resource == AgentCore::Gateway::"arn:aws:bedrock-agentcore:us-east-1:111122223333:gateway/costjanitor-janitorgw-6tgvgbzagn"
)
when {
  ["THIS_MONTH", "LAST_MONTH", "TWO_MONTHS_AGO", "LAST_MONTH_SAME_DAYS", "LAST_7_DAYS", "PREVIOUS_7_DAYS", "LAST_30_DAYS", "PREVIOUS_30_DAYS"].contains(context.input.period) ||
  context.input.period like "20*-*"
};