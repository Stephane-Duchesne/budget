from pathlib import Path

import pytest

FIXTURES = Path(__file__).parent / "fixtures"
PRIVATE = FIXTURES / "private"


@pytest.fixture
def fixtures() -> Path:
    return FIXTURES


def private_file(name: str) -> Path:
    """Relevé réel, jamais versionné : le test est sauté si le fichier est absent."""
    path = PRIVATE / name
    if not path.exists():
        pytest.skip(f"fichier privé absent : tests/fixtures/private/{name}")
    return path


def make_line(*segments: tuple[float, str]):
    """Ligne de relevé synthétique : (x0, texte) par groupe de mots, 5 points par caractère."""
    from budget.readers.visa_desjardins_pdf import Line, Word

    text, words = "", []
    for x0, segment in segments:
        col = max(round(x0 / 5), len(text) + 1 if text else 0)
        text += " " * (col - len(text))
        for part in segment.split(" "):
            if part:
                x = len(text) * 5
                chars = [{"text": ch, "x0": x + 5 * k, "x1": x + 5 * k + 5} for k, ch in enumerate(part)]
                words.append(Word({"text": part, "x0": x, "x1": x + 5 * len(part), "chars": chars}, len(text)))
                text += part
            text += " "
        text = text.rstrip(" ")
    return Line(text, words)
