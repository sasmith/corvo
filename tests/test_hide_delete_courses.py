"""Hiding a course from your list, and deleting one made in the app (feedback
20261107-163023-e0bd6b: "a way to delete or hide courses I'm not doing").

POST /courses/<c>/hide is per account: /me marks the course "hidden" and the page lists
it apart. A course every account that has it has hidden gets no new lessons (dispatch);
one no account lists (a feed-only course) is untouched. POST /courses/<c>/delete removes
an app-made course for good, for its owner or the admin only.
"""

import tomllib

import pytest

from corvo.storage import S3Storage
from tests.test_accounts import KEY, site, table  # noqa: F401 (fixtures)
from tests.test_course_settings import ADMIN, _course
from tests.test_intake_web import BUCKET, PAT, app  # noqa: F401 (fixtures)
from tests.test_listened import REGION, aws, web  # noqa: F401 (fixtures)


def _me(req, bearer):
    status, me, _ = req("GET", "/me", bearer=bearer)
    assert status == 200, me
    return {c["course"]: c for c in me["courses"]}


def test_hiding_a_course_is_per_account_and_pauses_it_only_when_everyone_hid_it(app):  # noqa: F811
    from corvo import aws_lambda

    req, acc, store, pat, login, models = app
    name = _course(req, pat)
    acc.put_user("friend@example.com", [name])
    friend = login("friend@example.com")
    assert _me(req, pat)[name]["hidden"] is False

    status, out, _ = req("POST", f"/courses/{name}/hide", {"hidden": True}, bearer=pat)
    assert status == 200 and out["hidden"] is True and out["hidden_courses"] == [name]
    assert _me(req, pat)[name]["hidden"] is True
    assert _me(req, friend)[name]["hidden"] is False  # the friend's list is their own
    # The friend still has it showing, so its lessons keep coming.
    assert aws_lambda.dispatch({}).get(name, {}).get("reason") != "hidden"

    assert req("POST", f"/courses/{name}/hide", {"hidden": True}, bearer=friend)[0] == 200
    assert acc.unwatched() == {name}
    assert aws_lambda.dispatch({})[name] == {"queued": 0, "reason": "hidden"}
    # The bundled alex-es (alex@example.com lists it, and still shows it) is untouched,
    # and so is learner-es, which no account lists (a feed-only course).
    assert "alex-es" not in acc.unwatched() and "learner-es" not in acc.unwatched()
    # A run asked for by name still goes.
    assert aws_lambda.dispatch({"course": name, "force": True})[name]["queued"] == 1

    # Showing it again: in the list, and lessons pick up.
    status, out, _ = req("POST", f"/courses/{name}/hide", {"hidden": False}, bearer=pat)
    assert status == 200 and out["hidden_courses"] == []
    assert _me(req, pat)[name]["hidden"] is False
    assert acc.unwatched() == set()
    assert aws_lambda.dispatch({})[name]["reason"] != "hidden"


def test_hide_needs_an_account_that_has_the_course(app):  # noqa: F811
    req, acc, store, pat, login, models = app
    name = _course(req, pat)
    url = f"/courses/{name}/hide"
    assert req("POST", url, {"hidden": True})[0] == 401
    assert req("POST", url, {"hidden": True}, bearer=login("alex@example.com"))[0] == 403
    assert req("POST", url, {"hidden": "yes"}, bearer=pat)[0] == 400
    assert req("GET", url, bearer=pat)[0] == 405
    assert "hidden_courses" not in acc.user(PAT_EMAIL)


PAT_EMAIL = PAT


def test_the_owner_deletes_an_app_made_course_for_good(app):  # noqa: F811
    req, acc, store, pat, login, models = app
    name = _course(req, pat)
    prefix = tomllib.loads(store.get(f"courses/{name}/course.toml").decode())["feed"]["prefix"]
    s3 = __import__("boto3").client("s3", region_name=REGION)
    s3.put_object(Bucket=BUCKET, Key=f"{prefix}/feed.xml", Body=b"<rss/>")
    acc.put_user("friend@example.com", [name])
    friend = login("friend@example.com")
    req("POST", f"/courses/{name}/hide", {"hidden": True}, bearer=friend)

    assert _me(req, pat)[name]["can_delete"] is True
    assert _me(req, friend)[name]["can_delete"] is False
    assert req("GET", f"/courses/{name}/settings", bearer=pat)[1]["can_delete"] is True
    url = f"/courses/{name}/delete"
    # Not the owner; no confirmation; the wrong one; nobody.
    status, out, _ = req("POST", url, {"confirm": name}, bearer=friend)
    assert status == 403 and "owner" in out["error"]
    assert req("POST", url, {}, bearer=pat)[0] == 400
    assert req("POST", url, {"confirm": "something-else"}, bearer=pat)[0] == 400
    assert req("POST", url, {"confirm": name})[0] == 401
    assert store.exists(f"courses/{name}/course.toml")

    status, out, _ = req("POST", url, {"confirm": name}, bearer=pat)
    assert status == 200 and out == {"course": name, "deleted": True}
    assert not store.keys(f"courses/{name}/")
    assert "Contents" not in s3.list_objects_v2(Bucket=BUCKET, Prefix=prefix + "/")
    assert name not in acc.owners()
    assert name not in acc.user(PAT_EMAIL)["courses"]
    friend_rec = acc.user("friend@example.com")
    assert name not in friend_rec["courses"] and name not in friend_rec.get("hidden_courses", [])
    assert _me(req, pat) == {} and _me(req, friend) == {}
    assert req("GET", f"/courses/{name}/lessons", bearer=pat)[0] in (403, 404)
    # Its place is free again: Pat may set up another course.
    assert req("GET", "/me", bearer=pat)[1]["can_start"] is True


def test_a_bundled_course_is_not_deleted_from_the_app(site):  # noqa: F811
    from corvo import signin as signin_mod

    req, mail, acc, store = site
    acc.put_user(ADMIN, ["alex-es"])
    admin = signin_mod.bearer(KEY, acc.create_session(ADMIN, "code"))
    me = _me(req, admin)
    assert me["alex-es"]["settings"] is True and me["alex-es"]["can_delete"] is False
    status, out, _ = req("POST", "/courses/alex-es/delete", {"confirm": "alex-es"}, bearer=admin)
    assert status == 403 and "made in the app" in out["error"]
    # Hiding it works like any other.
    assert req("POST", "/courses/alex-es/hide", {"hidden": True}, bearer=admin)[0] == 200
    assert _me(req, admin)["alex-es"]["hidden"] is True


def test_the_admin_may_delete_someone_elses_app_course(app):  # noqa: F811
    req, acc, store, pat, login, models = app
    name = _course(req, pat)
    acc.put_user(ADMIN, [name])
    status, out, _ = req("POST", f"/courses/{name}/delete", {"confirm": name}, bearer=login(ADMIN))
    assert status == 200, out
    assert name not in acc.owners() and not store.keys(f"courses/{name}/")


def test_alex_retires_a_bundled_course_from_the_cli(app, tmp_path, monkeypatch):  # noqa: F811
    """`corvo cloud retire-course`: delete-course for a bundled course (one deployed from
    courses/), archiving its storage files, feed and local folder first."""
    from typer.testing import CliRunner

    from corvo.cli import app as cli
    from tests.test_accounts import TABLE

    req, acc, store, pat, login, models = app
    name = _course(req, pat)  # made in the app: retire refuses it
    here = tmp_path / "cli"
    (here / "courses" / "old-zh").mkdir(parents=True)
    monkeypatch.chdir(here)
    (here / "corvo.toml").write_text(
        f'[storage]\nurl = "s3://{BUCKET}/data"\nregion = "{REGION}"\n'
    )
    (here / "courses" / "old-zh" / "course.toml").write_text(
        f'lang = "zh"\n[feed]\nbucket = "{BUCKET}"\nregion = "{REGION}"\nprefix = "feeds/old"\n'
    )
    (here / "courses" / "old-zh" / "state.db").write_bytes(b"db")
    store.put("courses/old-zh/web/index.json", b"{}")
    s3 = __import__("boto3").client("s3", region_name=REGION)
    s3.put_object(Bucket=BUCKET, Key="feeds/old/feed.xml", Body=b"<rss/>")
    acc.set_owner("old-zh", PAT_EMAIL)
    acc.put_user(PAT_EMAIL, [name, "old-zh"], can_create=True)
    acc.set_hidden(PAT_EMAIL, "old-zh", True)
    run = CliRunner().invoke

    out = run(cli, ["cloud", "retire-course", name, "--table", TABLE])
    assert out.exit_code == 1 and "delete-course" in out.output
    assert run(cli, ["cloud", "retire-course", "nope-zh", "--table", TABLE]).exit_code == 1
    out = run(cli, ["cloud", "retire-course", "old-zh", "--table", TABLE])
    assert out.exit_code == 0, out.output
    assert "Nothing changed" in out.output and "1 file(s) in storage, 1 in its feed" in out.output
    assert PAT_EMAIL in out.output and store.exists("courses/old-zh/web/index.json")

    archive = tmp_path / "archive" / "old-zh"
    args = ["cloud", "retire-course", "old-zh", "--yes", "--archive", str(archive)]
    out = run(cli, [*args, "--table", TABLE])
    assert out.exit_code == 0, out.output
    assert (archive / "storage/courses/old-zh/web/index.json").read_bytes() == b"{}"
    assert (archive / "feed/feeds/old/feed.xml").read_bytes() == b"<rss/>"
    assert (archive / "local/state.db").read_bytes() == b"db"
    assert not (here / "courses" / "old-zh").exists()
    assert not store.keys("courses/old-zh/")
    assert "Contents" not in s3.list_objects_v2(Bucket=BUCKET, Prefix="feeds/old/")
    assert "old-zh" not in acc.owners()
    user = acc.user(PAT_EMAIL)
    assert user["courses"] == [name] and "old-zh" not in user.get("hidden_courses", [])
    assert name in acc.owners() and store.exists(f"courses/{name}/course.toml")  # untouched


# -- what a deletion may touch ---------------------------------------------------------


@pytest.mark.parametrize("prefix", ["", "feeds", "feeds/", "/feeds/", "other/x", "data", "courses"])
def test_a_feed_prefix_outside_feeds_lists_no_feed_files(aws, prefix):  # noqa: F811
    """cloud.app_course_files lists feed objects only under feeds/<something>/: with a
    bare, empty or foreign [feed] prefix a course delete must not list (and so delete)
    every course's feed, other folders, or the storage itself."""
    from corvo.cloud import app_course_files

    store = S3Storage(BUCKET, "data", client=aws)
    toml = f'lang = "es"\n[feed]\nprefix = "{prefix}"\n'
    store.put("courses/mine-es/course.toml", toml.encode())
    store.put("courses/other-es/course.toml", b'lang = "es"\n')
    for key in ("feeds/mine-es/feed.xml", "feeds/other-es/feed.xml", "other/x/feed.xml",
                "courses/x.txt", "/stray"):  # fmt: skip
        aws.put_object(Bucket=BUCKET, Key=key, Body=b"x")

    files = app_course_files(store, "mine-es", BUCKET, REGION)
    assert files.feed_keys == []
    assert files.keys == ["courses/mine-es/course.toml"]


def test_deleting_a_course_leaves_another_courses_files_and_feed_alone(app):  # noqa: F811
    """Deleting one app-made course in the app touches only its own files: a second
    course whose name and feed prefix start with the first's keeps everything."""
    req, acc, store, pat, login, models = app
    name = _course(req, pat)
    prefix = tomllib.loads(store.get(f"courses/{name}/course.toml").decode())["feed"]["prefix"]
    s3 = __import__("boto3").client("s3", region_name=REGION)
    s3.put_object(Bucket=BUCKET, Key=f"{prefix}/feed.xml", Body=b"<rss/>")
    other, other_prefix = f"{name}2", f"{prefix}2"
    other_toml = f'lang = "es"\n[feed]\nprefix = "{other_prefix}"\n'
    store.put(f"courses/{other}/course.toml", other_toml.encode())
    store.put(f"courses/{other}/out/manifest.json", b"{}")
    s3.put_object(Bucket=BUCKET, Key=f"{other_prefix}/feed.xml", Body=b"<rss/>")
    s3.put_object(Bucket=BUCKET, Key=f"{other_prefix}/es-0001.mp3", Body=b"mp3")
    acc.set_owner(other, "friend@example.com", source="app")
    acc.put_user("friend@example.com", [other])
    before = sorted(store.keys(f"courses/{other}/"))

    status, out, _ = req("POST", f"/courses/{name}/delete", {"confirm": name}, bearer=pat)
    assert status == 200, out
    assert not store.keys(f"courses/{name}/")
    assert "Contents" not in s3.list_objects_v2(Bucket=BUCKET, Prefix=prefix + "/")
    assert sorted(store.keys(f"courses/{other}/")) == before
    feed = s3.list_objects_v2(Bucket=BUCKET, Prefix=other_prefix + "/")["Contents"]
    assert sorted(o["Key"] for o in feed) == [
        f"{other_prefix}/{f}" for f in ("es-0001.mp3", "feed.xml")
    ]
    assert acc.owners()[other] == "friend@example.com"
    assert acc.user("friend@example.com")["courses"] == [other]
