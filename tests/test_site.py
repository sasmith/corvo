"""The public site (docs/DOMAIN.md): feed copies at an old URL, the origin check behind
CloudFront, and the site's IAM statements."""

from __future__ import annotations

import importlib.util
import json
import re
import sys
from pathlib import Path

import pytest

from corvo import aws_lambda
from corvo.config import FeedConfig
from corvo.feed import feed_xml
from corvo.publish import publish_lessons

INFRA = Path(__file__).resolve().parent.parent / "infra"
OLD_BUCKET = "comenius-111111111111-us-east-2-an"
PREFIX = "00000000-0000-0000-0000-000000000000"
SITE = "https://heycorvo.com"

ENTRIES = [
    {
        "id": "es-0001",
        "title": "Hola",
        "files": {"lesson.mp3": 1000},
        "duration_s": 60,
        "rendered_at": "2026-10-01T06:00:00+00:00",
    },
    {
        "id": "es-0002",
        "title": "Adiós",
        "files": {"lesson.mp3": 2000, "lesson.pdf": 10},
        "duration_s": 90,
        "rendered_at": "2026-10-03T06:00:00+00:00",
    },
]


def _feed(**mirror) -> FeedConfig:
    return FeedConfig(
        title="Corvo: Spanish",
        guid_prefix="comenius",
        bucket="corvo-data-1-us-east-2",
        region="us-east-2",
        prefix=f"feeds/{PREFIX}",
        base_url=f"{SITE}/feeds/{PREFIX}",
        mirrors=[{"bucket": OLD_BUCKET, "region": "us-east-2", "prefix": PREFIX, **mirror}],
    )


class S3:
    def __init__(self):
        self.objects: dict[tuple[str, str], bytes] = {}

    def put_object(self, *, Bucket, Key, Body, ContentType):  # noqa: N803 (boto3's names)
        self.objects[(Bucket, Key)] = Body


def _items(xml: str) -> list[tuple[str, str]]:
    guids = re.findall(r"<guid[^>]*>([^<]+)</guid>", xml)
    urls = re.findall(r'<enclosure url="([^"]+)"', xml)
    return list(zip(guids, urls, strict=True))


def test_feed_xml_announces_a_move_only_when_asked():
    cfg = _feed()
    assert "new-feed-url" not in feed_xml(ENTRIES, cfg, "https://old")
    xml = feed_xml(ENTRIES, cfg, "https://old", f"{SITE}/feeds/{PREFIX}/feed.xml")
    channel = xml.split("<item>")[0]
    assert f"<itunes:new-feed-url>{SITE}/feeds/{PREFIX}/feed.xml</itunes:new-feed-url>" in channel


def test_feed_xml_has_apples_required_channel_tags():
    import xml.etree.ElementTree as ET

    ch = ET.fromstring(feed_xml(ENTRIES, _feed(), "https://x")).find("channel")
    assert ch is not None
    it = "{http://www.itunes.com/dtds/podcast-1.0.dtd}"
    assert ch.findtext(f"{it}explicit") == "false"
    cat = ch.find(f"{it}category")
    assert cat is not None and cat.get("text") == "Education"
    sub = cat.find(f"{it}category")
    assert sub is not None and sub.get("text") == "Language Learning"
    img = ch.find(f"{it}image")
    assert img is not None and img.get("href") == "https://x/artwork.png"
    assert ch.findtext("link") == "https://x/"
    assert all(i.findtext("link") == "https://x/" for i in ch.findall("item"))


def test_artwork_is_apple_sized_rgb():
    import struct

    from corvo.feed import ARTWORK

    head = ARTWORK.read_bytes()[:26]
    w, h, depth, color = struct.unpack(">IIBB", head[16:26])
    assert (w, h, depth, color) == (1400, 1400, 8, 2)  # square, 8-bit RGB, no alpha


@pytest.mark.parametrize("moved", [False, True])
def test_a_mirror_gets_the_same_episodes_with_its_own_files(moved, tmp_path):
    s3 = S3()
    result = publish_lessons([], ENTRIES, _feed(moved=moved), client=s3)
    new_url = f"{SITE}/feeds/{PREFIX}/feed.xml"
    old_url = f"https://{OLD_BUCKET}.s3.us-east-2.amazonaws.com/{PREFIX}/feed.xml"
    assert (result.feed_url, result.mirrors) == (new_url, [old_url])

    new = s3.objects[("corvo-data-1-us-east-2", f"feeds/{PREFIX}/feed.xml")].decode()
    old = s3.objects[(OLD_BUCKET, f"{PREFIX}/feed.xml")].decode()
    # Same GUIDs, so apps that follow the move don't see the episodes as new.
    assert (
        [g for g, _ in _items(new)]
        == [g for g, _ in _items(old)]
        == [
            "comenius-es-0001",
            "comenius-es-0002",
        ]
    )
    assert all(u.startswith(f"{SITE}/feeds/{PREFIX}/") for _, u in _items(new))
    assert all(u.startswith(f"https://{OLD_BUCKET}.s3.") for _, u in _items(old))
    assert "new-feed-url" not in new
    assert (f"<itunes:new-feed-url>{new_url}</itunes:new-feed-url>" in old) is moved


def test_mirrors_are_per_course_settings():
    from corvo.config import PER_COURSE

    assert "mirrors" in PER_COURSE["feed"]


# -- the origin check (aws_lambda._off_site) -------------------------------------------


def _event(method="GET", path="/c/alex-es", query="", headers=None):
    return {
        "rawPath": path,
        "rawQueryString": query,
        "requestContext": {"http": {"method": method, "path": path}},
        "headers": headers or {},
    }


@pytest.fixture()
def site_env(monkeypatch):
    monkeypatch.setenv("CORVO_ORIGIN_SECRET", "s3cret")
    monkeypatch.setenv("CORVO_PUBLIC_URL", SITE)
    monkeypatch.setenv("CORVO_ENFORCE_ORIGIN", "1")


def _check(event):
    headers = {k.lower(): v for k, v in event["headers"].items()}
    method = event["requestContext"]["http"]["method"]
    return aws_lambda._off_site(method, event["rawPath"], event, headers)


def test_origin_check_is_off_until_enforced(site_env, monkeypatch):
    monkeypatch.delenv("CORVO_ENFORCE_ORIGIN")
    assert _check(_event()) is None
    monkeypatch.setenv("CORVO_ENFORCE_ORIGIN", "1")
    monkeypatch.delenv("CORVO_ORIGIN_SECRET")
    assert _check(_event()) is None


def test_requests_through_the_site_pass(site_env):
    assert _check(_event(headers={"X-Corvo-Origin": "s3cret"})) is None
    assert (
        _check(_event("POST", "/courses/alex-es/heard", headers={"x-corvo-origin": "s3cret"}))
        is None
    )


def test_direct_gets_move_to_the_site_and_other_methods_are_refused(site_env):
    out = _check(_event(query="a=1&b=2"))
    assert out["statusCode"] == 308
    assert out["headers"]["location"] == f"{SITE}/c/alex-es?a=1&b=2"
    wrong = _check(_event(headers={"x-corvo-origin": "guess"}))
    assert wrong["statusCode"] == 308
    assert _check(_event("POST", "/courses/alex-es/heard"))["statusCode"] == 403


def test_the_redirect_cannot_leave_the_site(site_env):
    out = _check(_event(path="//evil.example/x"))
    assert out["headers"]["location"].startswith(SITE + "/")


# -- IAM (infra/targets.py, iam/templates) ---------------------------------------------


def _targets():
    spec = importlib.util.spec_from_file_location("infra_targets_site", INFRA / "targets.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _sids(doc):
    return [s.get("Sid", "") for s in doc["Statement"]]


def test_site_statements_only_for_a_target_with_a_domain():
    tg = _targets()
    old, new = tg.load("comenius"), tg.load("corvo")
    for template in tg.IAM_TEMPLATES:
        assert not [s for s in _sids(old.iam_policy(template)) if s.startswith("Site")]
    assert new.domain_name == "heycorvo.com"
    site = new.iam_policy("cfn-execution-site-policy")
    assert {"SiteCertificate", "SiteDnsRecords", "SiteDistribution", "SiteMail"} <= set(_sids(site))
    dns = next(s for s in site["Statement"] if s["Sid"] == "SiteDnsRecords")
    names = dns["Condition"]["ForAllValues:StringLike"]
    assert names["route53:ChangeResourceRecordSetsNormalizedRecordNames"] == [
        "heycorvo.com",
        "*.heycorvo.com",
    ]
    send = next(
        s for s in new.iam_policy("boundary-policy")["Statement"] if s["Sid"] == "SiteSendMail"
    )
    assert send["Condition"] == {"StringLike": {"ses:FromAddress": "*@heycorvo.com"}}
    assert new.env()["EDGE_REGION"] == "us-east-1" and old.env()["EDGE_REGION"] == ""


def test_site_policy_is_scoped_to_the_zone_and_identities():
    t = _targets().load("corvo")
    site = {s["Sid"]: s for s in t.iam_policy("cfn-execution-site-policy")["Statement"]}
    zone = f"arn:aws:route53:::hostedzone/{t.zone_id}"
    assert t.zone_id and site["SiteDnsRecords"]["Resource"] == zone
    assert site["SiteDnsRead"]["Resource"] == zone
    assert site["SiteCertificate"]["Resource"] == (
        f"arn:aws:acm:us-east-1:{t.account}:certificate/*"
    )
    req = site["SiteCertificateRequest"]["Condition"]["ForAllValues:StringLike"]
    assert req["acm:DomainNames"] == ["heycorvo.com", "*.heycorvo.com"]
    ident = f"arn:aws:ses:{t.region}:{t.account}:identity/"
    # Only the domain: per-address identities were for the SES sandbox (none since 2026-11).
    assert [r for r in site["SiteMail"]["Resource"] if r.startswith(ident)] == [
        ident + "heycorvo.com",
    ]
    for s in site.values():  # no wildcard actions
        acts = s["Action"] if isinstance(s["Action"], list) else [s["Action"]]
        assert not [a for a in acts if "*" in a], s["Sid"]


def test_managed_policies_fit_the_size_limit():
    tg = _targets()
    t = tg.load("corvo")
    for template in tg.IAM_TEMPLATES:
        text = json.dumps(t.iam_policy(template), separators=(",", ":"))
        assert len(text) <= 6144, template  # IAM's limit for a managed policy


def test_the_boundary_guard_covers_the_site_policy():
    t = _targets().load("corvo")
    deny = next(
        s
        for s in t.iam_policy("cfn-execution-policy")["Statement"]
        if s["Sid"] == "NeverLoosenTheBoundary"
    )
    assert f"arn:aws:iam::{t.account}:policy/CorvoCfnExecutionSite" in deny["Resource"]
