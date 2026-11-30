from types import SimpleNamespace
from unittest.mock import patch

from app.rag.pipeline import answer


def test_word_frequency_answer_reads_full_source(tmp_path):
    source = tmp_path / "rapport.pdf"
    source.write_bytes(b"not used")

    chunks = [
        {
            "source": "rapport.pdf",
            "chunk_index": 0,
            "score": 0.9,
            "text": "partial context",
        }
    ]
    settings = SimpleNamespace(data_dir=str(tmp_path), groq_model="test-model")

    with (
        patch("app.rag.pipeline._retrieve", return_value=chunks),
        patch("app.rag.pipeline.get_settings", return_value=settings),
        patch(
            "app.rag.pipeline.load_text",
            return_value="Bonjour monde, monde! L'été est beau.",
        ),
    ):
        result = answer(
            "Lister les mots dans ce fichier et nombre d'occurrence de chaque mot"
        )

    assert "bonjour | 1" in result["answer"].casefold()
    assert "monde | 2" in result["answer"].casefold()
    assert "l'été | 1" in result["answer"].casefold()
    assert "6 words" in result["answer"].casefold()
    assert result["citations"][0]["source"] == "rapport.pdf"

