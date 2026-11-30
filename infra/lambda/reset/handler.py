"""Nightly reset of the public demo.

Recreates any fixture queue that visitors deleted (same names and tags as the sandbox stack) and clears today's
deletion quota. Only touches janitor-sbx-* and janitor-prod-* names listed in fixtures.json.
"""
import json
import os
from datetime import datetime, timezone

import boto3
from botocore.exceptions import ClientError

SQS = boto3.client("sqs")
DDB = boto3.client("dynamodb")
TABLE = os.environ["PLANS_TABLE"]
HERE = os.path.dirname(__file__)


def lambda_handler(event, context):
    with open(os.path.join(HERE, "fixtures.json"), encoding="utf-8") as f:
        fixtures = json.load(f)
    created, existing, failed = [], [], []
    for fx in fixtures:
        name = fx["name"]
        try:
            SQS.get_queue_url(QueueName=name)
            existing.append(name)
            continue
        except ClientError as e:
            if e.response["Error"]["Code"] not in ("AWS.SimpleQueueService.NonExistentQueue", "QueueDoesNotExist"):
                failed.append((name, e.response["Error"]["Code"]))
                continue
        tags = {"Project": "cost-janitor", "Environment": "dev", "Owner": "dines", "ManagedBy": "cdk-reset"}
        tags.update(fx["tags"])
        try:
            SQS.create_queue(QueueName=name, tags=tags, Attributes={"SqsManagedSseEnabled": "true", "MessageRetentionPeriod": "86400"})
            created.append(name)
        except ClientError as e:
            failed.append((name, e.response["Error"]["Code"]))  # e.g. name still locked for 60s after a delete
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    DDB.delete_item(TableName=TABLE, Key={"pk": {"S": f"quota#{today}"}})
    out = {"created": created, "already_present": len(existing), "failed": failed, "quota_cleared_for": today}
    print(json.dumps(out))
    return out
