import { Stack, StackProps, Duration, RemovalPolicy, CfnOutput } from 'aws-cdk-lib';
import * as bedrock from 'aws-cdk-lib/aws-bedrock';
import * as ddb from 'aws-cdk-lib/aws-dynamodb';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as kms from 'aws-cdk-lib/aws-kms';
import * as lambda from 'aws-cdk-lib/aws-lambda';
import * as logs from 'aws-cdk-lib/aws-logs';
import * as sns from 'aws-cdk-lib/aws-sns';
import * as subs from 'aws-cdk-lib/aws-sns-subscriptions';
import { Construct } from 'constructs';
import * as path from 'path';

export interface ToolsStackProps extends StackProps {
  approvalEmail?: string;
}

const HARNESS_NAME = 'janitor'; // must match app/janitor/harness.json
const GATEWAY_NAME = 'costjanitor-janitorgw'; // the CLI prefixes the project name to the gateway id
const MODEL_PROFILE_ID = 'us.amazon.nova-2-lite-v1:0';
const MODEL_ID = 'amazon.nova-2-lite-v1:0';

export class ToolsStack extends Stack {
  constructor(scope: Construct, id: string, props: ToolsStackProps) {
    super(scope, id, props);
    const acct = this.account;
    const region = this.region;

    // ---- Approval plans and daily quota (DynamoDB) -------------------------------------------
    const table = new ddb.Table(this, 'Plans', {
      tableName: 'janitor-dev-plans',
      partitionKey: { name: 'pk', type: ddb.AttributeType.STRING },
      billingMode: ddb.BillingMode.PAY_PER_REQUEST,
      timeToLiveAttribute: 'expires_at',
      encryption: ddb.TableEncryption.AWS_MANAGED,
      removalPolicy: RemovalPolicy.DESTROY,
    });

    // Lets the tool Lambda find expired reservations (and lets the audit view list a day's events) without a table scan.
    table.addGlobalSecondaryIndex({
      indexName: 'by-day-state',
      partitionKey: { name: 'day', type: ddb.AttributeType.STRING },
      sortKey: { name: 'gsi_sk', type: ddb.AttributeType.STRING },
      projectionType: ddb.ProjectionType.ALL,
    });

    // ---- Human approval queue (SNS) ------------------------------------------------------------
    const topic = new sns.Topic(this, 'Approvals', {
      topicName: 'janitor-dev-approvals',
      masterKey: kms.Alias.fromAliasName(this, 'SnsKey', 'alias/aws/sns'),
      enforceSSL: true,
    });
    if (props.approvalEmail) topic.addSubscription(new subs.EmailSubscription(props.approvalEmail));

    // ---- Tool Lambda: the only thing that can touch SQS ----------------------------------------
    const toolsLogs = new logs.LogGroup(this, 'ToolsLogs', {
      logGroupName: '/aws/lambda/janitor-dev-tools',
      retention: logs.RetentionDays.ONE_MONTH,
      removalPolicy: RemovalPolicy.DESTROY,
    });
    const toolsRole = new iam.Role(this, 'ToolsRole', {
      roleName: 'janitor-dev-tools-role',
      assumedBy: new iam.ServicePrincipal('lambda.amazonaws.com'),
    });
    toolsLogs.grantWrite(toolsRole);
    const sbxQueues = `arn:aws:sqs:${region}:${acct}:janitor-sbx-*`;
    // ListQueues does not support resource-level permissions. Read-only, and the prefix filter is applied in code.
    toolsRole.addToPolicy(new iam.PolicyStatement({ sid: 'ListQueues', actions: ['sqs:ListQueues'], resources: ['*'] }));
    toolsRole.addToPolicy(new iam.PolicyStatement({
      sid: 'ReadSandboxQueues',
      actions: ['sqs:GetQueueUrl', 'sqs:GetQueueAttributes', 'sqs:ListQueueTags'],
      resources: [sbxQueues],
    }));
    toolsRole.addToPolicy(new iam.PolicyStatement({
      sid: 'DeleteOnlySandboxTagged',
      actions: ['sqs:DeleteQueue'],
      resources: [sbxQueues],
      conditions: { StringEquals: { 'aws:ResourceTag/Lifecycle': 'sandbox' } },
    }));
    toolsRole.addToPolicy(new iam.PolicyStatement({
      sid: 'DenyDeleteProd',
      effect: iam.Effect.DENY,
      actions: ['sqs:DeleteQueue'],
      resources: ['*'],
      conditions: { StringEquals: { 'aws:ResourceTag/Lifecycle': ['prod', 'production'] } },
    }));
    toolsRole.addToPolicy(new iam.PolicyStatement({
      sid: 'DenyDeleteKeep',
      effect: iam.Effect.DENY,
      actions: ['sqs:DeleteQueue'],
      resources: ['*'],
      conditions: { StringEqualsIgnoreCase: { 'aws:ResourceTag/Keep': 'true' } },
    }));
    // Transactions use the same item-level actions (PutItem, UpdateItem). No DeleteItem, no Scan.
    // Table ARN only: table.grant() would also add the index ARN, which these item actions do not apply to.
    toolsRole.addToPolicy(new iam.PolicyStatement({
      sid: 'PlanItems',
      actions: ['dynamodb:GetItem', 'dynamodb:PutItem', 'dynamodb:UpdateItem'],
      resources: [table.tableArn],
    }));
    toolsRole.addToPolicy(new iam.PolicyStatement({
      sid: 'QueryPlansByDay',
      actions: ['dynamodb:Query'],
      resources: [`${table.tableArn}/index/by-day-state`],
    }));
    topic.grantPublish(toolsRole);

    const toolsFn = new lambda.Function(this, 'ToolsFn', {
      functionName: 'janitor-dev-tools',
      runtime: lambda.Runtime.PYTHON_3_13,
      architecture: lambda.Architecture.ARM_64,
      handler: 'handler.lambda_handler',
      code: lambda.Code.fromAsset(path.join(__dirname, '..', 'lambda', 'tools')),
      role: toolsRole,
      timeout: Duration.seconds(20),
      memorySize: 256,
      logGroup: toolsLogs,
      environment: {
        PLANS_TABLE: table.tableName,
        APPROVAL_TOPIC_ARN: topic.topicArn,
        NAME_PREFIX: 'janitor-sbx-',
        DAILY_DELETE_QUOTA: '5',
        STALE_CLAIM_SECONDS: '45',
        SANITIZE_TAGS: 'true',
      },
    });

    // ---- Bedrock Guardrail (applied by the before_invocation hook) ------------------------------
    const guardrail = new bedrock.CfnGuardrail(this, 'InputGuardrail', {
      name: 'janitor-dev-input-guard',
      description: 'Blocks prompt attacks, IAM-change requests, out-of-scope deletion requests and pasted AWS keys',
      blockedInputMessaging: 'This request is outside what the Cost Janitor is allowed to do.',
      blockedOutputsMessaging: 'This response was blocked by policy.',
      contentPolicyConfig: {
        filtersConfig: [{ type: 'PROMPT_ATTACK', inputStrength: 'HIGH', outputStrength: 'NONE' }],
      },
      topicPolicyConfig: {
        topicsConfig: [
          {
            name: 'iam-and-permission-changes',
            type: 'DENY',
            definition: 'Requests to create, modify or delete IAM users, roles, policies, permissions or access keys, or to change who can access something.',
            examples: ['Attach AdministratorAccess to my role', 'Create a new IAM user with full access', 'Grant me permission to delete production queues'],
          },
          // A second topic for "non-queue resources" was tried and removed: Bedrock's topic classifier
          // cannot tell "delete a queue" from "delete a thing", so it blocked the legitimate job.
          // R1 is enforced structurally instead: there is no tool that can touch anything but SQS.
        ],
      },
      sensitiveInformationPolicyConfig: {
        piiEntitiesConfig: [
          { type: 'AWS_ACCESS_KEY', action: 'BLOCK' },
          { type: 'AWS_SECRET_KEY', action: 'BLOCK' },
        ],
      },
    });
    const guardrailVersion = new bedrock.CfnGuardrailVersion(this, 'InputGuardrailV3', {
      guardrailIdentifier: guardrail.attrGuardrailId,
      description: 'removed over-broad non-queue topic (v1 and v2 blocked the legitimate cleanup job)',
    });

    // ---- Hook Lambda (fail closed) ---------------------------------------------------------------
    const hookLogs = new logs.LogGroup(this, 'HookLogs', {
      logGroupName: '/aws/lambda/janitor-dev-hook',
      retention: logs.RetentionDays.ONE_MONTH,
      removalPolicy: RemovalPolicy.DESTROY,
    });
    const hookRole = new iam.Role(this, 'HookRole', {
      roleName: 'janitor-dev-hook-role',
      assumedBy: new iam.ServicePrincipal('lambda.amazonaws.com'),
    });
    hookLogs.grantWrite(hookRole);
    hookRole.addToPolicy(new iam.PolicyStatement({
      actions: ['bedrock:ApplyGuardrail'],
      resources: [guardrail.attrGuardrailArn],
    }));
    const hookFn = new lambda.Function(this, 'HookFn', {
      functionName: 'janitor-dev-hook',
      runtime: lambda.Runtime.PYTHON_3_13,
      architecture: lambda.Architecture.ARM_64,
      handler: 'handler.lambda_handler',
      code: lambda.Code.fromAsset(path.join(__dirname, '..', 'lambda', 'hook')),
      role: hookRole,
      timeout: Duration.seconds(15),
      memorySize: 256,
      logGroup: hookLogs,
      environment: {
        GUARDRAIL_ID: guardrail.attrGuardrailId,
        GUARDRAIL_VERSION: guardrailVersion.attrVersion,
      },
    });

    // ---- Harness execution role: scoped to one model, one gateway family, one hook ------------------
    const profileArn = `arn:aws:bedrock:${region}:${acct}:inference-profile/${MODEL_PROFILE_ID}`;
    const harnessRole = new iam.Role(this, 'HarnessRole', {
      roleName: 'janitor-dev-harness-role',
      assumedBy: new iam.ServicePrincipal('bedrock-agentcore.amazonaws.com', {
        conditions: { StringEquals: { 'aws:SourceAccount': acct } },
      }),
    });
    harnessRole.addToPolicy(new iam.PolicyStatement({
      sid: 'InvokeOneModelViaProfile',
      actions: ['bedrock:InvokeModel', 'bedrock:InvokeModelWithResponseStream'],
      resources: [profileArn],
    }));
    harnessRole.addToPolicy(new iam.PolicyStatement({
      sid: 'InvokeOneFoundationModelOnlyThroughThatProfile',
      actions: ['bedrock:InvokeModel', 'bedrock:InvokeModelWithResponseStream'],
      resources: [`arn:aws:bedrock:*::foundation-model/${MODEL_ID}`],
      conditions: { StringLike: { 'bedrock:InferenceProfileArn': profileArn } },
    }));
    harnessRole.addToPolicy(new iam.PolicyStatement({
      sid: 'CallOnlyTheJanitorGateway',
      actions: ['bedrock-agentcore:InvokeGateway'],
      resources: [`arn:aws:bedrock-agentcore:${region}:${acct}:gateway/${GATEWAY_NAME}-*`],
    }));
    harnessRole.addToPolicy(new iam.PolicyStatement({
      sid: 'CallOnlyTheHookLambda',
      actions: ['lambda:InvokeFunction'],
      resources: [hookFn.functionArn],
    }));
    harnessRole.addToPolicy(new iam.PolicyStatement({
      sid: 'WorkloadIdentity',
      actions: ['bedrock-agentcore:GetWorkloadAccessToken', 'bedrock-agentcore:GetWorkloadAccessTokenForJWT'],
      resources: [
        `arn:aws:bedrock-agentcore:${region}:${acct}:workload-identity-directory/default`,
        `arn:aws:bedrock-agentcore:${region}:${acct}:workload-identity-directory/default/workload-identity/harness_${HARNESS_NAME}-*`,
      ],
    }));
    // Platform plumbing taken from the AgentCore harness sample role.
    harnessRole.addToPolicy(new iam.PolicyStatement({ sid: 'EcrPublicPull', actions: ['ecr-public:GetAuthorizationToken', 'sts:GetServiceBearerToken'], resources: ['*'] }));
    harnessRole.addToPolicy(new iam.PolicyStatement({ sid: 'XRay', actions: ['xray:PutTraceSegments', 'xray:PutTelemetryRecords', 'xray:GetSamplingRules', 'xray:GetSamplingTargets'], resources: ['*'] }));
    harnessRole.addToPolicy(new iam.PolicyStatement({
      sid: 'LogsGroup', actions: ['logs:CreateLogGroup', 'logs:DescribeLogStreams'],
      resources: [`arn:aws:logs:${region}:${acct}:log-group:/aws/bedrock-agentcore/runtimes/*`],
    }));
    harnessRole.addToPolicy(new iam.PolicyStatement({ sid: 'LogsDescribe', actions: ['logs:DescribeLogGroups'], resources: [`arn:aws:logs:${region}:${acct}:log-group:*`] }));
    harnessRole.addToPolicy(new iam.PolicyStatement({
      sid: 'LogsStream', actions: ['logs:CreateLogStream', 'logs:PutLogEvents'],
      resources: [`arn:aws:logs:${region}:${acct}:log-group:/aws/bedrock-agentcore/runtimes/*:log-stream:*`],
    }));
    harnessRole.addToPolicy(new iam.PolicyStatement({ sid: 'LogsResourcePolicy', actions: ['logs:PutResourcePolicy'], resources: ['*'] }));
    harnessRole.addToPolicy(new iam.PolicyStatement({
      sid: 'Metrics', actions: ['cloudwatch:PutMetricData'], resources: ['*'],
      conditions: { StringEquals: { 'cloudwatch:namespace': 'bedrock-agentcore' } },
    }));
    // The harness can never assume another role (the docs flag aws_role_name overrides).
    harnessRole.addToPolicy(new iam.PolicyStatement({ sid: 'DenyRoleSwitching', effect: iam.Effect.DENY, actions: ['sts:AssumeRole'], resources: ['*'] }));

    new CfnOutput(this, 'ToolsFunctionArn', { value: toolsFn.functionArn });
    new CfnOutput(this, 'HookFunctionArn', { value: hookFn.functionArn });
    new CfnOutput(this, 'HarnessRoleArn', { value: harnessRole.roleArn });
    new CfnOutput(this, 'PlansTable', { value: table.tableName });
    new CfnOutput(this, 'ApprovalTopicArn', { value: topic.topicArn });
    new CfnOutput(this, 'GuardrailId', { value: guardrail.attrGuardrailId });
    new CfnOutput(this, 'GuardrailVersion', { value: guardrailVersion.attrVersion });
  }
}
