"""Grammar syllabus: an ordered list of points with prerequisites, per language.

The syllabus is the long-term backbone the planner walks through. Order in the
file is teaching order; `requires` must point at earlier entries.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .yamlio import load_yaml

Level = Literal["A1", "A2", "B1", "B2", "C1", "C2"]


def band_rank(band: str) -> tuple[int, str]:
    """Order of a level-scale band, easiest first: JLPT counts down (N5 before N1),
    others (HSK1, HSK2, ...) sort as written."""
    if len(band) == 2 and band[0] == "N" and band[1] in "12345":
        return (0, str(5 - int(band[1])))
    return (1, band)


DrillHintType = Literal[
    "replacement", "substitution", "person_number", "progressive", "variation",
    "response", "transformation", "politeness_level", "noun",
]  # fmt: skip
Category = Literal[
    "phrases", "verb_form", "agreement", "noun_class", "question", "particle",
    "politeness", "structure", "negation", "comparison",
]  # fmt: skip


class DrillHint(BaseModel):
    """A drill type that fits a grammar point (drills.py turns these into a plan).

    In YAML a bare name (`response`) or a mapping: `{transformation: {from: present,
    to: preterite}}`, `{type: response, kinds: [choice, answer_no]}`, `{replacement:
    {note: "este/ese/aquel with nouns of both genders"}}`. `politeness_level` is a
    transformation from polite to plain (Japanese) unless `from`/`to` say otherwise.
    """

    model_config = ConfigDict(populate_by_name=True)

    type: DrillHintType
    from_form: str = Field("", alias="from")
    to_form: str = Field("", alias="to")
    kinds: list[str] = Field(default_factory=list)
    note: str = ""

    @model_validator(mode="before")
    @classmethod
    def _short_forms(cls, data: object) -> object:
        if isinstance(data, str):
            return {"type": data}
        if isinstance(data, dict) and "type" not in data and len(data) == 1:
            ((name, body),) = data.items()
            return {"type": name, **(body if isinstance(body, dict) else {})}
        return data


class PointForm(BaseModel):
    """One form of a point's list (forms.py): `name` as the generator is told it, and
    the spellings that count as using it (default: the name). In YAML a bare string
    (`hago`), or a mapping of the name to its spellings (`{querer: [quiero, quieres,
    quiere, quieren]}`, `{este: [este, esta, estos, estas]}`)."""

    name: str
    matches: list[str] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def _short_forms(cls, data: object) -> object:
        if isinstance(data, str):
            return {"name": data}
        if isinstance(data, dict) and "name" not in data and len(data) == 1:
            ((name, body),) = data.items()
            if isinstance(body, str):
                body = [body]
            return {"name": name, "matches": list(body or [])}
        return data

    @model_validator(mode="after")
    def _default_matches(self) -> PointForm:
        if not self.matches:
            self.matches = [self.name]
        return self


class GrammarPoint(BaseModel):
    id: str
    level: Level
    title: str
    description: str
    prompt: str = Field(
        "",
        description="What the generator is told about the point, if not `description` (e.g. "
        "without the description's examples, which the model would copy every time).",
    )
    examples: list[str] = Field(default_factory=list)
    requires: list[str] = Field(default_factory=list)
    band: str = Field(
        "", description="The language's own level scale, if it has one, e.g. HSK2 for Chinese."
    )
    category: Category | None = Field(
        None, description="What kind of point it is; picks default drills without `drills`."
    )
    drills: list[DrillHint] = Field(
        default_factory=list, description="Drill types that fit the point, best first."
    )
    forms: list[PointForm] = Field(
        default_factory=list,
        description="The point's list of forms (irregular yo forms, stem-change verbs, "
        "demonstratives, possessives, measure words, counters...), when it has one: the "
        "planner spreads them over the drill items on the point, distinct forms first and "
        "the least practised first, and a local check holds the lesson to that (forms.py). "
        "Not for a person paradigm of one verb (a person-number drill covers that).",
    )
    perspective_sensitive: bool = Field(
        False,
        description="The point's forms depend on who is speaking and where (this/that, "
        "here/there, my/your, come/go, bring/take, give/receive). A question and its "
        "answer come from two speakers, so the form flips between them (¿esta chamarra? "
        "-> Sí, esa): the point gets no response drill (drills.py), transformation "
        "drills on one speaker's sentences instead, and the generator is told why.",
    )


class Syllabus(BaseModel):
    language: str
    dialect: str
    points: list[GrammarPoint]

    @model_validator(mode="after")
    def _check(self) -> Syllabus:
        seen: set[str] = set()
        seen_bands: set[str] = set()
        levels = ["A1", "A2", "B1", "B2", "C1", "C2"]
        last_level = 0
        for p in self.points:
            if p.id in seen:
                raise ValueError(f"duplicate syllabus id {p.id!r}")
            prefix = f"{self.language}.{p.level.lower()}."
            if not p.id.startswith(prefix):
                raise ValueError(f"{p.id!r} should start with {prefix!r}")
            missing = [r for r in p.requires if r not in seen]
            if missing:
                raise ValueError(f"{p.id!r} requires {missing}, which must appear earlier")
            if (
                p.band
                and p.band not in seen_bands
                and seen_bands
                and (band_rank(p.band) < max(band_rank(b) for b in seen_bands))
            ):
                raise ValueError(f"{p.id!r} ({p.band}) comes after a higher band")
            if p.band:
                seen_bands.add(p.band)
            level = levels.index(p.level)
            if level < last_level:
                raise ValueError(f"{p.id!r} ({p.level}) comes after a higher-level point")
            last_level = level
            seen.add(p.id)
        return self

    def get(self, point_id: str) -> GrammarPoint:
        return self._by_id()[point_id]

    def __contains__(self, point_id: str) -> bool:
        return point_id in self._by_id()

    def _by_id(self) -> dict[str, GrammarPoint]:
        return {p.id: p for p in self.points}

    def through(self, target: str) -> list[str]:
        """Ids of every point up to and including `target`: a point id, or a band
        (e.g. HSK2: every point through the last one in that band)."""
        order = [p.id for p in self.points]
        if target in self:
            return order[: order.index(target) + 1]
        in_band = [i for i, p in enumerate(self.points) if p.band.lower() == target.lower()]
        if not in_band:
            raise KeyError(target)
        return order[: in_band[-1] + 1]

    def next_points(self, known: set[str], n: int = 1) -> list[GrammarPoint]:
        """The first `n` points, in syllabus order, not yet known whose prerequisites are."""
        ready = [p for p in self.points if p.id not in known and set(p.requires) <= known]
        return ready[:n]


_parsed: dict[bytes, Syllabus] = {}


def load_syllabus(lang: str) -> Syllabus:
    """The syllabus a language's pack names (`syllabus`, else its code):
    data/syllabus/<name>.yaml, storage's copy over the bundled one, as for packs."""
    from .langs import base_code
    from .langs.pack import data_file, load_pack

    pack = load_pack(base_code(lang))
    name = pack.syllabus if pack is not None and pack.syllabus else lang
    raw = data_file(f"syllabus/{name}.yaml")
    if raw is None:
        raise FileNotFoundError(f"no syllabus data/syllabus/{name}.yaml for {lang!r}")
    if raw not in _parsed:
        _parsed[raw] = Syllabus.model_validate(load_yaml(raw.decode("utf-8")))
    return _parsed[raw]
