"""The scene library (data/scenes.yaml): kinds of everyday scene, the steps they really
go through, what to watch for, and per-language realism notes.

The generator gets the entry matching a lesson's topic and situation as a guide after
the situation in the request (`generator_text`). The reviewer doesn't: given the notes,
it treated them as requirements ("the scene notes ask for 'junta'") and flagged 4.1
dialog errors per rated dialog against 2.2 without them (docs/DIALOG-CALIBRATION.md).
"""

from __future__ import annotations

import re
from functools import cache
from importlib import resources

from pydantic import BaseModel, Field, model_validator

from .yamlio import load_yaml

MIN_HITS = 2  # match words a topic + situation needs for a scene's notes


class Example(BaseModel):
    source: str
    setting: str
    dialog: list[tuple[str, str, str]]  # speaker name, line, English


class Scene(BaseModel):
    id: str
    name: str
    match: list[str]
    topics: list[str] = Field(default_factory=list)
    beats: list[str]
    watch: list[str] = Field(default_factory=list)
    realism: dict[str, list[str]] = Field(default_factory=dict)
    example: dict[str, Example | None] = Field(default_factory=dict)

    def hits(self, text: str) -> int:
        """How many of this scene's match words occur in `text` (whole words; a plain
        English plural counts)."""
        low = text.lower()
        return sum(
            1 for kw in self.match if re.search(rf"\b{re.escape(kw.lower())}(?:s|es)?\b", low)
        )


class SceneLibrary(BaseModel):
    scenes: list[Scene]

    @model_validator(mode="after")
    def _check(self) -> SceneLibrary:
        ids = [s.id for s in self.scenes]
        if len(ids) != len(set(ids)):
            raise ValueError("duplicate scene ids")
        return self

    def get(self, scene_id: str) -> Scene:
        for s in self.scenes:
            if s.id == scene_id:
                return s
        raise KeyError(scene_id)

    def find(self, topic: str, situation: str = "") -> Scene | None:
        """The scene with the most match words in the topic and situation (the first in
        file order on a tie), or None when none has MIN_HITS of them: one word alone
        ("office" in a post office, "shop" in a repair shop) misleads too often."""
        text = f"{topic} {situation}"
        best, best_hits = None, MIN_HITS - 1
        for s in self.scenes:
            n = s.hits(text)
            if n > best_hits:
                best, best_hits = s, n
        return best


@cache
def load_scenes() -> SceneLibrary:
    text = resources.files("corvo.data").joinpath("scenes.yaml").read_text("utf-8")
    return SceneLibrary.model_validate(load_yaml(text))


def scene_for(topic: str, situation: str = "") -> Scene | None:
    """The scene for a lesson: the one listing the topics.yaml entry the topic comes from
    (the planner's default topics), else the best keyword match."""
    from .topics import load_topics

    lib = load_scenes()
    for t in load_topics().topics:
        if t.situation.strip().rstrip(".").lower() == topic.strip().rstrip(".").lower():
            for s in lib.scenes:
                if t.id in s.topics:
                    return s
            break
    return lib.find(topic, situation or "")


def generator_text(scene: Scene | None, lang: str) -> str:
    """The scene's guide for the generator's request: the usual steps, what to watch
    for, the language's realism notes and, when there is one, a dialog the learner
    rated natural. Empty for no scene."""
    if scene is None:
        return ""
    parts = [
        f"Scene notes ({scene.name}): a guide to how such a scene really goes, not a "
        "script. Follow the topic and situation; skip or reorder steps when they call for it.",
        "Usual steps:\n" + "\n".join(f"- {b}" for b in scene.beats),
    ]
    if scene.watch:
        parts.append("Watch for:\n" + "\n".join(f"- {_bare(w)}" for w in scene.watch))
    notes = scene.realism.get(lang) or []
    if notes:
        parts.append("Realism in the dialect:\n" + "\n".join(f"- {_bare(n)}" for n in notes))
    ex = scene.example.get(lang)
    if ex is not None:
        lines = "\n".join(f"  {who}: {text} ({en})" for who, text, en in ex.dialog)
        parts.append(
            "A dialog of this kind the learner rated natural, for the level of naturalness "
            "only (another lesson's words; don't reuse its lines or details):\n"
            f"Setting: {ex.setting}\n{lines}"
        )
    return "\n\n".join(parts)


# "(s02.A, s02.D)": which calibration dialog a note came from; kept in the data as
# evidence, left out of prompts.
_SOURCE = re.compile(r"\s*\(s\d\d(?:\.[A-D])?(?:,\s*s\d\d(?:\.[A-D])?)*\)\s*$")


def _bare(note: str) -> str:
    return _SOURCE.sub("", note)
