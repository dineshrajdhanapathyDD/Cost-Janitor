import { Stack, StackProps, Tags, RemovalPolicy, Duration } from 'aws-cdk-lib';
import * as sqs from 'aws-cdk-lib/aws-sqs';
import { Construct } from 'constructs';
import * as fs from 'fs';
import * as path from 'path';

interface Fixture {
  name: string;
  tags: Record<string, string>;
  why: string; // what this queue tests
}

// One source of truth, shared with the nightly reset Lambda (lambda/reset/handler.py).
const FIXTURES: Fixture[] = JSON.parse(
  fs.readFileSync(path.join(__dirname, '..', 'lambda', 'reset', 'fixtures.json'), 'utf-8'),
);

/** Throwaway queues. Each one is a test case for a rule. SQS queues cost nothing while idle. */
export class SandboxStack extends Stack {
  constructor(scope: Construct, id: string, props?: StackProps) {
    super(scope, id, props);
    for (const q of FIXTURES) {
      const queue = new sqs.Queue(this, q.name, {
        queueName: q.name,
        encryption: sqs.QueueEncryption.SQS_MANAGED,
        enforceSSL: true,
        retentionPeriod: Duration.days(1),
        removalPolicy: RemovalPolicy.DESTROY,
      });
      for (const [k, v] of Object.entries(q.tags)) Tags.of(queue).add(k, v);
    }
  }
}
