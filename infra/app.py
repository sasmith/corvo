"""CDK app: `cd infra && npx cdk deploy` (see README, "Scheduled lessons on AWS").

Context (cdk.json or -c key=value):
  alert_email   address subscribed to failure / needs-review alerts (confirm the email)
  extra_feeds   ["bucket/prefix", ...] feeds outside the stack's bucket the worker
                may publish to (a course's [feed] bucket and prefix)
  operators     IAM user names allowed to use the bucket and secret and invoke
                the Lambdas (local `corvo` with S3 storage, setting keys)
  schedule      EventBridge Scheduler expression, default daily 06:00
  timezone      for the schedule, default America/Los_Angeles
"""

import os
import sys
from pathlib import Path

import aws_cdk as cdk

sys.path.insert(0, str(Path(__file__).resolve().parent))
from stack import CorvoStack  # noqa: E402

app = cdk.App()
ctx = app.node.try_get_context
stack = CorvoStack(
    app,
    "Comenius",  # the stack id: AWS resource names derive from it, so it keeps the old name
    alert_email=ctx("alert_email") or None,
    extra_feeds=ctx("extra_feeds") or None,
    operators=ctx("operators") or None,
    schedule=ctx("schedule") or "cron(0 6 * * ? *)",
    timezone=ctx("timezone") or "America/Los_Angeles",
    env=cdk.Environment(
        account=ctx("account") or os.environ.get("CDK_DEFAULT_ACCOUNT"),
        region=ctx("region") or os.environ.get("CDK_DEFAULT_REGION"),
    ),
)
# Every role the stack creates carries this boundary (infra/iam/boundary-policy.json), and the
# CloudFormation execution policy refuses to create roles without it.
if boundary := ctx("permissions_boundary"):
    cdk.aws_iam.PermissionsBoundary.of(stack).apply(
        cdk.aws_iam.ManagedPolicy.from_managed_policy_name(stack, "Boundary", boundary)
    )
app.synth()
