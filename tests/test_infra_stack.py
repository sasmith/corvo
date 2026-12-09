"""infra/stack.py, synthesized: wiring between the Lambdas and the stack's resources.

Unit tests set every CORVO_* variable themselves, so a function missing a variable or an
IAM grant ships green and fails only in production (es-0030: the worker queued its
per-lesson extras with no CORVO_QUEUE_URL). These read the synthesized template instead.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

cdk = pytest.importorskip("aws_cdk")
from aws_cdk import assertions  # noqa: E402

INFRA = Path(__file__).resolve().parent.parent / "infra"


@pytest.fixture(scope="module")
def template():
    sys.path.insert(0, str(INFRA))
    try:
        import targets
        from stack import CorvoStack
    finally:
        sys.path.remove(str(INFRA))
    target = targets.load("corvo")
    # No asset staging: the image's directory is hashed (.dockerignore applies), not copied.
    app = cdk.App(context={"aws:cdk:disable-asset-staging": True})
    stack = CorvoStack(
        app,
        target.name,
        data_bucket=target.data_bucket,
        secret_name=target.secret_name,
        legacy_names=target.legacy_names,
        alert_email="alerts@example.com",
        env=cdk.Environment(account=target.account, region=target.region),
    )
    return assertions.Template.from_stack(stack).to_json()


def _resources(t: dict, kind: str) -> dict[str, dict]:
    return {k: v for k, v in t["Resources"].items() if v["Type"] == kind}


def _function(t: dict, prefix: str) -> tuple[str, dict]:
    [(lid, fn)] = [
        (k, v) for k, v in _resources(t, "AWS::Lambda::Function").items() if k.startswith(prefix)
    ]
    return lid, fn["Properties"]


def _queue(t: dict) -> str:
    [lid] = [
        k
        for k, v in _resources(t, "AWS::SQS::Queue").items()
        if v["Properties"].get("FifoQueue") and "RedrivePolicy" in v["Properties"]
    ]
    return lid  # the lesson queue (the other FIFO queue is its dead-letter queue)


def _actions_on(t: dict, role_ref: dict, resource: object) -> set[str]:
    """Every IAM action the role gets on `resource` from the stack's policies."""
    found: set[str] = set()
    for p in _resources(t, "AWS::IAM::Policy").values():
        props = p["Properties"]
        if role_ref not in props.get("Roles", []):
            continue
        for s in props["PolicyDocument"]["Statement"]:
            res = s.get("Resource")
            res = res if isinstance(res, list) else [res]
            if s.get("Effect") == "Allow" and resource in res:
                acts = s["Action"]
                found |= set([acts] if isinstance(acts, str) else acts)
    return found


@pytest.mark.parametrize("prefix", ["Worker", "Dispatcher"])
def test_functions_that_queue_runs_have_the_queue_url_and_may_send(template, prefix):
    queue = _queue(template)
    _, fn = _function(template, prefix)
    env = fn["Environment"]["Variables"]
    assert env.get("CORVO_QUEUE_URL") == {"Ref": queue}
    role = fn["Role"]["Fn::GetAtt"][0]
    actions = _actions_on(template, {"Ref": role}, {"Fn::GetAtt": [queue, "Arn"]})
    assert "sqs:SendMessage" in actions


def test_the_worker_still_consumes_the_queue(template):
    queue = _queue(template)
    lid, _ = _function(template, "Worker")
    [mapping] = [
        m["Properties"]
        for m in _resources(template, "AWS::Lambda::EventSourceMapping").values()
        if m["Properties"]["FunctionName"] == {"Ref": lid}
    ]
    assert mapping["EventSourceArn"] == {"Fn::GetAtt": [queue, "Arn"]}
