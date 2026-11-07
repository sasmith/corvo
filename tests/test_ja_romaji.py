"""Romaji in the PDF as a course setting (`[lesson] romaji = always | fade | off`):
fade keeps it through the N5 part of the syllabus (ja.json reading.romaji_fade_after),
furigana always shows, and Chinese pinyin / Spanish never change."""

from __future__ import annotations

import json
import tomllib
from pathlib import Path

import pytest

from corvo import course_settings as cs
from corvo import feedback as fb
from corvo.config import Config, StateConfig
from corvo.courses import course_toml
from corvo.langs import get_language
from corvo.pdf import _data
from corvo.schema import LessonScript
from corvo.storage import LocalStorage
from corvo.syllabus import load_syllabus

ROOT = Path(__file__).resolve().parent.parent
JA_FIXTURE = ROOT / "fixtures" / "lessons" / "ja-0001.json"
ZH_FIXTURE = ROOT / "fixtures" / "lessons" / "zh-0001.json"
ES_FIXTURE = ROOT / "fixtures" / "lessons" / "es-0001.json"

ja = get_language("ja")
POINTS = load_syllabus("ja").points
LAST_N5 = [p.id for p in POINTS if p.band == "N5"][-1]
FIRST_N4 = next(p.id for p in POINTS if p.band == "N4")


def _script(path: Path, **kw) -> LessonScript:
    s = LessonScript.model_validate_json(path.read_text(encoding="utf-8"))
    return s.model_copy(update=kw)


def test_the_pack_fades_after_n5_and_courses_default_to_fade():
    assert ja.romaji_fade_after == "N5" and ja.romaji_optional
    assert Config(course="pat-ja", lang="ja").lesson.romaji == "fade"
    assert POINTS.index(next(p for p in POINTS if p.id == FIRST_N4)) == (
        POINTS.index(next(p for p in POINTS if p.id == LAST_N5)) + 1
    )


@pytest.mark.parametrize(
    "mode,points,shown",
    [
        ("always", [FIRST_N4], True),
        ("off", [POINTS[0].id], False),
        ("fade", [], True),
        ("fade", [POINTS[0].id], True),
        ("fade", [LAST_N5], True),  # the boundary: the last N5 lesson keeps it
        ("fade", [FIRST_N4], False),  # the first N4 lesson drops it
        ("fade", [LAST_N5, FIRST_N4], False),
        ("fade", ["not-a-point", LAST_N5], True),
    ],
)
def test_fade_boundary(mode, points, shown):
    assert ja.romaji_shown(mode, points) is shown


@pytest.mark.parametrize("mode", ["always", "fade", "off"])
def test_each_mode_in_the_pdf(mode):
    n5 = json.loads(_data(_script(JA_FIXTURE), mode))
    n4 = json.loads(_data(_script(JA_FIXTURE, grammar_points=[FIRST_N4]), mode))
    for data, on in ((n5, mode != "off"), (n4, mode == "always")):
        first = data["dialog"][0]
        assert ["注文", "ちゅうもん"] in first["ruby"]  # furigana always
        assert ("romaji" in first) is on
        # The new words' reading: kana and romaji, or the kana only.
        assert data["new_words"][1]["form"] == ("こうちゃ · kōcha" if on else "こうちゃ")


def test_pinyin_and_spanish_are_unchanged():
    for lang, path in (("zh", ZH_FIXTURE), ("es", ES_FIXTURE)):
        assert not get_language(lang).romaji_optional
        script = _script(path)
        assert _data(script, "off") == _data(script, "fade") == _data(script)
        assert get_language(lang).romaji_shown("off", script.grammar_points)


# -- the settings page and feedback --------------------------------------------------------


def _course(tmp_path: Path, lang: str) -> tuple[Config, LocalStorage]:
    store = LocalStorage(tmp_path / "shared")
    name = f"pat-{lang}"
    text = course_toml(lang, "Pat", f"feeds/{name}")
    cfg = Config.model_validate({**tomllib.loads(text), "course": name, "lang": lang})
    cfg = cfg.model_copy(update={"state": StateConfig(path=tmp_path / "none.db")})
    store.put(cfg.storage_key("course.toml"), text.encode())
    return cfg, store


def _reload(cfg: Config, store: LocalStorage) -> Config:
    text = store.get(cfg.storage_key("course.toml")).decode()
    return Config.model_validate({**tomllib.loads(text), "course": cfg.course, "lang": cfg.lang})


def _body(view):
    s = view["settings"]
    return {"lesson": dict(s["lesson"]), "schedule": s["schedule"], "review": s["review"]}


def test_the_settings_page_round_trip(tmp_path):
    cfg, store = _course(tmp_path, "ja")
    view = cs.view(cfg, state_store=None, shared=store, editable=True)
    assert view["settings"]["lesson"]["romaji"] == "fade"
    for mode in ("off", "always", "fade"):
        body = _body(view)
        body["lesson"]["romaji"] = mode
        cs.save(cfg, cs.parse(body, "ja"), shared=store, bundled_text=None)
        text = store.get(cfg.storage_key("course.toml")).decode()
        assert tomllib.loads(text)["lesson"]["romaji"] == mode
        cfg = _reload(cfg, store).model_copy(update={"state": cfg.state})
        view = cs.view(cfg, state_store=None, shared=store, editable=True)
        assert cfg.lesson.romaji == mode and view["settings"]["lesson"]["romaji"] == mode
    with pytest.raises(ValueError, match="romaji"):
        bad = _body(view)
        bad["lesson"]["romaji"] = "sometimes"
        cs.parse(bad, "ja")


def test_a_deployed_course_gets_romaji_through_the_overlay(tmp_path):
    cfg, store = _course(tmp_path, "ja")
    bundled = course_toml("ja", "Alex", "feeds/alex-ja")
    body = _body(cs.view(cfg, state_store=None, shared=store, editable=True))
    body["lesson"]["romaji"] = "off"
    cs.save(cfg, cs.parse(body, "ja"), shared=store, bundled_text=bundled)
    overlay = store.get(cfg.storage_key(cs.OVERLAY_FILE))
    assert json.loads(overlay)["lesson"]["romaji"] == "off"
    laid = tomllib.loads(cs.apply_overlay(bundled, overlay))
    assert Config.model_validate(laid).lesson.romaji == "off"


def test_spanish_settings_have_no_romaji(tmp_path):
    cfg, store = _course(tmp_path, "es")
    view = cs.view(cfg, state_store=None, shared=store, editable=True)
    assert "romaji" not in view["settings"]["lesson"]
    cs.save(cfg, cs.parse(_body(view), "es"), shared=store, bundled_text=None)
    text = store.get(cfg.storage_key("course.toml")).decode()
    assert "romaji" not in tomllib.loads(text)["lesson"]


def test_romaji_is_on_the_feedback_whitelist():
    assert fb.WHITELIST["lesson.romaji"].label == "Romaji in the PDF"
    assert fb.WHITELIST["lesson.romaji"].choices == ("always", "fade", "off")
    jcfg = Config(course="pat-ja", lang="ja")
    for mode in ("always", "fade", "off"):
        assert fb.check_change("lesson.romaji", mode, jcfg, set()) == (mode, None)
    assert fb.check_change("lesson.romaji", "sometimes", jcfg, set())[0] is None
    assert fb.check_change("lesson.romaji", True, jcfg, set())[0] is None
    # Not a setting for a language without optional romaji.
    for lang in ("es", "zh"):
        got, why = fb.check_change("lesson.romaji", "off", Config(course="p", lang=lang), set())
        assert got is None and why and "romaji" in why
    assert "lesson.romaji" in fb.SYSTEM


def test_feedback_sees_romaji_in_the_settings_snapshot(tmp_path):
    cfg, store = _course(tmp_path, "ja")
    view = cs.view(cfg, state_store=None, shared=store, editable=True)
    assert fb._flat(view["settings"])["lesson.romaji"] == "fade"
    es_cfg, _ = _course(tmp_path / "es", "es")
    es_view = cs.view(es_cfg, state_store=None, shared=store, editable=True)
    assert fb._flat(es_view["settings"])["lesson.romaji"] is None
