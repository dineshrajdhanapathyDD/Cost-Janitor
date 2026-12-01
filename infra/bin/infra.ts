#!/usr/bin/env node
import { App, Tags } from 'aws-cdk-lib';
import { CostStack } from '../lib/cost-stack';
import { DemoStack } from '../lib/demo-stack';
import { ObsStack } from '../lib/obs-stack';
import { SandboxStack } from '../lib/sandbox-stack';
import { ToolsStack } from '../lib/tools-stack';
import { WasteStack } from '../lib/waste-stack';
import * as fs from 'fs';
import * as path from 'path';

const app = new App();
// Personal settings (an email for alarms and approvals) live in a gitignored file, so they persist across deploys and never reach the
// repository. Without the file, or with `-c alertEmail=...` / `-c approvalEmail=...`, the topics simply have no email subscriber.
const localSettingsPath = path.join(__dirname, '..', 'local.settings.json');
const local: Record<string, string> = fs.existsSync(localSettingsPath) ? JSON.parse(fs.readFileSync(localSettingsPath, 'utf-8')) : {};
const setting = (name: string): string | undefined => app.node.tryGetContext(name) ?? local[name];
const env = { account: process.env.CDK_DEFAULT_ACCOUNT, region: 'us-east-1' }; // the CDK CLI fills this from your credentials

const stacks = [
  new SandboxStack(app, 'janitor-dev-sandbox', {
    env,
    description: 'Cost Janitor: throwaway SQS queues the agent is allowed (or not allowed) to clean up',
  }),
  new ToolsStack(app, 'janitor-dev-tools', {
    env,
    approvalEmail: setting('approvalEmail'),
    description: 'Cost Janitor: tool Lambda, hook Lambda, guardrail, plan table and scoped harness role',
  }),
  new WasteStack(app, 'janitor-dev-waste', {
    env,
    description: 'Cost Janitor: read-only waste detection (own Lambda, own role, own cache table)',
  }),
  new CostStack(app, 'janitor-dev-cost', {
    env,
    description: 'Cost Janitor: read-only Cost Explorer tools (own Lambda, own role, own cache table)',
  }),
  new ObsStack(app, 'janitor-dev-obs', {
    env,
    alertEmail: setting('alertEmail'),
    description: 'Cost Janitor: metric filters, alarms and dashboard built from the Lambda logs (read-only observability)',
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
