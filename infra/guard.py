"""Spending limits and the GitHub deploy role: what must stay out of a deploy's reach
(docs/DEPLOY.md). Run by a human with the target's admin profile, never by the pipeline.

    uv run python infra/guard.py limits [TARGET]      # function limits, breaker, budget hook
    uv run python infra/guard.py status [TARGET]      # what is in place, and is it tripped
    uv run python infra/guard.py trip [TARGET]        # stop Corvo now (also the drill)
    uv run python infra/guard.py reset [TARGET]       # start it again
    uv run python infra/guard.py org-policy [TARGET] --management-profile old-admin
    uv run python infra/guard.py pipeline [TARGET]    # image repository, GitHub's AWS role
    uv run python infra/guard.py github [TARGET]      # the repo's settings, with your `gh`

The two CloudFormation stacks are <slug>-limits and <slug>-pipeline. Their resources are
named <slug>-..., which Corvo's own deploy permissions (<Name>-...) don't cover.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import targets  # noqa: E402

GUARD = HERE / "guard"
REPO, REPO_ID = "sasmith/corvo", 1423990658
OWNER_ID = 2469501  # also the reviewer of every deploy
ENVIRONMENT = "production"
# The repository was created after 2026-07-15, so GitHub puts the ids in the subject: a new
# repository under the same name can't pass for this one.
SUBJECT = (
    f"repo:{REPO.split('/')[0]}@{OWNER_ID}/{REPO.split('/')[1]}@{REPO_ID}:environment:{ENVIRONMENT}"
)
UNRESERVED = 100  # Lambda keeps this much concurrency unreserved


def settings() -> dict[str, Any]:
    return json.loads((GUARD / "settings.json").read_text())


# -- templates ---------------------------------------------------------------------------


def limits_template(t: targets.Target) -> dict[str, Any]:
    slug, arn = t.slug, f"arn:aws:iam::{t.account}"
    limits = [
        {k: v for k, v in limit.items() if k != "_doc"}
        | {"region": limit["region"].replace("@REGION", t.region)}
        for limit in settings()["breaker"]
    ]
    since = f"/{slug}-limits/since"
    stop = {"Ref": "StopPolicy"}
    breaker = f"{slug}-limits-breaker"
    alarm = {
        "Type": "AWS::CloudWatch::Alarm",
        "Properties": {
            "Namespace": "AWS/Lambda",
            "Dimensions": [{"Name": "FunctionName", "Value": breaker}],
            "Statistic": "Sum",
            "Period": 900,
            "EvaluationPeriods": 1,
            "Threshold": 1,
            "AlarmActions": [{"Ref": "Alerts"}],
        },
    }

    def alarm_on(metric: str, compare: str, missing: str, text: str) -> dict[str, Any]:
        more = {
            "MetricName": metric,
            "ComparisonOperator": compare,
            "TreatMissingData": missing,
            "AlarmDescription": text,
        }
        return alarm | {"Properties": alarm["Properties"] | more}

    return {
        "AWSTemplateFormatVersion": "2010-09-09",
        "Description": f"{t.name} spending limits (infra/guard.py). Admin-run.",
        "Resources": {
            "StopPolicy": {
                "Type": "AWS::IAM::ManagedPolicy",
                "Properties": {
                    "ManagedPolicyName": f"{slug}-limits-stop",
                    "Description": "Attached to every role of the stack when the breaker trips",
                    "PolicyDocument": {
                        "Version": "2012-10-17",
                        "Statement": [{"Effect": "Deny", "Action": "*", "Resource": "*"}],
                    },
                },
            },
            "Alerts": {
                "Type": "AWS::SNS::Topic",
                "Properties": {
                    "TopicName": f"{slug}-limits-alerts",
                    **(
                        {"Subscription": [{"Protocol": "email", "Endpoint": t.alert_email}]}
                        if t.alert_email
                        else {}
                    ),
                },
            },
            "Trip": {
                "Type": "AWS::SNS::Topic",
                "Properties": {
                    "TopicName": f"{slug}-limits-trip",
                    "Subscription": [
                        {"Protocol": "lambda", "Endpoint": {"Fn::GetAtt": ["Breaker", "Arn"]}}
                    ],
                },
            },
            "TripPolicy": {
                "Type": "AWS::SNS::TopicPolicy",
                "Properties": {
                    "Topics": [{"Ref": "Trip"}],
                    "PolicyDocument": {
                        "Version": "2012-10-17",
                        "Statement": [
                            {
                                "Effect": "Allow",
                                "Principal": {"Service": "budgets.amazonaws.com"},
                                "Action": "sns:Publish",
                                "Resource": {"Ref": "Trip"},
                                "Condition": {
                                    "StringEquals": {"aws:SourceAccount": t.account},
                                    "ArnLike": {"aws:SourceArn": f"arn:aws:budgets::{t.account}:*"},
                                },
                            }
                        ],
                    },
                },
            },
            "Since": {
                "Type": "AWS::SSM::Parameter",
                "Properties": {
                    "Name": since,
                    "Type": "String",
                    "Value": "0",
                    "Description": "Unix time of the last reset; earlier use is ignored",
                },
            },
            "BreakerLogs": {
                "Type": "AWS::Logs::LogGroup",
                "Properties": {"LogGroupName": f"/aws/lambda/{breaker}", "RetentionInDays": 90},
            },
            "BreakerRole": {
                "Type": "AWS::IAM::Role",
                "Properties": {
                    "RoleName": breaker,
                    "AssumeRolePolicyDocument": {
                        "Version": "2012-10-17",
                        "Statement": [
                            {
                                "Effect": "Allow",
                                "Principal": {"Service": "lambda.amazonaws.com"},
                                "Action": "sts:AssumeRole",
                            }
                        ],
                    },
                    "Policies": [
                        {
                            "PolicyName": "breaker",
                            "PolicyDocument": {
                                "Version": "2012-10-17",
                                "Statement": [
                                    {
                                        "Effect": "Allow",
                                        "Action": [
                                            "cloudwatch:GetMetricData",
                                            "iam:ListRoles",
                                            "lambda:ListFunctions",
                                        ],
                                        "Resource": "*",
                                    },
                                    {
                                        "Effect": "Allow",
                                        "Action": [
                                            "lambda:GetFunctionConcurrency",
                                            "lambda:PutFunctionConcurrency",
                                        ],
                                        "Resource": f"arn:aws:lambda:{t.region}:{t.account}"
                                        f":function:{t.name}-*",
                                    },
                                    {
                                        "Effect": "Allow",
                                        "Action": "iam:AttachRolePolicy",
                                        "Resource": f"{arn}:role/{t.name}-*",
                                        "Condition": {"ArnEquals": {"iam:PolicyARN": stop}},
                                    },
                                    {
                                        "Effect": "Allow",
                                        "Action": "ssm:GetParameter",
                                        "Resource": f"arn:aws:ssm:{t.region}:{t.account}"
                                        f":parameter{since}",
                                    },
                                    {
                                        "Effect": "Allow",
                                        "Action": "sns:Publish",
                                        "Resource": {"Ref": "Alerts"},
                                    },
                                    {
                                        "Effect": "Allow",
                                        "Action": ["logs:CreateLogStream", "logs:PutLogEvents"],
                                        "Resource": {"Fn::GetAtt": ["BreakerLogs", "Arn"]},
                                    },
                                ],
                            },
                        }
                    ],
                },
            },
            "Breaker": {
                "Type": "AWS::Lambda::Function",
                "Properties": {
                    "FunctionName": breaker,
                    "Runtime": "python3.13",
                    "Architectures": ["arm64"],
                    "Handler": "index.handler",
                    "Role": {"Fn::GetAtt": ["BreakerRole", "Arn"]},
                    "Timeout": 120,
                    "MemorySize": 256,
                    "Code": {"ZipFile": (GUARD / "breaker.py").read_text()},
                    "Environment": {
                        "Variables": {
                            "PREFIX": f"{t.name}-",
                            "STOP_POLICY_ARN": stop,
                            "ALERTS_TOPIC": {"Ref": "Alerts"},
                            "SINCE_PARAM": since,
                            "LIMITS": json.dumps(limits),
                        }
                    },
                },
            },
            "Every5Minutes": {
                "Type": "AWS::Events::Rule",
                "Properties": {
                    "Name": f"{slug}-limits-check",
                    "ScheduleExpression": "rate(5 minutes)",
                    "Targets": [{"Id": "breaker", "Arn": {"Fn::GetAtt": ["Breaker", "Arn"]}}],
                },
            },
            "AllowSchedule": {
                "Type": "AWS::Lambda::Permission",
                "Properties": {
                    "FunctionName": {"Ref": "Breaker"},
                    "Action": "lambda:InvokeFunction",
                    "Principal": "events.amazonaws.com",
                    "SourceArn": {"Fn::GetAtt": ["Every5Minutes", "Arn"]},
                },
            },
            "AllowTrip": {
                "Type": "AWS::Lambda::Permission",
                "Properties": {
                    "FunctionName": {"Ref": "Breaker"},
                    "Action": "lambda:InvokeFunction",
                    "Principal": "sns.amazonaws.com",
                    "SourceArn": {"Ref": "Trip"},
                },
            },
            "BreakerErrors": alarm_on(
                "Errors",
                "GreaterThanOrEqualToThreshold",
                "notBreaching",
                "The circuit breaker failed; Corvo's fast spending limit may not work",
            ),
            "BreakerSilent": alarm_on(
                "Invocations",
                "LessThanThreshold",
                "breaching",
                "The circuit breaker hasn't run for 15 minutes",
            ),
        },
        "Outputs": {
            "StopPolicyArn": {"Value": stop},
            "TripTopicArn": {"Value": {"Ref": "Trip"}},
            "BreakerName": {"Value": {"Ref": "Breaker"}},
        },
    }


def pipeline_template(t: targets.Target, functions: list[str]) -> dict[str, Any]:
    """What GitHub gets in AWS: push an image, and point the named functions at one."""
    host = "token.actions.githubusercontent.com"
    pull = ["ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer"]
    ecr = f"arn:aws:ecr:{t.region}:{t.account}:repository"
    keep = {
        "rulePriority": 1,
        "description": "Keep the last 30 images for rollbacks",
        "selection": {"tagStatus": "any", "countType": "imageCountMoreThan", "countNumber": 30},
        "action": {"type": "expire"},
    }
    return {
        "AWSTemplateFormatVersion": "2010-09-09",
        "Description": f"{t.name} deploys from GitHub (infra/guard.py). Admin-run.",
        "Resources": {
            "GitHub": {
                "Type": "AWS::IAM::OIDCProvider",
                "Properties": {"Url": f"https://{host}", "ClientIdList": ["sts.amazonaws.com"]},
            },
            "Images": {
                "Type": "AWS::ECR::Repository",
                "DeletionPolicy": "Retain",
                "UpdateReplacePolicy": "Retain",
                "Properties": {
                    "RepositoryName": f"{t.slug}-app",
                    "ImageTagMutability": "IMMUTABLE",
                    "LifecyclePolicy": {"LifecyclePolicyText": json.dumps({"rules": [keep]})},
                    "RepositoryPolicyText": {
                        "Version": "2012-10-17",
                        "Statement": [
                            {
                                "Sid": "LambdaPulls",
                                "Effect": "Allow",
                                "Principal": {"Service": "lambda.amazonaws.com"},
                                "Action": pull,
                                "Condition": {"StringEquals": {"aws:SourceAccount": t.account}},
                            }
                        ],
                    },
                },
            },
            "DeployRole": {
                "Type": "AWS::IAM::Role",
                "Properties": {
                    "RoleName": f"{t.slug}-github-deploy",
                    "MaxSessionDuration": 3600,
                    "AssumeRolePolicyDocument": {
                        "Version": "2012-10-17",
                        "Statement": [
                            {
                                "Effect": "Allow",
                                "Principal": {"Federated": {"Ref": "GitHub"}},
                                "Action": "sts:AssumeRoleWithWebIdentity",
                                "Condition": {
                                    "StringEquals": {
                                        f"{host}:aud": "sts.amazonaws.com",
                                        f"{host}:sub": SUBJECT,
                                    }
                                },
                            }
                        ],
                    },
                    "Policies": [
                        {
                            "PolicyName": "deploy-code",
                            "PolicyDocument": {
                                "Version": "2012-10-17",
                                "Statement": [
                                    {
                                        "Sid": "SignInToTheRegistry",
                                        "Effect": "Allow",
                                        "Action": "ecr:GetAuthorizationToken",
                                        "Resource": "*",
                                    },
                                    {
                                        "Sid": "PushImages",
                                        "Effect": "Allow",
                                        "Action": [
                                            *pull,
                                            "ecr:BatchCheckLayerAvailability",
                                            "ecr:CompleteLayerUpload",
                                            "ecr:DescribeImages",
                                            "ecr:GetRepositoryPolicy",
                                            "ecr:InitiateLayerUpload",
                                            "ecr:PutImage",
                                            "ecr:UploadLayerPart",
                                        ],
                                        "Resource": {"Fn::GetAtt": ["Images", "Arn"]},
                                    },
                                    {
                                        # The first rollback goes back to an image that
                                        # infra/deploy.sh pushed.
                                        "Sid": "PullImagesFromLaptopDeploys",
                                        "Effect": "Allow",
                                        "Action": [*pull, "ecr:GetRepositoryPolicy"],
                                        "Resource": f"{ecr}/cdk-{t.qualifier}-container-assets-"
                                        f"{t.account}-{t.region}",
                                    },
                                    {
                                        "Sid": "ReplaceFunctionCode",
                                        "Effect": "Allow",
                                        "Action": [
                                            "lambda:GetFunction",
                                            "lambda:GetFunctionConfiguration",
                                            "lambda:UpdateFunctionCode",
                                        ],
                                        "Resource": [
                                            f"arn:aws:lambda:{t.region}:{t.account}:function:{f}"
                                            for f in functions
                                        ],
                                    },
                                ],
                            },
                        }
                    ],
                },
            },
        },
        "Outputs": {
            "RoleArn": {"Value": {"Fn::GetAtt": ["DeployRole", "Arn"]}},
            "Repository": {"Value": {"Ref": "Images"}},
        },
    }


def org_policy(t: targets.Target) -> dict[str, Any]:
    return json.loads((GUARD / "org-policy.json").read_text().replace("${REGION}", t.region))


# -- AWS ---------------------------------------------------------------------------------


class Admin:
    """The target's account through its admin profile."""

    def __init__(self, t: targets.Target, session: Any = None) -> None:
        import boto3

        self.t = t
        profile = os.environ.get("CORVO_AWS_PROFILE") or t.admin_profile
        self.session = session or boto3.Session(profile_name=profile, region_name=t.region)
        caller = self.client("sts").get_caller_identity()["Account"]
        if caller != t.account:
            raise SystemExit(f"these credentials are not for target {t.key!r}'s account")

    def client(self, name: str) -> Any:
        return self.session.client(name)

    def functions(self) -> dict[str, str]:
        """The stack's functions: {"Web": "Corvo-Web...", ...}."""
        out = {}
        pages = self.client("cloudformation").get_paginator("list_stack_resources")
        for page in pages.paginate(StackName=self.t.name):
            for r in page["StackResourceSummaries"]:
                if r["ResourceType"] == "AWS::Lambda::Function":
                    out[re.sub(r"[0-9A-F]{8}$", "", r["LogicalResourceId"])] = r[
                        "PhysicalResourceId"
                    ]
        if not out:
            raise SystemExit(f"stack {self.t.name} has no functions")
        return out

    def roles(self) -> list[str]:
        pages = self.client("iam").get_paginator("list_roles").paginate()
        names = [r["RoleName"] for p in pages for r in p["Roles"]]
        return [n for n in names if n.startswith(f"{self.t.name}-")]

    def outputs(self, stack: str) -> dict[str, str]:
        cfn = self.client("cloudformation")
        try:
            [s] = cfn.describe_stacks(StackName=stack)["Stacks"]
        except cfn.exceptions.ClientError as e:
            if "does not exist" in str(e):
                return {}
            raise
        return {o["OutputKey"]: o["OutputValue"] for o in s.get("Outputs", [])}

    def deploy(self, stack: str, template: dict[str, Any]) -> dict[str, str]:
        cfn = self.client("cloudformation")
        args = {
            "StackName": stack,
            "TemplateBody": json.dumps(template),
            "Capabilities": ["CAPABILITY_NAMED_IAM"],
        }
        try:
            cfn.create_stack(**args, OnFailure="DELETE")
            waiter = "stack_create_complete"
        except cfn.exceptions.AlreadyExistsException:
            try:
                cfn.update_stack(**args)
                waiter = "stack_update_complete"
            except cfn.exceptions.ClientError as e:
                if "No updates are to be performed" not in str(e):
                    raise
                print(f"{stack}: nothing to change")
                return self.outputs(stack)
        print(f"{stack}: deploying...")
        cfn.get_waiter(waiter).wait(StackName=stack, WaiterConfig={"Delay": 5})
        print(f"{stack}: done")
        return self.outputs(stack)

    # Limits -----------------------------------------------------------------------------
    @property
    def limits_stack(self) -> str:
        return f"{self.t.slug}-limits"

    def stop_policy(self) -> str:
        arn = self.outputs(self.limits_stack).get("StopPolicyArn")
        if not arn:
            raise SystemExit(f"no {self.limits_stack} stack: run `infra/guard.py limits` first")
        return arn

    def stopped_roles(self, policy: str) -> list[str]:
        pages = self.client("iam").get_paginator("list_entities_for_policy")
        found = pages.paginate(PolicyArn=policy, EntityFilter="Role")
        return [r["RoleName"] for p in found for r in p["PolicyRoles"]]

    def reserve(self, *, restart: bool = False) -> None:
        """Each function's concurrency limit. One the settings don't name gets 1. With
        `restart`, a quota too small for the limits doesn't keep Corvo stopped."""
        lam, want = self.client("lambda"), settings()["concurrency"]
        functions = self.functions()
        plan = {name: want.get(kind, 1) for kind, name in functions.items()}
        quota = lam.get_account_settings()["AccountLimit"]["ConcurrentExecutions"]
        short = quota < sum(plan.values()) + UNRESERVED
        if short and restart:
            for name in plan:
                lam.delete_function_concurrency(FunctionName=name)
            print(f"NOT DONE: function limits (this account may run only {quota} at once).")
            return
        if short:
            raise SystemExit(
                f"This account may run {quota} functions at once, and the limits need "
                f"{sum(plan.values()) + UNRESERVED}. Ask for 1000 in Service Quotas (Lambda, "
                "Concurrent executions; it costs nothing), then run this again."
            )
        for kind, name in functions.items():
            lam.put_function_concurrency(FunctionName=name, ReservedConcurrentExecutions=plan[name])
            print(f"{kind}: at most {plan[name]} at once")

    def hook_budget(self, topic: str) -> bool:
        """The budget's 100% notification also trips the breaker."""
        budgets, name = self.client("budgets"), f"{self.t.slug}-monthly"
        try:
            budgets.create_subscriber(
                AccountId=self.t.account,
                BudgetName=name,
                Notification={
                    "NotificationType": "ACTUAL",
                    "ComparisonOperator": "GREATER_THAN",
                    "Threshold": 100,
                    "ThresholdType": "PERCENTAGE",
                },
                Subscriber={"SubscriptionType": "SNS", "Address": topic},
            )
        except budgets.exceptions.DuplicateRecordException:
            pass
        except budgets.exceptions.NotFoundException:
            print(f"NOT DONE: no budget {name} with a 100% alert. Run infra/budget.sh, then this.")
            return False
        print(f"budget {name}: trips the breaker at 100%")
        return True

    def limits(self) -> bool:
        out = self.deploy(self.limits_stack, limits_template(self.t))
        hooked = self.hook_budget(out["TripTopicArn"])
        if self.stopped_roles(out["StopPolicyArn"]):
            print("The breaker is tripped, so function limits stay at 0. `reset` sets them.")
        else:
            self.reserve()
        return hooked

    def trip(self) -> None:
        out = self.outputs(self.limits_stack)
        if not out:
            raise SystemExit(f"no {self.limits_stack} stack: run `infra/guard.py limits` first")
        reply = self.client("lambda").invoke(
            FunctionName=out["BreakerName"], Payload=json.dumps({"trip": "infra/guard.py trip"})
        )
        if reply.get("FunctionError"):
            raise SystemExit(f"the breaker failed: {reply['Payload'].read().decode()}")
        print("Tripped: Corvo is stopped. `infra/guard.py reset` starts it again.")

    def reset(self) -> None:
        policy = self.stop_policy()
        # First, or the breaker would trip again on the same hour's use.
        self.client("ssm").put_parameter(
            Name=f"/{self.t.slug}-limits/since",
            Value=str(int(time.time())),
            Type="String",
            Overwrite=True,
        )
        for role in self.stopped_roles(policy):
            self.client("iam").detach_role_policy(RoleName=role, PolicyArn=policy)
        self.reserve(restart=True)
        budget_stop = f"arn:aws:iam::{self.t.account}:policy/{self.t.budget_stop_policy}"
        iam = self.client("iam")
        try:
            still = self.stopped_roles(budget_stop)
        except iam.exceptions.NoSuchEntityException:
            still = []
        if still:
            print(
                "The AWS budget's own stop is still on, so lessons can't run: "
                "docs/AWS-ACCOUNT.md, 'When the budget stops Corvo'."
            )
        else:
            print("Corvo is running again.")

    def status(self) -> None:
        lam = self.client("lambda")
        for kind, name in self.functions().items():
            n = lam.get_function_concurrency(FunctionName=name).get("ReservedConcurrentExecutions")
            print(f"{kind}: {'NO LIMIT' if n is None else f'at most {n} at once'}")
        out = self.outputs(self.limits_stack)
        if not out:
            print("breaker: NOT INSTALLED")
            return
        print(f"breaker: {'TRIPPED' if self.stopped_roles(out['StopPolicyArn']) else 'ready'}")

    # Pipeline ---------------------------------------------------------------------------
    @property
    def pipeline_stack(self) -> str:
        return f"{self.t.slug}-pipeline"

    def pipeline(self) -> None:
        self.deploy(
            self.pipeline_stack, pipeline_template(self.t, sorted(self.functions().values()))
        )

    def org_policy(self, profile: str) -> None:
        """A service control policy on the account, from the organization's management
        account. It binds the member account's administrators too."""
        import boto3

        org = boto3.Session(profile_name=profile).client("organizations")
        name, kind = f"{self.t.slug}-guardrail", "SERVICE_CONTROL_POLICY"
        content = json.dumps(org_policy(self.t), separators=(",", ":"))
        [root] = org.list_roots()["Roots"]
        if not any(p["Type"] == kind for p in root["PolicyTypes"]):
            org.enable_policy_type(RootId=root["Id"], PolicyType=kind)
            print("turned on service control policies")
            time.sleep(15)
        pages = org.get_paginator("list_policies").paginate(Filter=kind)
        found = [p["Id"] for page in pages for p in page["Policies"] if p["Name"] == name]
        if found:
            org.update_policy(PolicyId=found[0], Content=content)
        else:
            made = org.create_policy(
                Name=name,
                Type=kind,
                Content=content,
                Description="Only the services and regions Corvo uses (infra/guard.py)",
            )
            found = [made["Policy"]["PolicySummary"]["Id"]]
        try:
            org.attach_policy(PolicyId=found[0], TargetId=self.t.account)
        except org.exceptions.DuplicatePolicyAttachmentException:
            pass
        print(f"{name} is on the {self.t.key} account")


# -- GitHub ------------------------------------------------------------------------------

RULESET = {
    "name": "main",
    "target": "branch",
    "enforcement": "active",
    "conditions": {"ref_name": {"include": ["~DEFAULT_BRANCH"], "exclude": []}},
    "rules": [
        {"type": "deletion"},
        {"type": "non_fast_forward"},
        {
            "type": "pull_request",
            "parameters": {
                "required_approving_review_count": 0,
                "dismiss_stale_reviews_on_push": False,
                "require_code_owner_review": False,
                "require_last_push_approval": False,
                "required_review_thread_resolution": False,
            },
        },
        {
            "type": "required_status_checks",
            "parameters": {
                "strict_required_status_checks_policy": False,
                "required_status_checks": [{"context": "test"}, {"context": "image"}],
            },
        },
    ],
}


def gh(*args: str, body: Any = None, text: str | None = None) -> str:
    given = json.dumps(body) if body is not None else text
    extra = ["--input", "-"] if body is not None else []
    r = subprocess.run(["gh", *args, *extra], input=given, capture_output=True, text=True)
    if r.returncode:
        raise SystemExit(f"gh {' '.join(args[:4])} failed: {r.stderr.strip()}")
    return r.stdout


def github(admin: Admin) -> None:
    """The protected environment, its settings, and the rule on main. Deploys turn on last."""
    out = admin.outputs(admin.pipeline_stack)
    if not out:
        raise SystemExit("run `infra/guard.py pipeline` first")
    env = f"repos/{REPO}/environments/{ENVIRONMENT}"
    protection = {
        "reviewers": [{"type": "User", "id": OWNER_ID}],
        "prevent_self_review": False,  # there is one owner, who also merges
        "deployment_branch_policy": {
            "protected_branches": False,
            "custom_branch_policies": True,
        },
    }
    gh("api", "-X", "PUT", env, body=protection)
    branches = json.loads(gh("api", f"{env}/deployment-branch-policies"))["branch_policies"]
    if "main" not in [b["name"] for b in branches]:
        gh("api", "-X", "POST", f"{env}/deployment-branch-policies", body={"name": "main"})
    # Read back: a deploy without a reviewer must never be switched on.
    rules = json.loads(gh("api", env)).get("protection_rules", [])
    reviewers = [
        r["reviewer"]["id"]
        for rule in rules
        if rule["type"] == "required_reviewers"
        for r in rule["reviewers"]
    ]
    if reviewers != [OWNER_ID]:
        raise SystemExit("GitHub did not keep the required reviewer; deploys stay off")
    # Environment secrets, because this repo and its logs are public (account id, names).
    where = ("--repo", REPO, "--env", ENVIRONMENT)
    gh("secret", "set", "AWS_ROLE_ARN", *where, text=out["RoleArn"])
    gh("secret", "set", "LAMBDA_FUNCTIONS", *where, text=" ".join(admin.functions().values()))
    gh("variable", "set", "AWS_REGION", *where, "--body", admin.t.region)
    gh("variable", "set", "ECR_REPOSITORY", *where, "--body", out["Repository"])
    gh("variable", "set", "SITE_URL", *where, "--body", f"https://{admin.t.domain_name}")
    have = [r["name"] for r in json.loads(gh("api", f"repos/{REPO}/rulesets"))]
    if RULESET["name"] not in have:
        gh("api", "-X", "POST", f"repos/{REPO}/rulesets", body=RULESET)
    gh("variable", "set", "DEPLOY_ENABLED", "--repo", REPO, "--body", "true")
    print(
        "Deploys are on: each merge to main now waits for your approval.\n"
        "One setting has no API. Untick 'Allow administrators to bypass configured protection "
        f"rules' at\n  https://github.com/{REPO}/settings/environments"
    )


def confirm(question: str) -> None:
    if os.environ.get("CORVO_YES") != "1" and input(f"{question} [y/N] ").lower() not in (
        "y",
        "yes",
    ):
        raise SystemExit("Nothing changed.")


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    commands = ["limits", "status", "trip", "reset", "org-policy", "pipeline", "github"]
    ap.add_argument("command", choices=commands)
    ap.add_argument("target", nargs="?", help="default: the targets file's default")
    ap.add_argument("--management-profile", help="org-policy: the management account's profile")
    args = ap.parse_args(argv)
    t = targets.load(args.target)
    if args.command == "org-policy" and not args.management_profile:
        ap.error("org-policy needs --management-profile")
    admin = Admin(t)
    if args.command != "status":
        what = {"trip": "This stops Corvo, heycorvo.com included. "}.get(args.command, "")
        confirm(f"{what}Run '{args.command}' on target {t.key!r}?")
    if args.command == "org-policy":
        admin.org_policy(args.management_profile)
    elif args.command == "github":
        github(admin)
    elif args.command == "limits":
        if not admin.limits():
            raise SystemExit(1)
    else:
        getattr(admin, args.command)()


if __name__ == "__main__":
    main()
