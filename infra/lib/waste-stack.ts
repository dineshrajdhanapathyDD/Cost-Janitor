import { Stack, StackProps, Duration, RemovalPolicy, CfnOutput } from 'aws-cdk-lib';
import * as ddb from 'aws-cdk-lib/aws-dynamodb';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as lambda from 'aws-cdk-lib/aws-lambda';
import * as logs from 'aws-cdk-lib/aws-logs';
import { Construct } from 'constructs';
import * as path from 'path';

const ALLOWED_REGIONS = ['us-east-1'];

/**
 * Waste detection and recommendations. Read-only, and isolated from both the cost path and the cleanup path:
 *  - its own Lambda, role and cache table;
 *  - it can DESCRIBE EC2 and read metrics and prices, in the allowed regions only;
 *  - every mutating action is explicitly denied, so a mistake in the allow list can never turn a scan into a change.
 */
export class WasteStack extends Stack {
  constructor(scope: Construct, id: string, props: StackProps) {
    super(scope, id, props);
    const region = this.region;
    const acct = this.account;

    const cache = new ddb.Table(this, 'Cache', {
      tableName: 'janitor-dev-waste-cache',
      partitionKey: { name: 'pk', type: ddb.AttributeType.STRING },
      billingMode: ddb.BillingMode.PAY_PER_REQUEST,
      timeToLiveAttribute: 'expires_at',
      encryption: ddb.TableEncryption.AWS_MANAGED,
      removalPolicy: RemovalPolicy.DESTROY,
    });

    const wasteLogs = new logs.LogGroup(this, 'WasteLogs', {
      logGroupName: '/aws/lambda/janitor-dev-waste',
      retention: logs.RetentionDays.ONE_MONTH,
      removalPolicy: RemovalPolicy.DESTROY,
    });
    const role = new iam.Role(this, 'WasteRole', {
      roleName: 'janitor-dev-waste-role',
      assumedBy: new iam.ServicePrincipal('lambda.amazonaws.com'),
    });
    wasteLogs.grantWrite(role);

    const inRegion = { StringEquals: { 'aws:RequestedRegion': ALLOWED_REGIONS } };
    // These describe, metric and price actions have no resource-level permissions, so "*" is the only possible resource.
    // The region condition is the boundary.
    role.addToPolicy(new iam.PolicyStatement({
      sid: 'DescribeInAllowedRegionsOnly',
      actions: ['ec2:DescribeAddresses', 'ec2:DescribeVolumes', 'ec2:DescribeSnapshots', 'ec2:DescribeImages', 'ec2:DescribeInstances'],
      resources: ['*'],
      conditions: inRegion,
    }));
    role.addToPolicy(new iam.PolicyStatement({
      sid: 'ReadMetricsInAllowedRegionsOnly',
      actions: ['cloudwatch:GetMetricStatistics'],
      resources: ['*'],
      conditions: inRegion,
    }));
    role.addToPolicy(new iam.PolicyStatement({
      sid: 'ReadPublicListPrices',
      actions: ['pricing:GetProducts'],
      resources: ['*'],
    }));
    role.addToPolicy(new iam.PolicyStatement({
      sid: 'ListSandboxQueues',
      actions: ['sqs:ListQueues'],
      resources: ['*'],
      conditions: inRegion,
    }));
    role.addToPolicy(new iam.PolicyStatement({
      sid: 'ReadSandboxQueueTags',
      actions: ['sqs:ListQueueTags', 'sqs:GetQueueAttributes', 'sqs:GetQueueUrl'],
      resources: [`arn:aws:sqs:${region}:${acct}:janitor-sbx-*`],
    }));
    role.addToPolicy(new iam.PolicyStatement({
      sid: 'OwnPriceCacheOnly',
      actions: ['dynamodb:GetItem', 'dynamodb:PutItem'],
      resources: [cache.tableArn],
    }));
    role.addToPolicy(new iam.PolicyStatement({
      sid: 'NeverChangeAnythingOrReadBilling',
      effect: iam.Effect.DENY,
      actions: [
        'ec2:Allocate*', 'ec2:Associate*', 'ec2:Attach*', 'ec2:Create*', 'ec2:Delete*', 'ec2:Detach*', 'ec2:Disassociate*', 'ec2:Modify*',
        'ec2:Release*', 'ec2:Reboot*', 'ec2:Replace*', 'ec2:Run*', 'ec2:Start*', 'ec2:Stop*', 'ec2:Terminate*', 'ec2:Enable*', 'ec2:Disable*',
        'ec2:Copy*', 'ec2:Import*', 'ec2:Register*', 'ec2:Deregister*',
        'sqs:DeleteQueue', 'sqs:PurgeQueue', 'sqs:CreateQueue', 'sqs:SendMessage*', 'sqs:ReceiveMessage', 'sqs:DeleteMessage*',
        'sqs:SetQueueAttributes', 'sqs:TagQueue', 'sqs:UntagQueue', 'sqs:AddPermission', 'sqs:RemovePermission',
        'iam:*', 'sts:AssumeRole', 'organizations:*', 'account:*', 'ce:*', 'budgets:*', 'billing:*', 'payments:*', 'aws-portal:*',
        'lambda:*', 's3:*', 'rds:*', 'dynamodb:DeleteItem', 'dynamodb:UpdateItem', 'dynamodb:BatchWriteItem',
      ],
      resources: ['*'],
    }));

    const fn = new lambda.Function(this, 'WasteFn', {
      functionName: 'janitor-dev-waste',
      runtime: lambda.Runtime.PYTHON_3_13,
      architecture: lambda.Architecture.ARM_64,
      handler: 'handler.lambda_handler',
      code: lambda.Code.fromAsset(path.join(__dirname, '..', 'lambda', 'waste')),
      role,
      timeout: Duration.seconds(120),
      memorySize: 256,
      logGroup: wasteLogs,
      environment: {
        ALLOWED_ACCOUNT_ID: acct,
        ALLOWED_REGIONS: ALLOWED_REGIONS.join(','),
        CACHE_TABLE: cache.tableName,
        SQS_PREFIX: 'janitor-sbx-',
      },
    });

    new CfnOutput(this, 'WasteFunctionArn', { value: fn.functionArn });
  }
}
