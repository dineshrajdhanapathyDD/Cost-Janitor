// Read-only waste scan. A fixed list of resource types and a bounded result size. Nothing else is permitted for this target.
permit (
  principal,
  action == AgentCore::Action::"wastetools___scan_waste",
  resource == AgentCore::Gateway::"arn:aws:bedrock-agentcore:us-east-1:111122223333:gateway/costjanitor-janitorgw-6tgvgbzagn"
)
when {
  ["ALL", "ELASTIC_IPS", "EBS_VOLUMES", "EBS_SNAPSHOTS", "EC2_INSTANCES", "SQS_QUEUES"].contains(context.input.resource_type) &&
  context.input.max_findings >= 1 &&
  context.input.max_findings <= 50
};