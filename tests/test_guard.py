"""infra/guard.py and infra/guard/breaker.py: the spending limits a deploy can't change."""

from __future__ import annotations

import fnmatch
import importlib.util
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

INFRA = Path(__file__).resolve().parent.parent / "infra"
NOW = datetime(2027, 1, 5, 12, 2, tzinfo=UTC)


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def guard():
    return _load("infra_guard", INFRA / "guard.py")


@pytest.fixture(scope="module")
def target(guard):
    return guard.targets.load("corvo")


class Pages:
    def __init__(self, *pages):
        self.pages = pages

    def paginate(self, **kw):
        return list(self.pages)


class Aws:
    """The calls the breaker makes, over a small account."""

    def __init__(self):
        self.since = "0"
        self.points = {}  # metric -> [(when, value)]
        self.concurrency = {"Corvo-Web1": 10, "Corvo-New2": None, "other": 5}
        self.roles = ["Corvo-WebRole", "Corvo-NewRole", "corvo-limits-breaker", "admin"]
        self.attached, self.mails, self.broken = [], [], set()

    def client(self, name, region_name=None):
        return self

    def get_paginator(self, op):
        if op == "list_functions":
            return Pages({"Functions": [{"FunctionName": f} for f in self.concurrency]})
        if op == "list_roles":
            return Pages({"Roles": [{"RoleName": r} for r in self.roles]})
        assert op == "get_metric_data"
        aws = self

        class Metrics:
            def paginate(self, MetricDataQueries, StartTime, EndTime):
                metric = MetricDataQueries[0]["MetricStat"]["Metric"]["MetricName"]
                got = [p for p in aws.points.get(metric, []) if StartTime <= p[0] < EndTime]
                times, values = [p[0] for p in got], [p[1] for p in got]
                return [{"MetricDataResults": [{"Timestamps": times, "Values": values}]}]

        return Metrics()

    def get_parameter(self, Name):
        return {"Parameter": {"Value": self.since}}

    def get_function_concurrency(self, FunctionName):
        n = self.concurrency[FunctionName]
        return {} if n is None else {"ReservedConcurrentExecutions": n}

    def put_function_concurrency(self, FunctionName, ReservedConcurrentExecutions):
        if FunctionName in self.broken:
            raise RuntimeError("throttled")
        self.concurrency[FunctionName] = ReservedConcurrentExecutions

    def attach_role_policy(self, RoleName, PolicyArn):
        self.attached.append(RoleName)

    def publish(self, TopicArn, Subject, Message):
        self.mails.append(Message)


@pytest.fixture()
def breaker(guard, target, monkeypatch):
    mod = _load("corvo_breaker", INFRA / "guard" / "breaker.py")
    template = guard.limits_template(target)["Resources"]["Breaker"]["Properties"]
    for k, v in template["Environment"]["Variables"].items():
        monkeypatch.setenv(k, v if isinstance(v, str) else f"arn:{v['Ref']}")
    aws = Aws()
    monkeypatch.setattr(mod.boto3, "client", aws.client)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW

    monkeypatch.setattr(mod, "datetime", Clock)
    return mod, aws


def test_normal_use_does_not_trip(breaker):
    mod, aws = breaker
    aws.points = {
        "RequestCharacters": [(NOW - timedelta(minutes=10), 5000)],
        "Duration": [(NOW - timedelta(minutes=10), 200_000)],
    }
    assert mod.handler({}, None) == {"tripped": False, "reasons": []}
    assert aws.concurrency["Corvo-Web1"] == 10 and not aws.attached and not aws.mails


@pytest.mark.parametrize(
    "points",
    [
        {"RequestCharacters": [(NOW - timedelta(minutes=9), 100_001)]},  # an hour's limit
        {"RequestCharacters": [(NOW - timedelta(hours=h), 90_000) for h in (3, 9, 15)]},  # a day's
        {"Duration": [(NOW - timedelta(minutes=9), 7 * 3_600_000)]},
        {"IncomingBytes": [(NOW - timedelta(minutes=9), 2e9)]},
        {"Send": [(NOW - timedelta(minutes=9), 151)]},
    ],
)
def test_too_much_use_stops_everything_corvo_and_nothing_else(breaker, points):
    mod, aws = breaker
    aws.points = points
    assert mod.handler({}, None)["tripped"]
    assert aws.concurrency == {"Corvo-Web1": 0, "Corvo-New2": 0, "other": 5}
    assert aws.attached == ["Corvo-WebRole", "Corvo-NewRole"]
    assert len(aws.mails) == 1
    mod.handler({}, None)  # five minutes later, still over: stays stopped, no second mail
    assert len(aws.mails) == 1


def test_use_before_a_reset_does_not_trip_it_again(breaker):
    mod, aws = breaker
    aws.points = {"RequestCharacters": [(NOW - timedelta(minutes=7), 500_000)]}
    aws.since = str(int((NOW - timedelta(minutes=5)).timestamp()))
    assert not mod.handler({}, None)["tripped"]
    aws.points["RequestCharacters"].append((NOW - timedelta(minutes=2), 200_000))
    assert mod.handler({}, None)["tripped"]


def test_the_budget_and_a_person_can_trip_it(breaker):
    mod, aws = breaker
    assert mod.handler({"Records": [{"Sns": {}}]}, None)["tripped"]
    assert "AWS budget" in aws.mails[0]
    assert mod.handler({"trip": "drill"}, None)["tripped"]


def test_one_failure_does_not_save_the_rest_and_is_reported(breaker):
    mod, aws = breaker
    aws.broken = {"Corvo-Web1"}
    with pytest.raises(RuntimeError, match="throttled"):
        mod.handler({"trip": "drill"}, None)
    assert aws.concurrency["Corvo-New2"] == 0 and len(aws.attached) == 2
    assert "COULD NOT STOP Corvo-Web1" in aws.mails[0]


# -- what each side may touch ------------------------------------------------------------


def _allowed(doc, action, resource) -> bool:
    for s in doc["Statement"]:
        actions = s["Action"] if isinstance(s["Action"], list) else [s["Action"]]
        res = s["Resource"] if isinstance(s["Resource"], list) else [s["Resource"]]
        if s["Effect"] == "Allow" and any(fnmatch.fnmatchcase(action, a) for a in actions):
            if any(isinstance(r, str) and fnmatch.fnmatchcase(resource, r) for r in res):
                return True
    return False


def test_corvos_own_permissions_cannot_touch_the_limits(target):
    acct, region = target.account, target.region
    breaker = f"arn:aws:lambda:{region}:{acct}:function:corvo-limits-breaker"
    things = {
        "lambda:UpdateFunctionCode": breaker,
        "iam:DeleteRolePolicy": f"arn:aws:iam::{acct}:role/corvo-limits-breaker",
        "ssm:PutParameter": f"arn:aws:ssm:{region}:{acct}:parameter/corvo-limits/since",
        "sns:DeleteTopic": f"arn:aws:sns:{region}:{acct}:corvo-limits-trip",
        "sns:Publish": f"arn:aws:sns:{region}:{acct}:corvo-limits-trip",
    }
    for template in ("cfn-execution-policy", "cfn-execution-site-policy", "boundary-policy"):
        for action, arn in things.items():
            assert not _allowed(target.iam_policy(template), action, arn), (template, action)


def test_the_github_role_only_replaces_code_and_only_after_the_approval(guard, target):
    res = guard.pipeline_template(target, ["Corvo-Web1", "Corvo-Worker2"])["Resources"]
    role = res["DeployRole"]["Properties"]
    [trust] = role["AssumeRolePolicyDocument"]["Statement"]
    assert trust["Condition"] == {
        "StringEquals": {
            "token.actions.githubusercontent.com:aud": "sts.amazonaws.com",
            "token.actions.githubusercontent.com:sub": (
                "repo:sasmith@2469501/corvo@1423990658:environment:production"
            ),
        }
    }
    [policy] = role["Policies"]
    statements = policy["PolicyDocument"]["Statement"]
    listed = [s["Action"] if isinstance(s["Action"], list) else [s["Action"]] for s in statements]
    assert {a for actions in listed for a in actions if not a.startswith("ecr:")} == {
        "lambda:GetFunction",
        "lambda:GetFunctionConfiguration",
        "lambda:UpdateFunctionCode",
    }
    [code] = [s for s in statements if s["Sid"] == "ReplaceFunctionCode"]
    assert [r.rsplit(":", 1)[1] for r in code["Resource"]] == ["Corvo-Web1", "Corvo-Worker2"]
    assert [s["Sid"] for s in statements if s["Resource"] == "*"] == ["SignInToTheRegistry"]


def test_polly_is_kept_to_the_region_the_config_uses(target):
    [voices] = [
        s for s in target.iam_policy("boundary-policy")["Statement"] if s["Sid"] == "Voices"
    ]
    assert voices["Condition"] == {"StringEquals": {"aws:RequestedRegion": "us-east-1"}}
    assert 'polly_region = "us-east-1"' in (INFRA / "corvo.cloud.toml").read_text()


def test_the_org_policy_fits_and_allows_every_service_the_stack_uses(guard, target):
    doc = guard.org_policy(target)
    assert len(json.dumps(doc, separators=(",", ":"))) <= 5120  # AWS's limit
    allowed = set(doc["Statement"][0]["NotAction"])
    used = set()
    for template in guard.targets.IAM_TEMPLATES:
        for s in target.iam_policy(template)["Statement"]:
            actions = s["Action"] if isinstance(s["Action"], list) else [s["Action"]]
            used |= {a.split(":")[0] + ":*" for a in actions}
    assert used <= allowed
    assert {"ec2:*", "bedrock:*", "sagemaker:*"}.isdisjoint(allowed)
    assert doc["Statement"][1]["Condition"]["StringNotEquals"]["aws:RequestedRegion"] == [
        "us-east-1",
        "us-east-2",
    ]


def test_every_function_of_the_stack_has_a_limit(guard):
    pytest.importorskip("aws_cdk")
    text = (INFRA / "stack.py").read_text()
    import re

    names = re.findall(r'DockerImageFunction\(\s*self,\s*"(\w+)"', text)
    assert set(names) == set(guard.settings()["concurrency"]) and len(names) == 6
    assert f"max_concurrency={guard.settings()['concurrency']['Worker']}" in text


# -- the admin's commands ----------------------------------------------------------------


class Account:
    """The calls Admin makes for limits and reset, recorded in order."""

    def __init__(self, account, quota=1000, tripped=True):
        self.account, self.quota, self.calls = account, quota, []
        self.stopped = ["Corvo-WebRole"] if tripped else []
        self.limits = {}

    class exceptions:  # noqa: N801 (boto3's name)
        class NoSuchEntityException(Exception):
            pass

    def client(self, name):
        return self

    def get_caller_identity(self):
        return {"Account": self.account}

    def describe_stacks(self, StackName):
        outputs = {"StopPolicyArn": "arn:stop", "TripTopicArn": "t", "BreakerName": "b"}
        pairs = [{"OutputKey": k, "OutputValue": v} for k, v in outputs.items()]
        return {"Stacks": [{"Outputs": pairs}]}

    def get_paginator(self, op):
        if op == "list_stack_resources":
            kinds = {"WebC0FFEE12": "Corvo-Web1", "WorkerC0FFEE12": "Corvo-Worker2"}
            rows = [
                {
                    "ResourceType": "AWS::Lambda::Function",
                    "LogicalResourceId": k,
                    "PhysicalResourceId": v,
                }
                for k, v in kinds.items()
            ]
            return Pages({"StackResourceSummaries": rows})
        assert op == "list_entities_for_policy"
        account = self

        class Roles:
            def paginate(self, PolicyArn, EntityFilter):
                if PolicyArn != "arn:stop":
                    raise account.exceptions.NoSuchEntityException
                return [{"PolicyRoles": [{"RoleName": r} for r in account.stopped]}]

        return Roles()

    def get_account_settings(self):
        return {"AccountLimit": {"ConcurrentExecutions": self.quota}}

    def put_parameter(self, **kw):
        self.calls.append("since")

    def detach_role_policy(self, RoleName, PolicyArn):
        self.calls.append(f"detach {RoleName}")
        self.stopped.remove(RoleName)

    def put_function_concurrency(self, FunctionName, ReservedConcurrentExecutions):
        self.calls.append("limit")
        self.limits[FunctionName] = ReservedConcurrentExecutions

    def delete_function_concurrency(self, FunctionName):
        self.limits[FunctionName] = None


def test_reset_starts_corvo_again_with_its_limits(guard, target):
    aws = Account(target.account)
    guard.Admin(target, aws).reset()
    # The time of the reset goes first, or the breaker could trip again in between.
    assert aws.calls == ["since", "detach Corvo-WebRole", "limit", "limit"]
    assert aws.limits == {"Corvo-Web1": 10, "Corvo-Worker2": 2} and not aws.stopped


def test_a_small_quota_blocks_the_limits_but_not_a_reset(guard, target):
    aws = Account(target.account, quota=10)
    with pytest.raises(SystemExit, match="Service Quotas"):
        guard.Admin(target, aws).reserve()
    assert not aws.limits
    guard.Admin(target, aws).reset()
    assert aws.limits == {"Corvo-Web1": None, "Corvo-Worker2": None} and not aws.stopped


def test_limits_leave_a_tripped_breaker_tripped(guard, target, monkeypatch):
    aws = Account(target.account)
    admin = guard.Admin(target, aws)
    monkeypatch.setattr(admin, "deploy", lambda stack, template: admin.outputs(stack))
    monkeypatch.setattr(admin, "hook_budget", lambda topic: True)
    assert admin.limits() and not aws.limits


def test_a_wrong_account_is_refused(guard, target, monkeypatch):
    class Session:
        def client(self, name):
            return self

        def get_caller_identity(self):
            return {"Account": "999999999999"}

    with pytest.raises(SystemExit, match="not for target"):
        guard.Admin(target, Session())
