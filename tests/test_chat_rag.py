from types import SimpleNamespace

from app.services import ai_provider


def test_single_doc_rag_chat_and_multi_turn_context(client):
    handbook = (
        "Vault Operations Handbook.\n\n"
        "Backup Schedule: Database snapshots execute every 6 hours using encrypted storage.\n\n"
        "Backup Retention Policy: Encrypted database snapshots are retained for 90 days before archival."
    ).encode("utf-8")

    doc_id = client.post(
        "/api/v1/documents/upload",
        files={"file": ("ops_handbook.txt", handbook, "text/plain")},
    ).json()["id"]

    sess_res = client.post(
        "/api/v1/chat/sessions",
        json={"document_ids": [doc_id]},
    )
    assert sess_res.status_code == 201
    session_id = sess_res.json()["id"]

    # Turn 1
    turn1 = client.post(
        f"/api/v1/chat/sessions/{session_id}/messages",
        json={"question": "How often do database backup snapshots execute?"},
    )
    assert turn1.status_code == 200
    msg1 = turn1.json()["assistant_message"]
    assert "6 hours" in msg1["content"]
    assert "[Source 1]" in msg1["content"]
    assert len(msg1["citations"]) >= 1
    assert msg1["citations"][0]["filename"] == "ops_handbook.txt"
    assert len(msg1["follow_up_questions"]) >= 1

    # Turn 2: Short pronoun follow-up relying on multi-turn context
    turn2 = client.post(
        f"/api/v1/chat/sessions/{session_id}/messages",
        json={"question": "How long are they retained?"},
    )
    assert turn2.status_code == 200
    msg2 = turn2.json()["assistant_message"]
    assert "90 days" in msg2["content"]

    # Verify full session history persisted (2 user + 2 assistant = 4 messages)
    history = client.get(f"/api/v1/chat/sessions/{session_id}").json()
    assert len(history["messages"]) == 4
    assert history["title"] != "Document Chat"


def test_multi_document_chat_and_sse_streaming(client):
    d1 = client.post(
        "/api/v1/documents/upload",
        files={
            "file": (
                "sla_terms.txt",
                b"Enterprise SLA guarantees 99.95% uptime and 15-minute incident response.",
                "text/plain",
            )
        },
    ).json()["id"]
    d2 = client.post(
        "/api/v1/documents/upload",
        files={
            "file": (
                "pricing_tiers.txt",
                b"Pro Plan costs $49 per seat monthly and includes 500GB of vault storage.",
                "text/plain",
            )
        },
    ).json()["id"]

    # Vault-wide multi-doc session
    session_id = client.post(
        "/api/v1/chat/sessions",
        json={"title": "SLA & Pricing QA", "document_ids": [d1, d2]},
    ).json()["id"]

    with client.stream(
        "POST",
        f"/api/v1/chat/sessions/{session_id}/messages/stream",
        json={"question": "What is the Pro Plan seat price and SLA uptime guarantee?"},
    ) as stream_res:
        assert stream_res.status_code == 200
        assert "text/event-stream" in stream_res.headers["content-type"]
        body = "".join(stream_res.iter_text())
        assert "event: token" in body
        assert "event: done" in body

    sessions = client.get("/api/v1/chat/sessions").json()
    assert any(s["id"] == session_id for s in sessions)


def test_off_topic_questions_are_declined_without_outside_knowledge(client):
    doc_id = client.post(
        "/api/v1/documents/upload",
        files={
            "file": (
                "vault_policy.txt",
                b"Vault retention policy requires encrypted backups every 6 hours.",
                "text/plain",
            )
        },
    ).json()["id"]

    session_id = client.post(
        "/api/v1/chat/sessions",
        json={"document_ids": [doc_id]},
    ).json()["id"]

    for off_topic in ["What is the capital of France?", "Can you write code for LCA?"]:
        res = client.post(
            f"/api/v1/chat/sessions/{session_id}/messages",
            json={"question": off_topic},
        )
        assert res.status_code == 200
        answer = res.json()["assistant_message"]["content"]
        assert "help you with something else" in answer.lower()
        assert "paris" not in answer.lower()


def test_multi_chunk_section_expands_adjacent_chunk(client):
    # Create a document whose single page spans multiple chunks (~1600 chars > 900 chunk size)
    section_text = (
        "Bonus Points Overview:\n"
        + ("Advanced AI Features include multi-document chat and sentiment analysis. " * 14)
        + "\nTechnical Excellence includes SSE streaming, WebSocket updates, and Redis caching.\n"
        + "Production Readiness includes cost tracking, rate limiting, and quota management."
    ).encode("utf-8")

    doc_id = client.post(
        "/api/v1/documents/upload",
        files={"file": ("bonus_spec.txt", section_text, "text/plain")},
    ).json()["id"]

    session_id = client.post(
        "/api/v1/chat/sessions",
        json={"document_ids": [doc_id]},
    ).json()["id"]

    res = client.post(
        f"/api/v1/chat/sessions/{session_id}/messages",
        json={"question": "What is listed under Bonus Points?", "top_k": 1},
    )
    assert res.status_code == 200
    citations = res.json()["assistant_message"]["citations"]
    combined = " ".join(c["excerpt"] for c in citations)
    assert len(citations) >= 2
    assert "Bonus Points" in combined or "Technical Excellence" in combined


def test_local_chat_retrieves_background_after_topic_change(client, monkeypatch):
    evidence = "Earlier batch engines wrote intermediate results to disk between jobs."
    documents = [
        ("background.txt", f"{evidence} The Nova engine reuses intermediate datasets in memory."),
        ("recovery.txt", "Replicas recover lost partitions after hardware failures by replaying the lineage."),
    ]
    document_ids = [
        client.post(
            "/api/v1/documents/upload",
            files={"file": (name, text.encode(), "text/plain")},
        ).json()["id"]
        for name, text in documents
    ]
    session_id = client.post(
        "/api/v1/chat/sessions", json={"document_ids": document_ids}
    ).json()["id"]
    url = f"/api/v1/chat/sessions/{session_id}/messages"
    previous_question = "How do replicas recover lost partitions?"
    assert client.post(url, json={"question": previous_question}).status_code == 200

    question = "What was there before Nova? What were the pitfalls? Why was Nova introduced?"
    rewritten = "Earlier batch engines wrote intermediate results to disk between jobs Nova in memory"

    def complete(**kwargs):
        messages = kwargs["messages"]
        if "response_format" not in kwargs:
            assert question in messages[-1]["content"]
            assert previous_question in messages[-1]["content"]
            text, tokens = rewritten, 17
        else:
            assert evidence in messages[-1]["content"]
            assert messages[-1]["content"].endswith(question)
            text, tokens = '{"answer":"Earlier engines wrote to disk [Source 1]."}', 24
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=text))],
            usage=SimpleNamespace(total_tokens=tokens),
        )

    def embed(*, input, **kwargs):
        return SimpleNamespace(
            data=[SimpleNamespace(embedding=ai_provider.local_embed_text(text)) for text in input],
            usage=SimpleNamespace(total_tokens=5),
        )

    monkeypatch.setenv("OPENAI_BASE_URL", "http://127.0.0.1:8001/v1")
    monkeypatch.setenv("LOCAL_INFERENCE", "true")
    monkeypatch.setattr(
        ai_provider,
        "build_llm_client",
        lambda settings: SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=complete)),
            embeddings=SimpleNamespace(create=embed),
        ),
    )

    response = client.post(url, json={"question": question, "top_k": 1})
    assert response.status_code == 200
    answer = response.json()["assistant_message"]
    assert answer["citations"][0]["filename"] == "background.txt"
    assert answer["tokens_used"] == 41

