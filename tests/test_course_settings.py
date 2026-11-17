"""Course settings from the app (course_settings.py, GET/POST /courses/<c>/settings):
owners and the admin change a course's lesson, schedule and review settings, where it
goes on from and its topics; the next lesson run applies the state part."""

import json
import tomllib

import pytest

from corvo import signin as signin_mod
from tests.test_accounts import KEY, site, table  # noqa: F401 (fixtures)
from tests.test_cloud import fake_generate  # noqa: F401 (fixture)
from tests.test_intake import ORDER
from tests.test_intake_web import PAT, _listen_twice, app  # noqa: F401 (fixtures)
from tests.test_listened import aws, web  # noqa: F401 (fixtures)

ADMIN = "admin@example.com"  # [accounts] admin_email's default


def _course(req, pat):
    """Pat makes a course in the app (two listen probes, then Finish, then Start)."""
    status, view, _ = req("POST", "/intake", {"lang": "es"}, bearer=pat)
    view = _listen_twice(req, pat, view)
    req("POST", f"/intake/{view['id']}/propose", bearer=pat)
    status, made, _ = req("POST", f"/intake/{view['id']}/accept", {}, bearer=pat)
    assert status == 200, made
    return made["course"]


def _body(view, **changes):
    s = json.loads(json.dumps(view["settings"]))
    body = {"lesson": s["lesson"], "schedule": s["schedule"], "review": s["review"]}
    for k, v in changes.items():
        if k in ("lesson", "schedule", "review"):
            body[k] = {**body[k], **v}
        else:
            body[k] = v
    return body


def test_the_owner_changes_settings_and_the_next_lesson_uses_them(app, fake_generate):  # noqa: F811
    from corvo import aws_lambda

    req, acc, store, pat, login, models = app
    name = _course(req, pat)
    url = f"/courses/{name}/settings"

    # The page and the list link to it.
    assert req("GET", f"/c/{name}/settings")[0] == 200
    me = req("GET", "/me", bearer=pat)[1]
    assert me["courses"][0]["settings"] is True
    assert req("GET", f"/courses/{name}/lessons", bearer=pat)[1]["can_edit"] is True

    status, view, _ = req("GET", url, bearer=pat)
    assert status == 200 and view["editable"] and view["lang"] == "es"
    toml = tomllib.loads(store.get(f"courses/{name}/course.toml").decode())
    assert view["settings"]["review"] == {**toml["review"], "focus": "speaking"}  # the default
    assert view["scheduling"] == {"fitted": False, "reviews": 0, "needs": 200}
    assert view["settings"]["schedule"]["pacing"] == toml["schedule"]["pacing"]
    start = view["settings"]["start"]
    k = ORDER.index(start)
    assert set(ORDER[:k]) <= set(view["known"]) and start not in view["known"]
    assert view["lessons"] == 0 and not view["pending"]
    assert [s["id"] for s in view["syllabus"]] == ORDER

    # Pat changes everything: English help, more time, a schedule, fewer cards, topics,
    # and starts two steps earlier.
    new_start = ORDER[max(0, k - 2)]
    body = _body(
        view,
        lesson={"line_translations": True, "pause_multiplier": 1.6},
        schedule={"pacing": "time", "lessons_per_week": 5, "buffer": 1},
        review={"new_per_day": 10, "new_cards_from": "published", "focus": "even"},
        topics=["At the market", "Family dinner"],
        start=new_start,
    )
    status, out, _ = req("POST", url, body, bearer=pat)
    assert status == 200, out
    assert "next lesson" in out["note"] and "already made" in out["note"]

    text = store.get(f"courses/{name}/course.toml").decode()
    assert text.startswith("# Settings for this course only")  # comments kept
    toml = tomllib.loads(text)
    assert toml["lesson"]["line_translations"] is True and toml["lesson"]["pause_multiplier"] == 1.6
    assert toml["schedule"] == {
        **toml["schedule"],
        "pacing": "time",
        "lessons_per_week": 5.0,
        "buffer": 1,
    }
    assert toml["schedule"]["enabled"] is True  # untouched
    assert toml["review"] == {"new_per_day": 10, "new_cards_from": "published", "focus": "even"}
    pending = json.loads(store.get(f"courses/{name}/settings-pending.json"))
    assert pending["start"] == new_start and pending["topics"] == ["At the market", "Family dinner"]

    # The page shows the save as it will be, before a lesson applies it.
    view = req("GET", url, bearer=pat)[1]
    assert view["pending"] and view["settings"]["start"] == new_start
    assert view["settings"]["topics"] == ["At the market", "Family dinner"]
    assert view["settings"]["schedule"]["lessons_per_week"] == 5.0

    # The next lesson run: the course.toml is re-read, the state changes are applied
    # before planning, and the pending file is gone.
    aws_lambda._memo.clear()
    out = aws_lambda.work({"Records": [{"body": json.dumps({"course": name, "force": True})}]})
    assert out[name]["status"] == "ok", out
    spec = fake_generate[1][-1]
    assert spec.topic == "At the market" and spec.grammar_points == [new_start]
    assert not store.exists(f"courses/{name}/settings-pending.json")
    view = req("GET", url, bearer=pat)[1]
    assert not view["pending"] and view["lessons"] == 1
    assert view["settings"]["topics"] == ["At the market", "Family dinner"]
    taught = view["taught"]
    assert taught  # what the lesson just made taught: it stays known from now on

    # Moving the start back past it re-plans but never undoes a lesson.
    first = ORDER[0]
    req("POST", url, _body(view, start=first), bearer=pat)
    aws_lambda._memo.clear()
    out = aws_lambda.work({"Records": [{"body": json.dumps({"course": name, "force": True})}]})
    assert out[name]["status"] == "ok", out
    assert fake_generate[1][-1].grammar_points == [first]
    view = req("GET", url, bearer=pat)[1]
    assert view["lessons"] == 2 and set(taught) <= set(view["known"])
    assert [x["id"] for x in req("GET", f"/courses/{name}/lessons", bearer=pat)[1]["lessons"]] == [
        "es-0002",
        "es-0001",
    ]


def test_only_the_owner_or_the_admin_may_change_settings(app):  # noqa: F811
    req, acc, store, pat, login, models = app
    name = _course(req, pat)
    url = f"/courses/{name}/settings"
    view = req("GET", url, bearer=pat)[1]
    body = _body(view, review={"new_per_day": 5})

    # Someone who can open the course but doesn't own it sees it, read-only.
    acc.put_user("friend@example.com", [name])
    friend = login("friend@example.com")
    status, theirs, _ = req("GET", url, bearer=friend)
    assert status == 200 and theirs["editable"] is False
    assert req("GET", f"/courses/{name}/lessons", bearer=friend)[1]["can_edit"] is False
    assert req("POST", url, body, bearer=friend)[0] == 403
    # Someone who can't open it gets nothing; nor does nobody.
    stranger = login("alex@example.com")
    assert req("GET", url, bearer=stranger)[0] == 403
    assert req("POST", url, body, bearer=stranger)[0] == 403
    assert req("GET", url)[0] == 401
    assert req("POST", url, body)[0] == 401
    # The admin may.
    acc.put_user(ADMIN, [name])
    status, out, _ = req("POST", url, body, bearer=login(ADMIN))
    assert status == 200, out
    assert (
        tomllib.loads(store.get(f"courses/{name}/course.toml").decode())["review"]["new_per_day"]
        == 5
    )


def test_bad_settings_are_refused(app):  # noqa: F811
    req, acc, store, pat, login, models = app
    name = _course(req, pat)
    url = f"/courses/{name}/settings"
    view = req("GET", url, bearer=pat)[1]
    before = store.get(f"courses/{name}/course.toml")
    for bad in (
        _body(view, start="es.a1.made_up"),
        _body(view, review={"new_per_day": -1}),
        _body(view, schedule={"pacing": "whenever"}),
        _body(view, topics=["x"]),
        _body(view, topics=[f"Topic {n}" for n in range(9)]),
        {**_body(view), "voices": "all"},
    ):
        status, out, _ = req("POST", url, bad, bearer=pat)
        assert status == 400 and "aren't valid" in out["error"], (bad, out)
    assert store.get(f"courses/{name}/course.toml") == before
    assert not store.exists(f"courses/{name}/settings-pending.json")


def test_a_deployed_course_gets_its_settings_laid_over_the_bundled_file(site):  # noqa: F811
    """Alex's own courses keep course.toml in the image: a save goes to settings.json,
    which the Lambdas lay over it (so a later deploy's other edits still apply)."""
    from corvo import aws_lambda

    req, mail, acc, store = site
    acc.put_user(ADMIN, ["alex-es"])
    admin = signin_mod.bearer(KEY, acc.create_session(ADMIN, "code"))
    url = "/courses/alex-es/settings"
    view = req("GET", url, bearer=admin)[1]
    assert view["editable"]
    body = _body(view, lesson={"guideposts": True}, schedule={"buffer": 3})
    status, out, _ = req("POST", url, body, bearer=admin)
    assert status == 200, out
    overlay = json.loads(store.get("courses/alex-es/settings.json"))
    assert overlay["lesson"]["guideposts"] is True and overlay["schedule"]["buffer"] == 3
    assert not store.exists("courses/alex-es/course.toml")
    aws_lambda._memo.clear()
    cfg = aws_lambda.course_cfg("alex-es")
    assert cfg.lesson.guideposts is True and cfg.schedule.buffer == 3
    assert cfg.feed.prefix == "feeds/alex-es" and cfg.schedule.enabled  # the bundle's own
    # The bundled file itself is untouched; a deploy changing it still shows through.
    bundled = aws_lambda.BUNDLE / "courses" / "alex-es" / "course.toml"
    assert "guideposts" not in bundled.read_text()
    bundled.write_text(bundled.read_text().replace("feeds/alex-es", "feeds/alex-es-2"))
    aws_lambda._memo.clear()
    cfg = aws_lambda.course_cfg("alex-es")
    assert cfg.feed.prefix == "feeds/alex-es-2" and cfg.schedule.buffer == 3


def test_forget_assumed_grammar_keeps_taught_points(tmp_path):
    from corvo.state import LearnerState

    st = LearnerState(tmp_path / "state.db")
    st.assume_grammar("es", ORDER[:5])
    with st._db() as db:  # ORDER[3] was taught in lesson 1
        db.execute("UPDATE items SET first_seq = 1 WHERE answer = ?", (ORDER[3],))
        db.execute("INSERT INTO exposures VALUES (?, 1, 'new')", (f"es:grammar:{ORDER[3]}",))
    assert st.forget_assumed_grammar("es", ORDER[2:]) == 2
    assert st.known_grammar("es") == {ORDER[0], ORDER[1], ORDER[3]}


@pytest.mark.parametrize("pacing", ["heard", "time"])
def test_lessons_per_week_is_written_only_for_time_pacing(pacing):
    from corvo.course_settings import toml_values

    values = toml_values(
        {
            "lesson": {},
            "schedule": {"pacing": pacing, "buffer": 2, "lessons_per_week": 4},
            "review": {},
        }
    )
    assert ("lessons_per_week" in values["schedule"]) == (pacing == "time")
