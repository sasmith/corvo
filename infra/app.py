"""CDK app: `cd infra && npx aws-cdk@2 deploy` (see README, "Scheduled lessons on AWS").

Context (cdk.json or -c key=value):
  alert_email   address subscribed to failure / needs-review alerts (confirm the email)
  extra_feeds   ["bucket/prefix", ...] feeds outside the stack's bucket the worker
                may publish to (a course's [feed] bucket and prefix)
  operators     IAM user names allowed to use the bucket and secret and invoke
                the Lambdas (local `comenius` with S3 storage, setting keys)
  schedule      EventBridge Scheduler expression, default daily 06:00
  timezone      for the schedule, default America/Los_Angeles
"""

import os
import sys
from pathlib import Path

import aws_cdk as cdk

sys.path.insert(0, str(Path(__file__).resolve().parent))
from stack import ComeniusStack  # noqa: E402

app = cdk.App()
ctx = app.node.try_get_context
ComeniusStack(
    app,
    "Comenius",
    alert_email=ctx("alert_email") or None,
    extra_feeds=ctx("extra_feeds") or None,
    operators=ctx("operators") or None,
    schedule=ctx("schedule") or "cron(0 6 * * ? *)",
    timezone=ctx("timezone") or "America/Los_Angeles",
    env=cdk.Environment(
        account=os.environ.get("CDK_DEFAULT_ACCOUNT"),
        region=ctx("region") or os.environ.get("CDK_DEFAULT_REGION"),
    ),
)
app.synth()
