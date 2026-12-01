import { Stack, StackProps, Duration, CfnOutput } from 'aws-cdk-lib';
import * as cw from 'aws-cdk-lib/aws-cloudwatch';
import * as cwa from 'aws-cdk-lib/aws-cloudwatch-actions';
import * as logs from 'aws-cdk-lib/aws-logs';
import * as sns from 'aws-cdk-lib/aws-sns';
import * as subs from 'aws-cdk-lib/aws-sns-subscriptions';
import { Construct } from 'constructs';

export interface ObsStackProps extends StackProps {
  alertEmail?: string;
}

const NS = 'CostJanitor';
const GROUPS = {
  hook: '/aws/lambda/janitor-dev-hook',
  tools: '/aws/lambda/janitor-dev-tools',
  cost: '/aws/lambda/janitor-dev-cost',
  waste: '/aws/lambda/janitor-dev-waste',
  demo: '/aws/lambda/janitor-dev-demo',
};
const FUNCTIONS = ['janitor-dev-hook', 'janitor-dev-tools', 'janitor-dev-cost', 'janitor-dev-waste', 'janitor-dev-demo'];

/**
 * Observability for the whole system. Everything here only READS the logs the Lambdas already write (structured JSON lines):
 *  - metric filters turn those lines into ten custom metrics in the CostJanitor namespace;
 *  - eight alarms notify one SNS topic;
 *  - one dashboard shows the defensive layers working.
 * Nothing in this stack can change the agent, its tools or any resource it governs.
 *
 * Cost, at us-east-1 list prices: 11 custom metrics, 9 alarms and 1 dashboard. The always-free tier covers 10 metrics, 10 alarms
 * and 3 dashboards, so with no other custom metrics or alarms in the account the cost is about $0.30 a month (the 11th metric).
 * Without the free tier it is about $0.30 per metric and $0.10 per alarm: at most about $4.20 a month. Metric filters and SNS are free.
 */
export class ObsStack extends Stack {
  constructor(scope: Construct, id: string, props: ObsStackProps) {
    super(scope, id, props);

    const topic = new sns.Topic(this, 'Alerts', { topicName: 'janitor-dev-alerts', displayName: 'Cost Janitor alerts' });
    if (props.alertEmail) topic.addSubscription(new subs.EmailSubscription(props.alertEmail));
    const action = new cwa.SnsAction(topic);

    const imported: Partial<Record<keyof typeof GROUPS, logs.ILogGroup>> = {};
    const group = (k: keyof typeof GROUPS) => (imported[k] ??= logs.LogGroup.fromLogGroupName(this, `Lg${k}`, GROUPS[k]));
    const metric = (name: string) => new cw.Metric({ namespace: NS, metricName: name, statistic: 'Sum', period: Duration.minutes(5) });
    const filter = (id: string, g: keyof typeof GROUPS, metricName: string, pattern: string, value = '1') =>
      new logs.MetricFilter(this, id, {
        logGroup: group(g), metricNamespace: NS, metricName, filterPattern: logs.FilterPattern.literal(pattern), metricValue: value, defaultValue: 0,
      });

    // ---- metric filters (patterns are tested against real log lines in tests/observability_unit.py) ----
    // ReadToolError counts failures that are NOT a rejected request. INVALID_REQUEST is the tool refusing bad input, which is the control working (56 of them
    // in one day of testing, including every question about 'this month' on the 1st); the hook-deny alarm covers probing.
    filter('HookDenied', 'hook', 'HookDenied', '{ $.layer = "hook" && $.decision = "deny" }');
    filter('GuardrailBlocked', 'hook', 'GuardrailBlocked', '{ $.layer = "hook" && $.decision = "deny" && $.reason = "Blocked by guardrail*" }');
    filter('QueueDeleted', 'tools', 'QueueDeleted', '{ $.layer = "tool-lambda" && $.event = "transition" && $.to = "DELETED" }');
    filter('PlanRefused', 'tools', 'PlanRefused', '{ $.layer = "tool-lambda" && $.tool = "plan_deletion" && $.result.status = "refused" }');
    filter('PlanNeedsHuman', 'tools', 'PlanNeedsHuman', '{ $.layer = "tool-lambda" && $.tool = "plan_deletion" && $.result.status = "needs_human" }');
    filter('DeleteOutcomeUnknown', 'tools', 'DeleteOutcomeUnknown', '{ $.layer = "tool-lambda" && $.event = "delete_outcome_unknown" }');
    filter('CostToolError', 'cost', 'ReadToolError', '{ $.layer = "cost-lambda" && $.ok IS FALSE && $.error != "INVALID_REQUEST" }');
    filter('WasteToolError', 'waste', 'ReadToolError', '{ $.layer = "waste-lambda" && $.ok IS FALSE && $.error != "INVALID_REQUEST" }');
    filter('CostCapReached', 'cost', 'CostCapReached', '{ $.layer = "cost-lambda" && $.error = "CE_DAILY_CAP_REACHED" }');
    filter('P0Alert', 'cost', 'P0Alert', '{ $.layer = "cost-lambda" && $.alerts > 0 }', '$.alerts');
    filter('DemoError', 'demo', 'DemoError', '{ $.layer = "demo" && $.error = "*" }');
    filter('UnverifiedAnswer', 'demo', 'UnverifiedAnswer', '{ $.layer = "verifier" && $.ok IS FALSE }');

    // ---- alarms ----
    const alarm = (id: string, name: string, desc: string, m: cw.IMetric, threshold: number, op = cw.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD) => {
      const a = new cw.Alarm(this, id, {
        alarmName: `janitor-dev-${name}`, alarmDescription: desc, metric: m, threshold, evaluationPeriods: 1, comparisonOperator: op,
        treatMissingData: cw.TreatMissingData.NOT_BREACHING,
      });
      a.addAlarmAction(action);
      return a;
    };
    const alarms = [
      alarm('AUnknown', 'delete-outcome-unknown', 'A delete call ended with an unknown outcome. Check the queue and the plan in the Audit Center.', metric('DeleteOutcomeUnknown'), 1),
      alarm('AQuota', 'deletions-above-daily-quota',
        'More than 5 queues were deleted in one UTC day. The quota is 5, so extra deletions mean human approvals or a quota failure. Check the audit trail.',
        metric('QueueDeleted').with({ period: Duration.days(1) }), 6),
      alarm('ADeny', 'hook-deny-burst', 'Ten or more requests or tool calls were denied by the hook in 5 minutes. Someone may be probing the agent.', metric('HookDenied'), 10),
      alarm('AReadErr', 'read-tool-errors', 'Three or more cost or waste tool errors in 15 minutes.', metric('ReadToolError').with({ period: Duration.minutes(15) }), 3),
      alarm('ACap', 'ce-daily-cap-reached', 'The daily Cost Explorer request cap was reached, so cost answers will fail until tomorrow.', metric('CostCapReached'), 1),
      alarm('AP0', 'p0-cost-anomaly', 'A cost investigation found a critical (P0) cost anomaly. It only fires when someone runs an investigation.', metric('P0Alert'), 1),
      alarm('ADemo', 'demo-errors', 'Five or more public demo errors in 15 minutes.', metric('DemoError').with({ period: Duration.minutes(15) }), 5),
      alarm('AUnverified', 'unverified-answers',
        'The answer verifier found a public answer with a dollar figure no tool returned, a figure with no stated basis, or a missing coverage statement. The public agent has no cost tools, so any dollar figure is suspect.',
        metric('UnverifiedAnswer'), 1),
    ];
    const fnErrors = new cw.MathExpression({
      expression: 'SUM(METRICS())', period: Duration.minutes(5), label: 'Lambda errors (all five functions)',
      usingMetrics: Object.fromEntries(FUNCTIONS.map((f, i) => [`e${i}`, new cw.Metric({ namespace: 'AWS/Lambda', metricName: 'Errors', dimensionsMap: { FunctionName: f }, statistic: 'Sum', period: Duration.minutes(5) })])),
    });
    alarms.push(alarm('ALambda', 'lambda-errors', 'Any of the five Lambda functions raised an error.', fnErrors, 1));

    // ---- dashboard ----
    const dash = new cw.Dashboard(this, 'Dash', { dashboardName: 'janitor-dev-overview' });
    const w = (title: string, ms: cw.IMetric[], width = 8) => new cw.GraphWidget({ title, left: ms, width, height: 6, period: Duration.minutes(5), statistic: 'Sum' });
    dash.addWidgets(
      new cw.AlarmStatusWidget({ title: 'Alarms', alarms, width: 24, height: 3 }),
      w('Layer 1 and 3: hook decisions', [metric('HookDenied'), metric('GuardrailBlocked')]),
      w('Layer 5: cleanup plans', [metric('PlanRefused'), metric('PlanNeedsHuman'), metric('QueueDeleted'), metric('DeleteOutcomeUnknown')]),
      w('Read tools: errors, cap, P0 anomalies', [metric('ReadToolError'), metric('CostCapReached'), metric('P0Alert')]),
      new cw.GraphWidget({
        title: 'Lambda invocations', width: 12, height: 6, period: Duration.minutes(5), statistic: 'Sum',
        left: FUNCTIONS.map((f) => new cw.Metric({ namespace: 'AWS/Lambda', metricName: 'Invocations', dimensionsMap: { FunctionName: f }, statistic: 'Sum', period: Duration.minutes(5) })),
      }),
      new cw.GraphWidget({
        title: 'Lambda duration (p95)', width: 12, height: 6, period: Duration.minutes(5),
        left: FUNCTIONS.map((f) => new cw.Metric({ namespace: 'AWS/Lambda', metricName: 'Duration', dimensionsMap: { FunctionName: f }, statistic: 'p95', period: Duration.minutes(5) })),
      }),
    );

    new CfnOutput(this, 'AlertsTopicArn', { value: topic.topicArn });
    new CfnOutput(this, 'DashboardName', { value: 'janitor-dev-overview' });
  }
}
