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


@pytest.mark.parametrize("prefix", ["Worker", "Dispatcher", "Web"])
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


def _bucket(t: dict) -> tuple[str, dict]:
    [(lid, b)] = list(_resources(t, "AWS::S3::Bucket").items())
    return lid, b["Properties"]


def test_raw_recordings_expire_after_90_days_and_the_page_may_put_them(template):
    """recordings.py: raw audio under data/recordings-raw/ (the storage root is data/),
    uploaded by the page with a signed PUT the Web function makes."""
    from corvo.recordings import RAW_DAYS, RAW_PREFIX

    lid, bucket = _bucket(template)
    rules = {r["Id"]: r for r in bucket["LifecycleConfiguration"]["Rules"]}
    raw = rules["RecordingsRawAudio90Days"]
    assert raw["Status"] == "Enabled" and raw["ExpirationInDays"] == RAW_DAYS == 90
    assert raw["Prefix"] == f"data/{RAW_PREFIX}/"
    cors = bucket["CorsConfiguration"]["CorsRules"]
    put = [c for c in cors if "PUT" in c["AllowedMethods"]]
    assert put and "content-type" in put[0]["AllowedHeaders"]
    # The signer (Web) may PutObject on the bucket's objects; the worker reads and deletes.
    objects = {"Fn::Join": ["", [{"Fn::GetAtt": [lid, "Arn"]}, "/*"]]}
    for prefix, needed in (
        ("Web", {"s3:PutObject"}),
        ("Worker", {"s3:GetObject*", "s3:PutObject"}),
    ):
        _, fn = _function(template, prefix)
        acts = _actions_on(template, {"Ref": fn["Role"]["Fn::GetAtt"][0]}, objects)
        assert needed <= acts, (prefix, acts)


@pytest.fixture(scope="module")
def site_template():
    sys.path.insert(0, str(INFRA))
    try:
        import targets
        from stack import CorvoStack, Site
    finally:
        sys.path.remove(str(INFRA))
    target = targets.load("corvo")
    app = cdk.App(context={"aws:cdk:disable-asset-staging": True})
    stack = CorvoStack(
        app,
        target.name,
        data_bucket=target.data_bucket,
        secret_name=target.secret_name,
        legacy_names=target.legacy_names,
        alert_email="alerts@example.com",
        site=Site(domain="heycorvo.com", zone_id="Z1", certificate_arn=target.certificate_arn),
        env=cdk.Environment(account=target.account, region=target.region),
    )
    return assertions.Template.from_stack(stack).to_json()


def test_the_worker_may_mail_recording_reports_from_recordings_at(site_template):
    t = site_template
    _, fn = _function(t, "Worker")
    env = fn["Environment"]["Variables"]
    assert env["CORVO_MAIL_FROM"] == "login@heycorvo.com"  # report_mailer derives the domain
    assert (
        "CORVO_MAIL_CONFIGURATION_SET" in env and env["CORVO_PUBLIC_URL"] == "https://heycorvo.com"
    )
    role = {"Ref": fn["Role"]["Fn::GetAtt"][0]}
    found = []
    for p in _resources(t, "AWS::IAM::Policy").values():
        if role not in p["Properties"].get("Roles", []):
            continue
        for s in p["Properties"]["PolicyDocument"]["Statement"]:
            if s.get("Action") == "ses:SendEmail":
                found.append(s["Condition"]["StringEquals"]["ses:FromAddress"])
    assert found == ["recordings@heycorvo.com"]
    _, bucket = _bucket(t)
    put = [c for c in bucket["CorsConfiguration"]["CorsRules"] if "PUT" in c["AllowedMethods"]]
    assert put[0]["AllowedOrigins"] == ["https://heycorvo.com"]


def test_the_worker_writes_no_bucket_but_the_stacks_own(template):
    """Feed mirrors to other buckets were retired (docs/DOMAIN.md, 2026-12-19): no S3 grant
    on the worker names a bucket by literal ARN, only the stack's bucket by reference."""
    _, fn = _function(template, "Worker")
    role = {"Ref": fn["Role"]["Fn::GetAtt"][0]}
    literal = []
    for p in _resources(template, "AWS::IAM::Policy").values():
        if role not in p["Properties"].get("Roles", []):
            continue
        for s in p["Properties"]["PolicyDocument"]["Statement"]:
            res = s.get("Resource")
            for r in res if isinstance(res, list) else [res]:
                if isinstance(r, str) and r.startswith("arn:aws:s3:::"):
                    literal.append(r)
    assert literal == []
    assert not any("MIRROR" in k for k in fn["Environment"]["Variables"])


@pytest.mark.parametrize("which", ["template", "site_template"])
def test_learner_data_outlives_the_stack(which, request):
    """Deleting or replacing the stack must not take learner data with it: the data
    bucket (lessons, state, feeds) and the accounts table are retained, and the table
    keeps point-in-time recovery (accounts, invites, caps)."""
    t = request.getfixturevalue(which)
    [bucket] = _resources(t, "AWS::S3::Bucket").values()
    assert bucket["DeletionPolicy"] == "Retain" and bucket["UpdateReplacePolicy"] == "Retain"
    [table] = _resources(t, "AWS::DynamoDB::Table").values()
    assert table["DeletionPolicy"] == "Retain" and table["UpdateReplacePolicy"] == "Retain"
    pitr = table["Properties"]["PointInTimeRecoverySpecification"]
    assert pitr["PointInTimeRecoveryEnabled"] is True


def test_with_a_site_nothing_in_the_bucket_is_public(site_template):
    """With the site, feeds are read through CloudFront only: every public-access block
    is on (without one, the feed-only stack opens feeds/* by bucket policy)."""
    _, bucket = _bucket(site_template)
    block = bucket["PublicAccessBlockConfiguration"]
    assert block == {
        "BlockPublicAcls": True,
        "BlockPublicPolicy": True,
        "IgnorePublicAcls": True,
        "RestrictPublicBuckets": True,
    }
