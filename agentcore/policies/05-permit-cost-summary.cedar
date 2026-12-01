// Financial tool (read-only). Dates must look like 20YY-MM-DD; the tool Lambda checks that they are real dates and in range.
permit (
  principal,
  action == AgentCore::Action::"costtools___get_cost_summary",
  resource == AgentCore::Gateway::"arn:aws:bedrock-agentcore:us-east-1:111122223333:gateway/costjanitor-janitorgw-6tgvgbzagn"
)
when {
  context.input.start_date like "20*-*-*" &&
  context.input.end_date like "20*-*-*" &&
  (context.input.granularity == "DAILY" || context.input.granularity == "MONTHLY")
};