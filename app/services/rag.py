from collections.abc import Iterator
import time
from typing import Any
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.db.models import ChatMessage, ChatSession, Document, DocumentChunk, ProcessingMetric
from app.services.ai_provider import (
    embed_texts,
    generate_grounded_rag_answer,
    rewrite_rag_query,
    stream_grounded_rag_answer,
    tokenize_words,
)
from app.services.vector_store import VectorSearchHit, get_vector_store


def contextualize_query(question: str, prior_messages: list[ChatMessage]) -> str:
    """Enrich follow-up questions with key terms from recent conversation turns."""
    user_turns = [m.content for m in prior_messages if m.role == "user"]
    if not user_turns:
        return question

    q_words = tokenize_words(question)
    pronouns = {"it", "its", "they", "their", "that", "this", "those", "these", "there", "more"}
    raw_tokens = {w.lower().strip("?.,!") for w in question.split()}
    needs_context = len(q_words) <= 2 or bool(raw_tokens & pronouns)

    if needs_context:
        recent_context = " ".join(user_turns[-2:])
        context_terms = tokenize_words(recent_context)[:8]
        return f"{question} (context: {' '.join(context_terms)})"
    return question


def retrieve_relevant_chunks(
    db: Session,
    query: str,
    document_ids: list[int],
    top_k: int,
    settings: Settings,
) -> list[dict[str, Any]]:
    """Hybrid vector-store dense + lexical retrieval across single or multiple vault documents."""
    query_vecs, _tok, _cost = embed_texts([query], settings)
    query_vec = query_vecs[0] if query_vecs else []

    vector_store = get_vector_store(settings)
    candidate_limit = max(top_k * 4, 20)
    hits = vector_store.search(
        db=db,
        query_vec=query_vec,
        document_ids=document_ids,
        top_k=candidate_limit,
    )
    if not hits:
        return []

    query_terms = set(tokenize_words(query))
    scored: list[tuple[float, VectorSearchHit]] = []
    for hit in hits:
        dense = max(0.0, hit.score)
        chunk_terms = set(tokenize_words(hit.content))
        if query_terms and chunk_terms:
            lexical = len(query_terms & chunk_terms) / max(1, min(len(query_terms), 8))
        else:
            lexical = 0.0
        hybrid_score = 0.65 * dense + 0.35 * lexical
        if hybrid_score > 0.01:
            scored.append((hybrid_score, hit))

    # Fallback if query terms had zero direct overlap: take highest dense matches
    if not scored:
        scored = [(max(0.0, hit.score), hit) for hit in hits]

    scored.sort(key=lambda item: item[0], reverse=True)
    selected = scored[:top_k]

    # Keep continuations of a strong match together without increasing the context budget.
    remaining = 2
    lookahead = 2 if settings.local_inference and settings.ai_mode == "openai-compatible" else 1
    selected_keys = {(h.document_id, h.chunk_index) for _s, h in selected}
    expanded: list[tuple[float, VectorSearchHit]] = []
    for idx, (score, h) in enumerate(selected):
        expanded.append((score, h))
        if idx < 2 and remaining:
            rows = (
                db.query(DocumentChunk, Document.filename)
                .join(Document, DocumentChunk.document_id == Document.id)
                .filter(
                    DocumentChunk.document_id == h.document_id,
                    DocumentChunk.page_number == h.page_number,
                    DocumentChunk.chunk_index > h.chunk_index,
                    DocumentChunk.chunk_index <= h.chunk_index + lookahead,
                    Document.status == "completed",
                )
                .order_by(DocumentChunk.chunk_index)
                .all()
            )
            for chunk, filename in rows:
                key = (chunk.document_id, chunk.chunk_index)
                if key in selected_keys:
                    continue
                continuation_score = score * 0.95 ** (chunk.chunk_index - h.chunk_index)
                expanded.append(
                    (
                        continuation_score,
                        VectorSearchHit(
                            chunk_id=chunk.id,
                            document_id=chunk.document_id,
                            filename=filename,
                            page_number=chunk.page_number,
                            chunk_index=chunk.chunk_index,
                            content=chunk.content,
                            score=continuation_score,
                        ),
                    )
                )
                selected_keys.add(key)
                remaining -= 1
                if not remaining:
                    break

    results: list[dict[str, Any]] = []
    for idx, (score, hit) in enumerate(expanded, start=1):
        excerpt = hit.content[:240].strip()
        if len(hit.content) > 240:
            excerpt += "..."
        results.append(
            {
                "source_index": idx,
                "document_id": hit.document_id,
                "filename": hit.filename,
                "page_number": hit.page_number,
                "chunk_index": hit.chunk_index,
                "score": round(float(score), 4),
                "content": hit.content,
                "excerpt": excerpt,
            }
        )
    return results


def _retrieve_chat_context(
    db: Session,
    session: ChatSession,
    question: str,
    prior_messages: list[ChatMessage],
    top_k: int | None,
    settings: Settings,
) -> tuple[list[dict[str, Any]], int]:
    rewrite_tokens = 0
    if settings.local_inference and settings.ai_mode == "openai-compatible":
        earlier_questions = [m.content for m in prior_messages if m.role == "user"]
        search_query, rewrite_tokens = rewrite_rag_query(question, earlier_questions, settings)
    else:
        search_query = contextualize_query(question, prior_messages)
    retrieved = retrieve_relevant_chunks(
        db=db,
        query=search_query,
        document_ids=list(session.document_ids or []),
        top_k=top_k or settings.top_k_chunks,
        settings=settings,
    )
    return retrieved, rewrite_tokens


def execute_chat_turn(
    db: Session,
    session: ChatSession,
    question: str,
    top_k: int | None,
    settings: Settings,
) -> tuple[ChatMessage, ChatMessage, bool]:
    """Run full multi-turn RAG cycle, persist user & assistant messages, and record metrics."""
    turn_start = time.perf_counter()

    prior_messages = (
        db.query(ChatMessage)
        .filter(ChatMessage.session_id == session.id)
        .order_by(ChatMessage.id)
        .all()
    )

    user_msg = ChatMessage(
        session_id=session.id,
        role="user",
        content=question,
        citations=[],
        follow_up_questions=[],
        latency_ms=0.0,
        model_used="user",
        tokens_used=0,
        estimated_cost_usd=0.0,
    )
    db.add(user_msg)
    db.flush()

    retrieved, rewrite_tokens = _retrieve_chat_context(
        db, session, question, prior_messages, top_k, settings
    )

    history_dicts = [{"role": m.role, "content": m.content} for m in prior_messages[-6:]]
    rag_res = generate_grounded_rag_answer(
        question=question,
        history=history_dicts,
        contexts=retrieved,
        settings=settings,
    )
    tokens_used = rag_res.tokens_used + rewrite_tokens

    citations_payload = [
        {
            "source_index": c["source_index"],
            "document_id": c["document_id"],
            "filename": c["filename"],
            "page_number": c["page_number"],
            "chunk_index": c["chunk_index"],
            "score": c["score"],
            "excerpt": c["excerpt"],
        }
        for c in retrieved
    ]

    latency_ms = round((time.perf_counter() - turn_start) * 1000, 2)
    assistant_msg = ChatMessage(
        session_id=session.id,
        role="assistant",
        content=rag_res.answer,
        citations=citations_payload,
        follow_up_questions=rag_res.follow_up_questions,
        latency_ms=latency_ms,
        model_used=rag_res.model_used,
        tokens_used=tokens_used,
        estimated_cost_usd=rag_res.estimated_cost_usd,
    )
    db.add(assistant_msg)

    # Auto-title untitled session on first turn
    if session.title == "Document Chat" and not prior_messages:
        session.title = question[:60].strip()

    target_doc_id = session.document_ids[0] if len(session.document_ids) == 1 else None
    db.add(
        ProcessingMetric(
            document_id=target_doc_id,
            stage="rag_query",
            status="completed",
            duration_ms=latency_ms,
            chunks_created=len(retrieved),
            tokens_used=tokens_used,
            estimated_cost_usd=rag_res.estimated_cost_usd,
        )
    )
    db.commit()
    db.refresh(user_msg)
    db.refresh(assistant_msg)
    return user_msg, assistant_msg, rag_res.cached


def execute_chat_turn_stream(
    db: Session,
    session: ChatSession,
    question: str,
    top_k: int | None,
    settings: Settings,
) -> Iterator[tuple[str, Any]]:
    """Run multi-turn RAG cycle while streaming LLM tokens live, then persist messages & metrics."""
    turn_start = time.perf_counter()

    prior_messages = (
        db.query(ChatMessage)
        .filter(ChatMessage.session_id == session.id)
        .order_by(ChatMessage.id)
        .all()
    )

    user_msg = ChatMessage(
        session_id=session.id,
        role="user",
        content=question,
        citations=[],
        follow_up_questions=[],
        latency_ms=0.0,
        model_used="user",
        tokens_used=0,
        estimated_cost_usd=0.0,
    )
    db.add(user_msg)
    db.flush()

    retrieved, rewrite_tokens = _retrieve_chat_context(
        db, session, question, prior_messages, top_k, settings
    )

    history_dicts = [{"role": m.role, "content": m.content} for m in prior_messages[-6:]]
    citations_payload = [
        {
            "source_index": c["source_index"],
            "document_id": c["document_id"],
            "filename": c["filename"],
            "page_number": c["page_number"],
            "chunk_index": c["chunk_index"],
            "score": c["score"],
            "excerpt": c["excerpt"],
        }
        for c in retrieved
    ]

    rag_res = None
    for event_type, data in stream_grounded_rag_answer(
        question=question,
        history=history_dicts,
        contexts=retrieved,
        settings=settings,
    ):
        if event_type == "token":
            yield ("token", data)
        elif event_type == "result":
            rag_res = data

    if rag_res is None:
        return

    tokens_used = rag_res.tokens_used + rewrite_tokens
    latency_ms = round((time.perf_counter() - turn_start) * 1000, 2)
    assistant_msg = ChatMessage(
        session_id=session.id,
        role="assistant",
        content=rag_res.answer,
        citations=citations_payload,
        follow_up_questions=rag_res.follow_up_questions,
        latency_ms=latency_ms,
        model_used=rag_res.model_used,
        tokens_used=tokens_used,
        estimated_cost_usd=rag_res.estimated_cost_usd,
    )
    db.add(assistant_msg)

    if session.title == "Document Chat" and not prior_messages:
        session.title = question[:60].strip()

    target_doc_id = session.document_ids[0] if len(session.document_ids) == 1 else None
    db.add(
        ProcessingMetric(
            document_id=target_doc_id,
            stage="rag_query",
            status="completed",
            duration_ms=latency_ms,
            chunks_created=len(retrieved),
            tokens_used=tokens_used,
            estimated_cost_usd=rag_res.estimated_cost_usd,
        )
    )
    db.commit()
    db.refresh(user_msg)
    db.refresh(assistant_msg)
    yield ("done", (user_msg, assistant_msg, rag_res.cached))
