"""CDK app: `infra/deploy.sh TARGET` (see README, "Scheduled lessons on AWS").

The target (`-c target=NAME`, else the default in infra/targets.json) sets the account,
region, stack name, bucket and secret names, bootstrap qualifier, permissions boundary
and the feeds outside the stack's bucket the worker may publish to.

Context (cdk.json or -c key=value):
  target        an entry of infra/targets.json
  alert_email   address subscribed to failure / needs-review alerts (confirm the email)
  operators     IAM user names allowed to use the bucket and secret and invoke
                the Lambdas (local `corvo` with S3 storage, setting keys)
  schedule      EventBridge Scheduler expression, default daily 06:00
  timezone      for the schedule, default America/Los_Angeles
"""

import sys
from pathlib import Path

import aws_cdk as cdk

sys.path.insert(0, str(Path(__file__).resolve().parent))
import targets  # noqa: E402
from stack import CorvoStack  # noqa: E402

app = cdk.App()
ctx = app.node.try_get_context
target = targets.load(ctx("target"))
stack = CorvoStack(
    app,
    target.name,  # the stack id: the stack's resource names derive from it
    data_bucket=target.data_bucket,
    secret_name=target.secret_name,
    legacy_names=target.legacy_names,
    alert_email=ctx("alert_email") or None,
    extra_feeds=list(target.extra_feeds) or None,
    operators=ctx("operators") or None,
    schedule=ctx("schedule") or "cron(0 6 * * ? *)",
    timezone=ctx("timezone") or "America/Los_Angeles",
    env=cdk.Environment(account=target.account, region=target.region),
    synthesizer=cdk.DefaultStackSynthesizer(qualifier=target.qualifier),
)
# Every role the stack creates carries this boundary (infra/iam/templates/boundary-policy.json),
# and the CloudFormation execution policy refuses to create roles without it.
cdk.aws_iam.PermissionsBoundary.of(stack).apply(
    cdk.aws_iam.ManagedPolicy.from_managed_policy_name(stack, "Boundary", target.boundary_policy)
)
app.synth()
