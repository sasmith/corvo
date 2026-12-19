"""CDK app: `infra/deploy.sh TARGET` (see README, "Scheduled lessons on AWS").

The target (`-c target=NAME`, else the default in infra/targets.local.json, gitignored;
infra/targets.example.json is its template) sets the account,
region, stack name, bucket and secret names, bootstrap qualifier, permissions boundary
and the feeds outside the stack's bucket the worker may publish to.

Context (cdk.json or -c key=value):
  target        an entry of infra/targets.local.json
  alert_email   address subscribed to failure / needs-review alerts (confirm the email);
                default: the target's alert_email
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
from stack import CertStack, CorvoStack, Site  # noqa: E402

app = cdk.App()
ctx = app.node.try_get_context
target = targets.load(ctx("target"))
# The courses the image bundles must be the ones the target lists (courses/ is gitignored).
targets.check_bundle(target, Path(__file__).resolve().parent.parent)
synthesizer = cdk.DefaultStackSynthesizer
# The public site (docs/DOMAIN.md) comes in two steps: once the domain's hosted zone
# exists, the certificate stack (us-east-1); once its certificate ARN is in the targets file,
# the distribution, DNS records and mail in the main stack.
site = None
if target.domain_name and target.zone_id:
    CertStack(
        app,
        target.cert_stack,
        domain=target.domain_name,
        zone_id=target.zone_id,
        env=cdk.Environment(account=target.account, region=targets.EDGE_REGION),
        synthesizer=synthesizer(qualifier=target.qualifier),
    )
    if target.certificate_arn:
        d = target.domain or {}
        site = Site(
            domain=target.domain_name,
            zone_id=target.zone_id,
            certificate_arn=target.certificate_arn,
            dmarc_rua=d.get("dmarc_rua") or None,
            # Addresses already verified outside the stack aren't created again: CFN's early
            # validation refuses an AWS::SES::EmailIdentity that already exists.
            mail_test_recipients=tuple(
                a
                for a in d.get("mail_test_recipients") or ()
                if a not in set(d.get("mail_verified_outside_stack") or ())
            ),
            enforce_origin=bool(d.get("enforce_origin")),
        )
stack = CorvoStack(
    app,
    target.name,  # the stack id: the stack's resource names derive from it
    data_bucket=target.data_bucket,
    secret_name=target.secret_name,
    legacy_names=target.legacy_names,
    alert_email=ctx("alert_email") or target.alert_email or None,
    admin_email=target.admin_email or None,
    extra_feeds=list(target.extra_feeds) or None,
    operators=ctx("operators") or None,
    schedule=ctx("schedule") or "cron(0 6 * * ? *)",
    timezone=ctx("timezone") or "America/Los_Angeles",
    site=site,
    env=cdk.Environment(account=target.account, region=target.region),
    synthesizer=synthesizer(qualifier=target.qualifier),
)
# Every role the stack creates carries this boundary (infra/iam/templates/boundary-policy.json),
# and the CloudFormation execution policy refuses to create roles without it.
cdk.aws_iam.PermissionsBoundary.of(stack).apply(
    cdk.aws_iam.ManagedPolicy.from_managed_policy_name(stack, "Boundary", target.boundary_policy)
)
app.synth()
