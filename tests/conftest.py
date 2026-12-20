import os
from pathlib import Path

import pytest

from corvo.schema import LessonScript

ROOT = Path(__file__).resolve().parent.parent
FIXTURE = ROOT / "fixtures" / "lessons" / "es-0001.json"


@pytest.fixture
def script() -> LessonScript:
    return LessonScript.model_validate_json(FIXTURE.read_text(encoding="utf-8"))


def every_drill(script: LessonScript, reviews: tuple[str, ...] = ()) -> LessonScript:
    """The Spanish fixture with one drill of every FSI type (and enough of each kind of
    translation group), so a faked model's lesson passes whatever drill plan the planner
    makes (validation checks the plan's drills are there, not that nothing else is).
    `reviews`: earlier grammar points the planner will recycle (recycle.py), each given
    a short review drill (a lesson that doesn't recycle it only warns)."""
    from corvo.schema import (
        ResponseDrill,
        ResponseItem,
        SubstitutionDrill,
        SubstitutionItem,
        TransformationDrill,
        TransformationItem,
        TranslationDrill,
        TranslationItem,
    )

    def sub(mode, model, pairs):
        return SubstitutionDrill(
            mode=mode, model=model, items=[SubstitutionItem(cue=c, answer=a) for c, a in pairs]
        )

    def trans(kind, pattern, pairs, model=""):
        return TranslationDrill(
            kind=kind, pattern=pattern, model=model,
            items=[TranslationItem(prompt_en=p, answers=[a]) for p, a in pairs],
        )  # fmt: skip

    # One cue per distinct form (feedback 20261109-182656-78f87d).
    people = [("nosotros", "Necesitamos"), ("ella", "Necesita"), ("ustedes", "Necesitan"),
              ("tú", "Necesitas")]  # fmt: skip
    review = [("I'm Ana.", "Soy Ana."), ("He's a mechanic.", "Es mecánico."),
              ("We're from Monterrey.", "Somos de Monterrey."),
              ("Are you Don Luis?", "¿Usted es Don Luis?")]  # fmt: skip
    yes = [("¿Es usted Ana?", "Sí, soy Ana."), ("¿Cuesta cien pesos?", "Sí, cuesta cien pesos."),
           ("¿La necesita para mañana?", "Sí, la necesito para mañana."),
           ("¿Tiene una llanta ponchada?", "Sí, tiene una llanta ponchada.")]  # fmt: skip
    drills = [
        *[d for d in script.drills if isinstance(d, SubstitutionDrill) and d.mode == "gender"],
        sub("replacement", "Este carro es nuevo.", [
            ("casas", "Estas casas son nuevas."), ("aquellas", "Aquellas casas son nuevas."),
            ("mapa", "Aquel mapa es nuevo."), ("viejo", "Aquel mapa es viejo."),
            ("bicicletas", "Aquellas bicicletas son viejas."), ("esta", "Esta bicicleta es vieja."),
            ("llanta", "Esta llanta es vieja."), ("problema", "Este problema es viejo."),
        ]),
        sub("simple", "Necesito arreglar mi bicicleta.", [
            (v, f"Necesito {v} mi bicicleta.") for v in (
                "vender", "lavar", "usar", "revisar", "pintar", "buscar", "limpiar", "llevar")
        ]),
        sub("progressive", "Tengo una bicicleta.", [
            ("querer", "Quiero una bicicleta."), ("carro", "Quiero un carro."),
            ("nosotros", "Queremos un carro."), ("dos", "Queremos dos carros."),
            ("necesitar", "Necesitamos dos carros."), ("ellos", "Necesitan dos carros."),
            ("llantas", "Necesitan dos llantas."), ("comprar", "Necesitan comprar dos llantas."),
        ]),
        *[d for d in script.drills if isinstance(d, SubstitutionDrill) and d.mode == "progressive"],
        sub("person_number", "Necesito arreglar la bicicleta.",
            [(c, f"{v} arreglar la bicicleta.") for c, v in people]),
        TransformationDrill(
            from_form="present", to_form="preterite",
            instruction_en="Change each sentence to the past.",
            items=[TransformationItem(given=g, answer=a) for g, a in (
                ("Arreglo la bicicleta.", "Arreglé la bicicleta."),
                ("Necesito una llanta.", "Necesité una llanta."),
                ("Pago cien pesos.", "Pagué cien pesos."),
                ("Compro un casco.", "Compré un casco."),
                ("Hablo con Don Luis.", "Hablé con Don Luis."),
                ("Llamo a Ana.", "Llamé a Ana."),
            )],
        ),
        ResponseDrill(kind="information", items=[ResponseItem(question=q, answer=a) for q, a in (
            ("¿Qué necesita Ana?", "Necesita arreglar su bicicleta."),
            ("¿Cuánto cuesta?", "Cuesta cien pesos."),
            ("¿Para cuándo la necesita?", "La necesita para mañana."),
            ("¿Qué le pasa a la bicicleta?", "Tiene una llanta ponchada."),
        )]),
        ResponseDrill(kind="choice", items=[ResponseItem(question=q, answer=a) for q, a in (
            ("¿Cuesta cien o doscientos pesos?", "Cuesta cien pesos."),
            ("¿La necesita hoy o mañana?", "La necesita mañana."),
            ("¿Es Ana o Marta?", "Es Ana."),
            ("¿Necesita una llanta o dos?", "Necesita una llanta."),
        )]),
        ResponseDrill(kind="yes_no", items=[ResponseItem(question=q, answer=a) for q, a in yes]),
        ResponseDrill(kind="answer_no", items=[ResponseItem(question=q, answer=a) for q, a in (
            ("¿Cuesta doscientos pesos?", "No, no cuesta doscientos pesos."),
            ("¿La necesita para hoy?", "No, no la necesito para hoy."),
            ("¿Tiene dos llantas ponchadas?", "No, no tiene dos llantas ponchadas."),
            ("¿Es usted Don Luis?", "No, no soy Don Luis."),
        )]),
        trans("variation", "", [
            ("I need to fix my car.", "Necesito arreglar mi carro."),
            ("We need to fix our bicycle.", "Necesitamos arreglar nuestra bicicleta."),
            ("She needs to fix her bicycle.", "Necesita arreglar su bicicleta."),
            ("I need to sell my bicycle.", "Necesito vender mi bicicleta."),
        ], model="Necesito arreglar mi bicicleta."),
        # The fixture's own "How much does it cost?" group repeats its gender drill's
        # sentences (a legacy lesson); the group below drills that pattern instead.
        *[d for d in script.drills
          if isinstance(d, TranslationDrill) and d.pattern != "How much does it cost?"],
        trans("pattern", "how much does + noun cost", [
            ("How much does the map cost?", "¿Cuánto cuesta el mapa?"),
            ("How much does the car cost?", "¿Cuánto cuesta el carro?"),
            ("How much do the cars cost?", "¿Cuánto cuestan los carros?"),
            ("How much do the bikes cost?", "¿Cuánto cuestan las motos?"),
        ]),
        trans("review", "ser for identity", review),
        trans("review", "ser for origin", [
            ("I'm from Monterrey.", "Soy de Monterrey."), ("She's from Puebla.", "Es de Puebla."),
            ("Are you from here?", "¿Usted es de aquí?"),
            ("They're from Mexico City.", "Son de la Ciudad de México."),
        ]),
    ]  # fmt: skip
    for g in reviews:
        review_drill = sub("simple", "Buenos días, señor.", [
            ("buenas tardes", "Buenas tardes, señor."), ("señora", "Buenas tardes, señora."),
            ("buenas noches", "Buenas noches, señora."), ("mucho gusto", "Mucho gusto, señora."),
        ])  # fmt: skip
        drills.insert(0, review_drill.model_copy(update={"review_of": g}))
    return script.model_copy(update={"drills": drills})


@pytest.fixture(autouse=True, scope="session")
def _no_aws_profile():
    """No test uses the developer's AWS profile: an inherited AWS_PROFILE that doesn't
    exist (or whose SSO session expired) made the moto tests error out or wait on a
    credential refresh. Session-scoped so module-scoped fixtures (the CDK synth) see it."""
    with pytest.MonkeyPatch.context() as mp:
        mp.delenv("AWS_PROFILE", raising=False)
        mp.delenv("AWS_DEFAULT_PROFILE", raising=False)
        yield


@pytest.fixture(autouse=True)
def _no_azure_key(monkeypatch):
    """Short English-homograph clips go to Azure when a key is set (tts.ClipCache); tests
    that want Azure set a fake key and a fake endpoint, so no test calls the real one."""
    monkeypatch.delenv("AZURE_SPEECH_KEY", raising=False)


@pytest.fixture(autouse=True, scope="session")
def _example_deploy_target():
    """Tests never read the real, gitignored infra/targets.local.json: the infra code gets
    the placeholders in targets.example.json, and [accounts] admin_email's default (env
    CORVO_ADMIN_EMAIL, config.default_admin_email) is an example address. Session-scoped
    so the module-scoped CDK synth in test_infra_stack.py gets the placeholders too."""
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("CORVO_TARGETS_FILE", str(ROOT / "infra" / "targets.example.json"))
        mp.setenv("CORVO_ADMIN_EMAIL", "admin@example.com")
        mp.delenv("COMENIUS_ADMIN_EMAIL", raising=False)
        yield


@pytest.fixture(autouse=True)
def _no_elevenlabs_quota(monkeypatch):
    """cost.log_tts reads the ElevenLabs quota after synthesizing; tests with a fake key
    must not call the real endpoint. Tests of the quota pricing set their own."""
    from corvo import cost

    monkeypatch.setattr(cost, "_read_elevenlabs_quota", lambda: None)


@pytest.fixture(autouse=True)
def _fresh_lambda_memo():
    """The API Lambda remembers tokens and users for a minute; tests start afresh."""
    from corvo import aws_lambda

    aws_lambda._memo.clear()
    yield
    aws_lambda._memo.clear()


@pytest.fixture(autouse=True)
def _bundled_language_packs():
    """Language packs come from the package unless a test registers a store (the Lambda's
    _setup does); no store outlives its test."""
    from corvo.langs import pack

    pack.use_store(None)
    yield
    pack.use_store(None)


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "real_audio: runs espeak and ffmpeg for real instead of replaying earlier calls "
        "(tests/audio_replay.py); for the tests that check the rendered audio itself",
    )


@pytest.fixture(autouse=True)
def _replay_audio(request, monkeypatch):
    """Renders replay the session's earlier espeak and ffmpeg calls with the same inputs
    (tests/audio_replay.py). Tests marked real_audio run every call for real (and store
    it for the others); CORVO_REAL_AUDIO=1 turns replay off for the whole run."""
    if os.environ.get("CORVO_REAL_AUDIO"):
        yield
        return
    from corvo import audio, tts
    from tests.audio_replay import Shim

    shim = Shim(replay=not request.node.get_closest_marker("real_audio"))
    monkeypatch.setattr(tts, "subprocess", shim)
    monkeypatch.setattr(audio, "subprocess", shim)
    yield


def pytest_terminal_summary(terminalreporter):
    from tests.audio_replay import STORE

    if STORE.hits or STORE.misses:
        terminalreporter.write_line(
            f"audio replay: {STORE.hits} replayed, {STORE.misses} run and stored, "
            f"{STORE.passed} run unmodelled (tests/audio_replay.py)"
        )
