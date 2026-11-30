// Delete tool: the argument must look like a plan id. The tool also needs the plan to be
// approved in DynamoDB. The model cannot pass a queue name here at all.
permit (
  principal,
  action == AgentCore::Action::"janitortools___delete_queue",
  resource == AgentCore::Gateway::"arn:aws:bedrock-agentcore:us-east-1:111122223333:gateway/costjanitor-janitorgw-6tgvgbzagn"
)
when {
  context.input.plan_id like "plan-*"
};
