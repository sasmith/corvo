"""A bundled course becomes app-made (`corvo cloud unbundle-course`), and an image that
bundles no courses at all still runs it the same (t_a68354af: alex-es leaves the image).

Before: the image has courses/alex-es/course.toml and the app's settings live in
settings.json in storage, laid over it. After: storage's course.toml (the bundled one
with settings.json folded in, comments kept) is read alone, the owner item says source
"app", and the settings page writes course.toml.
"""

import json
import shutil
import tomllib

from typer.testing import CliRunner

from corvo import signin as signin_mod
from tests.test_accounts import KEY, TABLE, site, table  # noqa: F401 (fixtures)
from tests.test_course_settings import ADMIN, _body
from tests.test_intake_web import BUCKET
from tests.test_listened import REGION, aws, web  # noqa: F401 (fixtures)

COMMENTED = (
    "# Alex's course: the comments must survive the move.\n"
    'lang = "es"\n'
    "[feed]\n"
    'guid_prefix = "comenius"   # the GUIDs subscribers already have\n'
    'prefix = "feeds/alex-es"\n'
    "[schedule]\n"
    "enabled = true\n"
    'pacing = "heard"       # unheard = not marked Listened\n'
    "buffer = 2\n"
    "[lesson]\n"
    "pause_multiplier = 1.3   # for running\n"
)


def _settings(cfg):
    """Everything a course.toml sets (not the working paths, which follow the container)."""
    out: dict = {"lang": cfg.lang}
    for k in ("lesson", "schedule", "review", "tts", "feed", "llm", "storage"):
        section = json.loads(getattr(cfg, k).model_dump_json())
        section.pop("site_dir", None)
        out[k] = section
    return out


def _new_image(aws_lambda, tmp_path, monkeypatch, name):
    """A fresh container of an image that bundles no courses (no bundle/courses/)."""
    shutil.rmtree(aws_lambda.BUNDLE / "courses")
    monkeypatch.setattr(aws_lambda, "WORK", tmp_path / name)
    monkeypatch.setattr(aws_lambda, "_ready", False)
    aws_lambda._memo.clear()


def test_alex_es_moves_from_the_image_to_storage(site, tmp_path, monkeypatch):  # noqa: F811
    from corvo import aws_lambda
    from corvo.cli import app as cli

    req, mail, acc, store = site
    bundled = aws_lambda.BUNDLE / "courses" / "alex-es" / "course.toml"
    bundled.write_text(COMMENTED)
    acc.set_owner("alex-es", ADMIN)  # recorded by `accounts migrate`; no source
    acc.put_user(ADMIN, ["alex-es"])
    admin = signin_mod.bearer(KEY, acc.create_session(ADMIN, "code"))
    url = "/courses/alex-es/settings"
    view = req("GET", url, bearer=admin)[1]
    body = _body(view, lesson={"guideposts": False}, review={"new_per_day": 30})
    assert req("POST", url, body, bearer=admin)[0] == 200
    overlay = store.get("courses/alex-es/settings.json")
    assert overlay and not store.exists("courses/alex-es/course.toml")
    aws_lambda._memo.clear()
    before = _settings(aws_lambda.course_cfg("alex-es"))
    assert before["review"]["new_per_day"] == 30 and before["schedule"]["buffer"] == 2
    assert _me(req, admin)["alex-es"]["can_delete"] is False
    work = aws_lambda.WORK

    # Alex's checkout: corvo.toml names no storage; alex-es's course.toml does.
    here = tmp_path / "checkout"
    (here / "courses" / "alex-es").mkdir(parents=True)
    (here / "corvo.toml").write_text('default_course = "alex-es"\n[tts]\nprovider = "espeak"\n')
    storage = f'\n[storage]\nurl = "s3://{BUCKET}/data"\nregion = "{REGION}"\n'
    local = COMMENTED + storage
    (here / "courses" / "alex-es" / "course.toml").write_text(local)
    (here / "courses" / "alex-es" / "state.db").write_bytes(b"old local db")
    bundled.write_text(local)  # the image bundles the same file
    # A course corvo fetched earlier: it records the storage it came from.
    (here / "courses" / "sasmith-ja").mkdir()
    store.put("courses/sasmith-ja/course.toml", b'lang = "ja"\n')
    monkeypatch.chdir(here)
    run = CliRunner().invoke
    acc.set_owner("sasmith-ja", ADMIN, source="app")
    assert run(cli, ["--course", "sasmith-ja", "cloud", "status"]).exit_code == 0
    assert (
        (here / "courses" / "sasmith-ja" / "course.toml")
        .read_text()
        .startswith("# corvo: fetched from")
    )

    # Dry run: the diff, nothing written.
    out = run(cli, ["cloud", "unbundle-course", "alex-es", "--table", TABLE])
    assert out.exit_code == 0, out.output
    assert "Nothing changed" in out.output and "+new_per_day = 30" in out.output
    assert not store.exists("courses/alex-es/course.toml")
    assert "source" not in next(i for i in acc.course_items() if i["course"] == "alex-es")

    archive = tmp_path / "archive"
    args = ["cloud", "unbundle-course", "alex-es", "--yes", "--archive", str(archive)]
    out = run(cli, [*args, "--table", TABLE])
    assert out.exit_code == 0, out.output
    text = store.get("courses/alex-es/course.toml").decode()
    assert "# the GUIDs subscribers already have" in text and "# for running" in text
    assert text.startswith("# Alex's course")
    item = next(i for i in acc.course_items() if i["course"] == "alex-es")
    assert (item["owner"], item["source"]) == (ADMIN, "app")
    assert (archive / "local" / "state.db").read_bytes() == b"old local db"
    assert not (here / "courses" / "alex-es").exists()
    assert store.get("courses/alex-es/settings.json") == overlay  # left for the old image
    # Twice: refused, nothing changed.
    assert run(cli, [*args, "--table", TABLE]).exit_code == 1

    # Local corvo now fetches it from storage (the storage the fetched copy names), and
    # default_course still picks it.
    out = run(cli, ["cloud", "status"])
    assert out.exit_code == 0, out.output
    assert "Course: alex-es" in out.output
    fetched = (here / "courses" / "alex-es" / "course.toml").read_text()
    assert fetched.startswith("# corvo: fetched from") and text in fetched

    # Until the deploy, the old image reads its bundled copy and the overlay: the same.
    monkeypatch.chdir(work)
    aws_lambda._memo.clear()
    assert _settings(aws_lambda.course_cfg("alex-es")) == before

    # The new image bundles nothing: alex-es comes from storage, reads the same,
    # is scheduled, and the settings page saves into course.toml.
    _new_image(aws_lambda, tmp_path, monkeypatch, "work2")
    assert aws_lambda.all_courses() == ["alex-es", "sasmith-ja"]
    assert "alex-es" in aws_lambda.scheduled_courses()
    assert _settings(aws_lambda.course_cfg("alex-es")) == before
    me = _me(req, admin)
    assert me["alex-es"]["settings"] is True and me["alex-es"]["can_delete"] is True
    view = req("GET", url, bearer=admin)[1]
    assert view["editable"]
    status, out, _ = req("POST", url, _body(view, schedule={"buffer": 3}), bearer=admin)
    assert status == 200, out
    saved = store.get("courses/alex-es/course.toml").decode()
    assert tomllib.loads(saved)["schedule"]["buffer"] == 3 and "# for running" in saved
    assert store.get("courses/alex-es/settings.json") == overlay  # not written any more
    assert aws_lambda.course_cfg("alex-es").schedule.buffer == 3
    assert aws_lambda.dispatch({"course": "alex-es", "force": True})["alex-es"]["queued"] == 1


def _me(req, bearer):
    status, me, _ = req("GET", "/me", bearer=bearer)
    assert status == 200, me
    return {c["course"]: c for c in me["courses"]}


def test_unbundle_refuses_what_it_cannot_move(site, tmp_path, monkeypatch):  # noqa: F811
    from corvo.cli import app as cli

    req, mail, acc, store = site
    here = tmp_path / "checkout"
    (here / "courses" / "x-es").mkdir(parents=True)
    (here / "corvo.toml").write_text(
        f'[storage]\nurl = "s3://{BUCKET}/data"\nregion = "{REGION}"\n'
    )
    monkeypatch.chdir(here)
    run = CliRunner().invoke
    args = ["cloud", "unbundle-course", "--table", TABLE]
    assert "No courses/" in run(cli, [*args[:2], "nope-es", *args[2:]]).output
    (here / "courses" / "x-es" / "course.toml").write_text('lang = "es"\n')
    store.put("courses/x-es/course.toml", b'lang = "fr"\n')  # something else is there
    out = run(cli, [*args[:2], "x-es", "--yes", *args[2:]])
    assert out.exit_code == 1 and "differs" in out.output
    assert store.get("courses/x-es/course.toml") == b'lang = "fr"\n'
    acc.set_owner("x-es", ADMIN, source="app")
    out = run(cli, [*args[:2], "x-es", *args[2:]])
    assert out.exit_code == 1 and "already made in the app" in out.output
