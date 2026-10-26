from pathlib import Path

import pytest

from comenius.schema import LessonScript

ROOT = Path(__file__).resolve().parent.parent
FIXTURE = ROOT / "fixtures" / "lessons" / "es-0001.json"


@pytest.fixture
def script() -> LessonScript:
    return LessonScript.model_validate_json(FIXTURE.read_text(encoding="utf-8"))


@pytest.fixture(autouse=True)
def _fresh_lambda_memo():
    """The API Lambda remembers tokens and users for a minute; tests start afresh."""
    from comenius import aws_lambda

    aws_lambda._memo.clear()
    yield
    aws_lambda._memo.clear()
