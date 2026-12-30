"""infra/release.py: what the approved GitHub job does to the functions."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

PATH = Path(__file__).resolve().parent.parent / "infra" / "release.py"
OLD = "123456789012.dkr.ecr.us-east-2.amazonaws.com/cdk-assets@sha256:old"


@pytest.fixture()
def rel(monkeypatch):
    spec = importlib.util.spec_from_file_location("infra_release", PATH)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    env = {
        "AWS_ROLE_ARN": "arn:aws:iam::123456789012:role/corvo-github-deploy",
        "AWS_REGION": "us-east-2",
        "ECR_REPOSITORY": "corvo-app",
        "LAMBDA_FUNCTIONS": "Corvo-Web1 Corvo-Worker2",
        "SITE_URL": "https://heycorvo.com",
    }
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    mod.live = {"Corvo-Web1": OLD, "Corvo-Worker2": OLD}
    mod.tags, mod.admin, mod.refuse = {"earlier": "sha256:earlier"}, "yes", None
    mod.site_down_for = None  # an image that breaks the site

    def run(*cmd, text=None):
        if cmd[:2] == ("docker", "push"):
            mod.tags[cmd[2].rsplit(":", 1)[1]] = "sha256:new"
        if cmd[0] != "aws":
            return ""
        arg = dict(zip(cmd, cmd[1:], strict=False))
        fn = arg.get("--function-name")
        if cmd[2] == "describe-images":
            tag = arg["--image-ids"].removeprefix("imageTag=")
            if tag not in mod.tags:
                raise mod.Failed("aws ecr describe-images: ImageNotFoundException")
            return json.dumps(mod.tags[tag])
        if cmd[2] == "get-function-configuration":
            return json.dumps(mod.admin)
        if cmd[2] == "get-function":
            return json.dumps(mod.live[fn])
        if cmd[2] == "update-function-code":
            if fn == mod.refuse and arg["--image-uri"] != OLD:
                raise mod.Failed("AccessDenied")
            mod.live[fn] = arg["--image-uri"]
            return json.dumps("InProgress")
        return ""

    def check_site(**kw):
        if mod.site_down_for and mod.live["Corvo-Web1"].endswith(mod.site_down_for):
            raise mod.Failed("https://heycorvo.com/: status 502")

    monkeypatch.setattr(mod, "run", run)
    monkeypatch.setattr(mod, "check_site", check_site)
    return mod


def test_a_deploy_puts_the_same_image_on_every_function(rel):
    rel.main(["deploy", "abc", "corvo-lambda:candidate"])
    assert set(rel.live.values()) == {
        "123456789012.dkr.ecr.us-east-2.amazonaws.com/corvo-app@sha256:new"
    }


@pytest.mark.parametrize("problem", [{"site_down_for": "new"}, {"refuse": "Corvo-Worker2"}])
def test_a_failed_deploy_puts_every_function_back(rel, problem):
    for k, v in problem.items():
        setattr(rel, k, v)
    with pytest.raises(rel.Failed, match="previous version is back"):
        rel.main(["deploy", "abc", "corvo-lambda:candidate"])
    assert set(rel.live.values()) == {OLD}


def test_a_rollback_needs_an_image_that_was_deployed(rel):
    rel.main(["rollback", "earlier"])
    assert all(uri.endswith("@sha256:earlier") for uri in rel.live.values())
    with pytest.raises(rel.Failed, match="no image never"):
        rel.main(["rollback", "never"])


def test_nothing_changes_without_the_admin_address_on_the_functions(rel):
    rel.admin = None
    with pytest.raises(rel.Failed, match="CORVO_ADMIN_EMAIL"):
        rel.main(["deploy", "abc", "corvo-lambda:candidate"])
    assert set(rel.live.values()) == {OLD}
