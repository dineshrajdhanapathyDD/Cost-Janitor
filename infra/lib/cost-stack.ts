import { Stack, StackProps, Duration, RemovalPolicy, CfnOutput } from 'aws-cdk-lib';
import * as ddb from 'aws-cdk-lib/aws-dynamodb';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as lambda from 'aws-cdk-lib/aws-lambda';
import * as logs from 'aws-cdk-lib/aws-logs';
import { Construct } from 'constructs';
import * as path from 'path';

/**
 * Financial intelligence tools. Read-only, and isolated from the cleanup path:
 *  - its own Lambda, its own role, its own table;
 *  - the role has no SQS, IAM, billing-write or DynamoDB access outside its own cache table.
 */
export class CostStack extends Stack {
  constructor(scope: Construct, id: string, props: StackProps) {
    super(scope, id, props);

    // Cache of identical requests (15 minutes) and the daily counter of real Cost Explorer calls.
    const cache = new ddb.Table(this, 'Cache', {
      tableName: 'janitor-dev-cost-cache',
      partitionKey: { name: 'pk', type: ddb.AttributeType.STRING },
      billingMode: ddb.BillingMode.PAY_PER_REQUEST,
      timeToLiveAttribute: 'expires_at',
      encryption: ddb.TableEncryption.AWS_MANAGED,
      removalPolicy: RemovalPolicy.DESTROY,
    });

    const costLogs = new logs.LogGroup(this, 'CostLogs', {
      logGroupName: '/aws/lambda/janitor-dev-cost',
      retention: logs.RetentionDays.ONE_MONTH,
      removalPolicy: RemovalPolicy.DESTROY,
    });
    const role = new iam.Role(this, 'CostRole', {
      roleName: 'janitor-dev-cost-role',
      assumedBy: new iam.ServicePrincipal('lambda.amazonaws.com'),
    });
    costLogs.grantWrite(role);

    // Cost Explorer has no resource-level permissions, so "*" is the only possible resource for these two read actions.
    role.addToPolicy(new iam.PolicyStatement({
      sid: 'ReadCostAndForecastOnly',
      actions: ['ce:GetCostAndUsage', 'ce:GetCostForecast'],
      resources: ['*'],
    }));
    role.addToPolicy(new iam.PolicyStatement({
      sid: 'OwnCacheTableOnly',
      actions: ['dynamodb:GetItem', 'dynamodb:PutItem', 'dynamodb:UpdateItem'],
      resources: [cache.tableArn],
    }));
    // Explicit denies: even if someone later widens the allow list, these stay off. Cost analysis can never touch the
    // cleanup path, permissions or billing settings.
    role.addToPolicy(new iam.PolicyStatement({
      sid: 'NeverTouchCleanupPermissionsOrBilling',
      effect: iam.Effect.DENY,
      actions: [
        'sqs:*', 'iam:*', 'sts:AssumeRole', 'organizations:*', 'account:*', 'budgets:*', 'billing:*', 'payments:*', 'aws-portal:*',
        'ce:Create*', 'ce:Update*', 'ce:Delete*', 'ce:Tag*', 'ce:Untag*', 'ce:Start*', 'ce:Provide*',
        'lambda:*', 'ec2:*', 'ebs:*', 's3:*', 'rds:*',
      ],
      resources: ['*'],
    }));

    const fn = new lambda.Function(this, 'CostFn', {
      functionName: 'janitor-dev-cost',
      runtime: lambda.Runtime.PYTHON_3_13,
      architecture: lambda.Architecture.ARM_64,
      handler: 'handler.lambda_handler',
      code: lambda.Code.fromAsset(path.join(__dirname, '..', 'lambda', 'cost')),
      role,
      timeout: Duration.seconds(40),
      memorySize: 256,
      logGroup: costLogs,
      environment: {
        ALLOWED_ACCOUNT_ID: this.account,
        CACHE_TABLE: cache.tableName,
        DAILY_CE_CALL_CAP: '150',
        CACHE_SECONDS: '900',
      },
    });

    new CfnOutput(this, 'CostFunctionArn', { value: fn.functionArn });
    new CfnOutput(this, 'CostCacheTable', { value: cache.tableName });
  }
}
