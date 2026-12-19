"""infra/targets.py: one setting per AWS account, IAM documents rendered from templates."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

INFRA = Path(__file__).resolve().parent.parent / "infra"
OLD = "111111111111"  # infra/targets.example.json's placeholders
NEW = "123456789012"
EXAMPLE = INFRA / "targets.example.json"  # the real targets.local.json is gitignored


def _targets():
    spec = importlib.util.spec_from_file_location("infra_targets", INFRA / "targets.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod  # dataclasses look their module up there
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture()
def targets_file(tmp_path):
    data = json.loads(EXAMPLE.read_text())
    data["targets"]["corvo"]["account"] = NEW
    path = tmp_path / "targets.local.json"
    path.write_text(json.dumps(data))
    return path


def test_old_account_keeps_its_names():
    t = _targets().load("comenius", EXAMPLE)
    assert (t.account, t.name, t.legacy_names) == (OLD, "Comenius", True)
    assert t.data_bucket == f"comenius-data-{OLD}-us-east-2"
    assert t.secret_name == "comenius/api-keys"
    assert (t.qualifier, t.toolkit_stack, t.deploy_profile) == (
        "comenius",
        "CDKToolkit-comenius",
        "comenius-deploy",
    )
    assert t.operator_role is None and t.operator_profile == "old-account"


def test_a_target_needs_its_account_id(tmp_path):
    data = json.loads(EXAMPLE.read_text())
    data["targets"]["corvo"]["account"] = None
    path = tmp_path / "targets.local.json"
    path.write_text(json.dumps(data))
    with pytest.raises(SystemExit, match="account id"):
        _targets().load("corvo", path)


def test_new_account_names(targets_file):
    t = _targets().load("corvo", targets_file)
    assert t.data_bucket == f"corvo-data-{NEW}-us-east-2"
    assert (t.secret_name, t.boundary_policy, t.qualifier) == (
        "corvo/api-keys",
        "CorvoBoundary",
        "corvo",
    )
    assert (t.deploy_profile, t.operator_role, t.operator_profile) == (
        "corvo-deploy",
        "corvo-operator",
        "corvo-operator",
    )
    assert t.feed_buckets == [f"comenius-{OLD}-us-east-2-an"]


@pytest.mark.parametrize("key", ["comenius", "corvo"])
def test_iam_documents_render(key, targets_file, tmp_path):
    t = _targets().load(key, targets_file)
    paths = t.render_iam(tmp_path / "out") + t.render_budget(tmp_path / "out")
    for path in paths:
        text = path.read_text()
        assert "${" not in text and "@BUCKET_ARNS" not in text, path.name
        json.loads(text)
    boundary = t.iam_policy("boundary-policy")
    buckets = boundary["Statement"][0]["Resource"]
    assert f"arn:aws:s3:::{t.data_bucket}/*" in buckets
    assert f"arn:aws:s3:::comenius-{OLD}-us-east-2-an/*" in buckets
    if key == "corvo":
        # Nothing but the old feed bucket refers to the old account.
        for path in paths:
            text = path.read_text().replace(f"comenius-{OLD}-us-east-2-an", "")
            assert OLD not in text and "Comenius" not in text, path.name


@pytest.mark.parametrize("key,keeps", [("comenius", True), ("corvo", False)])
def test_cognito_actions_only_where_a_user_pool_is_left(key, keeps, targets_file):
    t = _targets().load(key, targets_file)
    cfn = json.dumps(t.iam_policy("cfn-execution-policy"))
    assert ("cognito-idp:DeleteUserPool" in cfn) is keeps
    assert ("cognito-idp:CreateUserPool" in cfn) is keeps
    for name in (
        "operator-policy",
        "deployer-policy",
        "boundary-policy",
        "cfn-execution-site-policy",
    ):
        assert "cognito-idp" not in json.dumps(t.iam_policy(name)), name


def test_trust_policies(targets_file):
    tg = _targets()
    old = tg.load("comenius", targets_file).trust_policy()["Statement"][0]
    assert old["Principal"] == {"AWS": f"arn:aws:iam::{OLD}:user/admin"}
    new = tg.load("corvo", targets_file).trust_policy()["Statement"][0]
    assert new["Principal"] == {"AWS": f"arn:aws:iam::{NEW}:root"}
    assert new["Condition"]["ArnLike"]["aws:PrincipalArn"].endswith("AWSReservedSSO_CorvoAdmin_*")


def test_cross_account_feed_statement(targets_file):
    stmts = _targets().load("corvo", targets_file).feed_statements()
    (bucket, stmt), *rest = stmts.items()
    assert not rest and bucket == f"comenius-{OLD}-us-east-2-an"
    assert stmt["Principal"] == {"AWS": f"arn:aws:iam::{NEW}:root"}
    assert stmt["Resource"].startswith(f"arn:aws:s3:::{bucket}/00000000-")
    assert stmt["Action"] == ["s3:PutObject", "s3:GetObject"]
    assert stmt["Condition"]["ArnLike"]["aws:PrincipalArn"] == (
        f"arn:aws:iam::{NEW}:role/Corvo-WorkerServiceRole*"
    )


def test_budget_stop_policy(targets_file, tmp_path):
    t = _targets().load("corvo", targets_file)
    t.render_budget(tmp_path)
    stop = json.loads((tmp_path / "budget-stop-policy.json").read_text())["Statement"][0]
    assert stop["Effect"] == "Deny"
    assert {"lambda:InvokeFunction", "polly:SynthesizeSpeech"} <= set(stop["Action"])
    attach = json.loads((tmp_path / "budget-actions-policy.json").read_text())["Statement"][0]
    assert attach["Resource"] == f"arn:aws:iam::{NEW}:role/Corvo-*"
    assert attach["Condition"]["ArnEquals"]["iam:PolicyARN"].endswith(":policy/CorvoBudgetStop")


def test_the_image_bundles_exactly_the_targets_courses(tmp_path):
    """courses/ is gitignored, so the CDK app checks what an image would bundle against
    the targets file's bundled_courses: a fresh worktree (none) or a stray folder fails the
    synth; corvo's local copies of app-made courses don't count (the Dockerfile drops them)."""
    mod = _targets()
    target = mod.load("corvo", EXAMPLE)
    assert target.bundled_courses == ()  # every course lives in storage (alex-es moved)
    assert mod.load("comenius", EXAMPLE).bundled_courses is None  # not checked

    assert mod.check_bundle(target, tmp_path) == []  # a fresh worktree: nothing to bundle
    courses = tmp_path / "courses"
    courses.mkdir()
    assert mod.check_bundle(target, tmp_path) == []
    (courses / "sasmith-ja").mkdir()
    (courses / "sasmith-ja" / "course.toml").write_text(
        "# corvo: fetched from s3://b/data (sha256 " + "0" * 64 + ')\nlang = "ja"\n'
    )
    assert mod.check_bundle(target, tmp_path) == []  # corvo's fetched copy doesn't count
    (courses / "alex-es").mkdir()
    (courses / "alex-es" / "course.toml").write_text('lang = "es"\n')
    with pytest.raises(SystemExit, match="alex-es/course.toml would be bundled"):
        mod.check_bundle(target, tmp_path)  # e.g. the archived folder put back by hand
    # A target that does list one still needs it.
    listing = __import__("dataclasses").replace(target, bundled_courses=("alex-es",))
    assert mod.check_bundle(listing, tmp_path) == ["alex-es"]
    (courses / "alex-es" / "course.toml").unlink()
    with pytest.raises(SystemExit, match="alex-es/course.toml is missing"):
        mod.check_bundle(listing, tmp_path)
    # The Dockerfile drops fetched copies by the same first line corvo writes.
    from corvo.config import _fetched_text

    assert _fetched_text("s3://b/data", b'lang = "ja"\n', None).startswith(mod.FETCHED_MARK)
    assert mod.FETCHED_MARK in (INFRA / "Dockerfile").read_text()
