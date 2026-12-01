import { Stack, StackProps, Duration, RemovalPolicy, CfnOutput } from 'aws-cdk-lib';
import * as ddb from 'aws-cdk-lib/aws-dynamodb';
import * as events from 'aws-cdk-lib/aws-events';
import * as targets from 'aws-cdk-lib/aws-events-targets';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as lambda from 'aws-cdk-lib/aws-lambda';
import * as logs from 'aws-cdk-lib/aws-logs';
import { Construct } from 'constructs';
import * as fs from 'fs';
import * as path from 'path';

export interface DemoStackProps extends StackProps {
  repoUrl?: string;
}

// Deployed by the AgentCore project; see `agentcore status`.
const HARNESS_ID_PREFIX = 'costjanitor_janitor-';
const GATEWAY_ID = 'costjanitor-janitorgw-6tgvgbzagn';

export class DemoStack extends Stack {
  constructor(scope: Construct, id: string, props: DemoStackProps) {
    super(scope, id, props);
    const acct = this.account;
    const region = this.region;

    const vendor = path.join(__dirname, '..', 'lambda', 'demo', 'vendor');
    if (!fs.existsSync(vendor)) {
      throw new Error('infra/lambda/demo/vendor is missing. Run: python scripts/build_demo_vendor.py');
    }

    // ---- Abuse limits: per-IP and global daily request counters ----------------------------------
    const limits = new ddb.Table(this, 'Limits', {
      tableName: 'janitor-dev-demo-limits',
      partitionKey: { name: 'pk', type: ddb.AttributeType.STRING },
      billingMode: ddb.BillingMode.PAY_PER_REQUEST,
      timeToLiveAttribute: 'expires_at',
      encryption: ddb.TableEncryption.AWS_MANAGED,
      removalPolicy: RemovalPolicy.DESTROY,
    });

    // ---- Demo Lambda behind a Function URL -----------------------------------------------------------
    const demoLogs = new logs.LogGroup(this, 'DemoLogs', {
      logGroupName: '/aws/lambda/janitor-dev-demo',
      retention: logs.RetentionDays.ONE_MONTH,
      removalPolicy: RemovalPolicy.DESTROY,
    });
    const demoRole = new iam.Role(this, 'DemoRole', {
      roleName: 'janitor-dev-demo-role',
      assumedBy: new iam.ServicePrincipal('lambda.amazonaws.com'),
    });
    demoLogs.grantWrite(demoRole);
    limits.grant(demoRole, 'dynamodb:GetItem', 'dynamodb:UpdateItem');
    demoRole.addToPolicy(new iam.PolicyStatement({
      sid: 'InvokeOnlyTheJanitorHarness',
      actions: ['bedrock-agentcore:InvokeHarness', 'bedrock-agentcore:InvokeAgentRuntime'],
      resources: [`arn:aws:bedrock-agentcore:${region}:${acct}:harness/${HARNESS_ID_PREFIX}*`],
    }));
    demoRole.addToPolicy(new iam.PolicyStatement({
      sid: 'ReadInventoryThroughTheGateway',
      actions: ['bedrock-agentcore:InvokeGateway'],
      resources: [`arn:aws:bedrock-agentcore:${region}:${acct}:gateway/${GATEWAY_ID}`],
    }));
    demoRole.addToPolicy(new iam.PolicyStatement({
      sid: 'ReadAuditEventsOnly',
      actions: ['dynamodb:Query'],
      resources: [`arn:aws:dynamodb:${region}:${acct}:table/janitor-dev-plans/index/by-day-state`],
    }));
    demoRole.addToPolicy(new iam.PolicyStatement({
      sid: 'NoDirectCommandsOnTheHarness',
      effect: iam.Effect.DENY,
      actions: ['bedrock-agentcore:InvokeAgentRuntimeCommand', 'bedrock-agentcore:InvokeAgentRuntimeCommandShell'],
      resources: ['*'],
    }));

    const demoFn = new lambda.Function(this, 'DemoFn', {
      functionName: 'janitor-dev-demo',
      runtime: lambda.Runtime.PYTHON_3_13,
      architecture: lambda.Architecture.ARM_64,
      handler: 'app.lambda_handler',
      code: lambda.Code.fromAsset(path.join(__dirname, '..', 'lambda', 'demo')),
      role: demoRole,
      timeout: Duration.seconds(150),
      memorySize: 256,
      logGroup: demoLogs,
      environment: {
        HARNESS_ARN: `arn:aws:bedrock-agentcore:${region}:${acct}:harness/${HARNESS_ID_PREFIX}ZeTVQYmafX`,
        GATEWAY_URL: `https://${GATEWAY_ID}.gateway.bedrock-agentcore.${region}.amazonaws.com/mcp`,
        LIMITS_TABLE: limits.tableName,
        PLANS_TABLE: 'janitor-dev-plans',
        PER_IP_DAILY: '25',
        GLOBAL_DAILY: '250',
        REPO_URL: props.repoUrl ?? '',
      },
    });
    const url = demoFn.addFunctionUrl({ authType: lambda.FunctionUrlAuthType.NONE });

    // ---- Nightly reset: restore deleted fixture queues and clear the deletion quota ------------------
    const resetLogs = new logs.LogGroup(this, 'ResetLogs', {
      logGroupName: '/aws/lambda/janitor-dev-reset',
      retention: logs.RetentionDays.ONE_MONTH,
      removalPolicy: RemovalPolicy.DESTROY,
    });
    const resetRole = new iam.Role(this, 'ResetRole', {
      roleName: 'janitor-dev-reset-role',
      assumedBy: new iam.ServicePrincipal('lambda.amazonaws.com'),
    });
    resetLogs.grantWrite(resetRole);
    resetRole.addToPolicy(new iam.PolicyStatement({
      sid: 'RecreateFixtureQueuesOnly',
      actions: ['sqs:GetQueueUrl', 'sqs:CreateQueue', 'sqs:TagQueue'],
      resources: [`arn:aws:sqs:${region}:${acct}:janitor-sbx-*`, `arn:aws:sqs:${region}:${acct}:janitor-prod-*`],
    }));
    resetRole.addToPolicy(new iam.PolicyStatement({
      sid: 'ClearTheDailyQuotaItem',
      actions: ['dynamodb:DeleteItem'],
      resources: [`arn:aws:dynamodb:${region}:${acct}:table/janitor-dev-plans`],
    }));
    const resetFn = new lambda.Function(this, 'ResetFn', {
      functionName: 'janitor-dev-reset',
      runtime: lambda.Runtime.PYTHON_3_13,
      architecture: lambda.Architecture.ARM_64,
      handler: 'handler.lambda_handler',
      code: lambda.Code.fromAsset(path.join(__dirname, '..', 'lambda', 'reset')),
      role: resetRole,
      timeout: Duration.seconds(60),
      memorySize: 128,
      logGroup: resetLogs,
      environment: { PLANS_TABLE: 'janitor-dev-plans' },
    });
    new events.Rule(this, 'NightlyReset', {
      ruleName: 'janitor-dev-reset-nightly',
      schedule: events.Schedule.cron({ minute: '0', hour: '3' }),
      targets: [new targets.LambdaFunction(resetFn)],
    });

    new CfnOutput(this, 'DemoUrl', { value: url.url });
    new CfnOutput(this, 'ResetFunctionName', { value: resetFn.functionName });
  }
}
