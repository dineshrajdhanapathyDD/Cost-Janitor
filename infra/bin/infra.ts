#!/usr/bin/env node
import { App, Tags } from 'aws-cdk-lib';
import { DemoStack } from '../lib/demo-stack';
import { SandboxStack } from '../lib/sandbox-stack';
import { ToolsStack } from '../lib/tools-stack';
import * as fs from 'fs';
import * as path from 'path';

const app = new App();
const env = { account: process.env.CDK_DEFAULT_ACCOUNT, region: 'us-east-1' }; // the CDK CLI fills this from your credentials

const stacks = [
  new SandboxStack(app, 'janitor-dev-sandbox', {
    env,
    description: 'Cost Janitor: throwaway SQS queues the agent is allowed (or not allowed) to clean up',
  }),
  new ToolsStack(app, 'janitor-dev-tools', {
    env,
    approvalEmail: app.node.tryGetContext('approvalEmail'),
    description: 'Cost Janitor: tool Lambda, hook Lambda, guardrail, plan table and scoped harness role',
  }),
];

// The demo stack needs the vendored boto3 (python scripts/build_demo_vendor.py). Skip it if that has not been run,
// so `cdk deploy --all` for the core stacks keeps working.
if (fs.existsSync(path.join(__dirname, '..', 'lambda', 'demo', 'vendor'))) {
  stacks.push(
    new DemoStack(app, 'janitor-dev-demo', {
      env,
      repoUrl: app.node.tryGetContext('repoUrl'),
      description: 'Cost Janitor: public demo page (Lambda Function URL), request limits and nightly fixture reset',
    }),
  );
}

for (const stack of stacks) {
  Tags.of(stack).add('Project', 'cost-janitor');
  Tags.of(stack).add('Environment', 'dev');
  Tags.of(stack).add('Owner', 'dines');
  Tags.of(stack).add('ManagedBy', 'cdk');
}
