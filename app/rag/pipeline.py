"""Retrieval-augmented generation pipeline.

Retrieves the most relevant chunks from Qdrant and asks Groq to answer using
*only* those chunks. Documents are included in the context, and the system is
configured to provide answers based on the retrieved content.
"""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import AsyncIterator, Dict, List, Optional, Tuple

from groq import Groq

from app.config import get_settings
from app.models import Citation, RetrievedChunk
from app.rag import vectorstore
from app.rag.loaders import SUPPORTED_EXTENSIONS, load_text

logger = logging.getLogger(__name__)

SYSTEM_PROMPT = (
    "You are a precise enterprise knowledge assistant. Answer the user's "
    "question using only facts explicitly supported by the provided document "
    "context. If the question is unrelated to that context, or the context "
    "does not contain enough information to answer, say that the knowledge "
    "base does not contain the answer. Do not answer from general knowledge, "
    "prior conversation, or assumptions. Be concise. Cite supporting files "
    "using [Source: filename]."
)

_client: Optional[Groq] = None


def _get_client() -> Groq:
    global _client
    if _client is None:
        settings = get_settings()
        # Resolves GROQ_API_KEY from the environment.
        _client = Groq(api_key=settings.groq_api_key or None)
    return _client


def _build_context(chunks: List[dict]) -> str:
    """Turn retrieved chunks into a context string for the LLM."""
    context_parts = []
    for chunk in chunks:
        context_parts.append(
            f"Source: {chunk['source']} (chunk {chunk['chunk_index']})\n"
            f"Content: {chunk['text']}\n"
        )
    return "\n---\n".join(context_parts)


def _build_messages(
    question: str, history: List[dict], context: str
) -> List[dict]:
    messages: List[dict] = [{"role": "system", "content": SYSTEM_PROMPT}]
    for turn in history:
        messages.append({"role": turn["role"], "content": turn["content"]})
    # Add context and question in the final user turn.
    user_message = (
        "Use only the document context below to answer the question. "
        "If it does not support an answer, say the knowledge base does not "
        "contain the answer.\n\n"
        f"Document context:\n{context}\n\nQuestion: {question}"
    )
    messages.append({"role": "user", "content": user_message})
    return messages


def _retrieve(
    question: str, top_k: Optional[int], sources: Optional[List[str]]
) -> List[dict]:
    settings = get_settings()
    k = top_k or settings.top_k
    return vectorstore.search(question, top_k=k, sources=sources)


def _request_kwargs(messages: List[dict]) -> dict:
    settings = get_settings()
    kwargs: dict = {
        "model": settings.groq_model,
        "max_tokens": settings.max_tokens,
        "messages": messages,
    }
    return kwargs


def _usage_dict(usage) -> dict:
    """Return token counts when the provider includes usage metadata."""
    if usage is None:
        return {}
    prompt_tokens = getattr(usage, "prompt_tokens", None)
    completion_tokens = getattr(usage, "completion_tokens", None)
    if prompt_tokens is None and completion_tokens is None:
        return {}
    return {
        "input_tokens": prompt_tokens or 0,
        "output_tokens": completion_tokens or 0,
    }


def _parse_answer(response_text: str, chunks: List[dict]) -> Tuple[str, List[Citation]]:
    """Parse the answer and extract simple citations based on source mentions."""
    citations: List[Citation] = []
    # Try to extract source mentions from the response
    for i, chunk in enumerate(chunks):
        source = chunk.get("source", "")
        if source in response_text:
            citations.append(
                Citation(
                    cited_text=chunk["text"][:200],
                    source=source,
                    chunk_index=chunk.get("chunk_index"),
                    start_char=None,
                    end_char=None,
                )
            )
    return response_text, citations


def _is_word_frequency_question(question: str) -> bool:
    normalized = question.casefold()
    frequency_terms = (
        "word frequency",
        "word count",
        "word counts",
        "nombre d'occurrence",
        "nombre d’occurrence",
        "nombre occurrences",
        "nombre de mots",
        "frequence des mots",
        "fréquence des mots",
    )
    return any(term in normalized for term in frequency_terms)


def _word_frequency_answer(
    question: str, chunks: List[dict], sources: Optional[List[str]]
) -> Optional[dict]:
    if not _is_word_frequency_question(question):
        return None

    settings = get_settings()
    data_dir = Path(settings.data_dir).resolve()
    candidate_sources = list(dict.fromkeys(sources or []))
    candidate_sources.extend(
        chunk["source"] for chunk in chunks if chunk.get("source")
    )
    candidate_sources = list(dict.fromkeys(candidate_sources))
    if not candidate_sources:
        indexed_files = sorted(
            path.relative_to(data_dir).as_posix()
            for path in data_dir.rglob("*")
            if path.is_file() and path.suffix.lower() in SUPPORTED_EXTENSIONS
        )
        if len(indexed_files) == 1:
            candidate_sources = indexed_files

    for source in candidate_sources:
        path = (data_dir / source).resolve()
        if data_dir not in path.parents and path != data_dir:
            continue
        if not path.is_file():
            continue

        try:
            text = load_text(path)
        except Exception as exc:
            logger.exception(
                "word frequency file load failed",
                extra={"source": source},
            )
            return {
                "answer": f"I couldn't read '{source}' to calculate the word frequency: {exc}",
                "citations": [],
                "sources": [RetrievedChunk(**chunk).model_dump() for chunk in chunks],
                "model": settings.groq_model,
                "usage": {},
            }

        counts: Dict[str, int] = {}
        for word in re.findall(r"[^\W\d_]+(?:['’][^\W\d_]+)*", text.casefold()):
            counts[word] = counts.get(word, 0) + 1

        if not counts:
            return {
                "answer": f"No words could be extracted from '{source}'.",
                "citations": [],
                "sources": [RetrievedChunk(**chunk).model_dump() for chunk in chunks],
                "model": settings.groq_model,
                "usage": {},
            }

        rows = [
            f"| Mot | Occurrences |",
            f"|---|---:|",
        ]
        rows.extend(
            f"| {word} | {counts[word]} |"
            for word in sorted(counts)
        )
        total_words = sum(counts.values())
        answer_text = (
            f"Word-frequency table for [{source}] ({total_words} words):\n\n"
            + "\n".join(rows)
        )
        return {
            "answer": answer_text,
            "citations": [
                Citation(
                    cited_text=f"{total_words} words extracted from {source}",
                    source=source,
                    chunk_index=None,
                    start_char=None,
                    end_char=None,
                ).model_dump()
            ],
            "sources": [RetrievedChunk(**chunk).model_dump() for chunk in chunks],
            "model": settings.groq_model,
            "usage": {},
        }

    return None


def answer(
    question: str,
    history: Optional[List[dict]] = None,
    top_k: Optional[int] = None,
    sources: Optional[List[str]] = None,
) -> dict:
    """Synchronous RAG answer with grounded citations."""
    chunks = _retrieve(question, top_k, sources)
    settings = get_settings()

    frequency_answer = _word_frequency_answer(question, chunks, sources)
    if frequency_answer is not None:
        return frequency_answer

    if not chunks:
        return {
            "answer": "I couldn't find anything relevant in the knowledge base to answer that.",
            "citations": [],
            "sources": [],
            "model": settings.groq_model,
            "usage": {},
        }

    context = _build_context(chunks)
    messages = _build_messages(question, history or [], context)
    response = _get_client().chat.completions.create(
        **_request_kwargs(messages)
    )

    answer_text = response.choices[0].message.content
    answer_text, citations = _parse_answer(answer_text, chunks)
    return {
        "answer": answer_text,
        "citations": [c.model_dump() for c in citations],
        "sources": [RetrievedChunk(**chunk).model_dump() for chunk in chunks],
        "model": response.model,
        "usage": _usage_dict(getattr(response, "usage", None)),
    }


async def answer_stream(
    question: str,
    history: Optional[List[dict]] = None,
    top_k: Optional[int] = None,
    sources: Optional[List[str]] = None,
) -> AsyncIterator[Dict]:
    """Stream tokens, then emit a final event with citations + sources.

    Yields dicts shaped as {"type": "...", ...} for SSE serialization.
    """
    chunks = _retrieve(question, top_k, sources)

    frequency_answer = _word_frequency_answer(question, chunks, sources)
    if frequency_answer is not None:
        yield {
            "type": "sources",
            "sources": frequency_answer["sources"],
        }
        yield {"type": "text", "text": frequency_answer["answer"]}
        yield {
            "type": "done",
            "citations": frequency_answer["citations"],
            "usage": frequency_answer["usage"],
        }
        return

    # Always tell the client what was retrieved up front.
    yield {
        "type": "sources",
        "sources": [RetrievedChunk(**chunk).model_dump() for chunk in chunks],
    }

    if not chunks:
        yield {
            "type": "text",
            "text": "I couldn't find anything relevant in the knowledge base to answer that.",
        }
        yield {"type": "done", "citations": [], "usage": {}}
        return

    context = _build_context(chunks)
    messages = _build_messages(question, history or [], context)

    stream = _get_client().chat.completions.create(
        **_request_kwargs(messages),
        stream=True
    )

    full_answer = ""
    for chunk in stream:
        if chunk.choices[0].delta.content:
            text = chunk.choices[0].delta.content
            full_answer += text
            yield {"type": "text", "text": text}

    # Get final usage info
    final_usage = getattr(getattr(stream, "response", None), "usage", None)

    _, citations = _parse_answer(full_answer, chunks)
    yield {
        "type": "done",
        "citations": [c.model_dump() for c in citations],
        "usage": _usage_dict(final_usage),
    }
