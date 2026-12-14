import httpx
import pytest
from openai import APIStatusError, RateLimitError

from app.core.config import Settings
from app.services.ai_provider import AIProviderError, _call_provider, _parse_json_object, build_llm_client


def test_openrouter_settings_and_client_headers(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test-key")
    monkeypatch.setenv("OPENROUTER_CHAT_MODEL", "openai/gpt-4o")
    monkeypatch.setenv("OPENROUTER_SITE_URL", "http://127.0.0.1:8000")
    monkeypatch.setenv("OPENROUTER_SITE_NAME", "Vault AI")

    settings = Settings()
    assert settings.has_llm is True
    assert settings.ai_mode == "openrouter"
    assert settings.active_chat_model == "openai/gpt-4o"
    assert settings.active_embedding_model == "openai/text-embedding-3-small"

    client = build_llm_client(settings)
    assert "openrouter.ai/api/v1" in str(client.base_url)
    assert client.default_headers["HTTP-Referer"] == "http://127.0.0.1:8000"
    assert client.default_headers["X-Title"] == "Vault AI"


def test_parse_fenced_and_plain_json():
    fenced = '```json\n{"answer": "Grounded response [Source 1].", "follow_up_questions": ["Next?"]}\n```'
    parsed = _parse_json_object(fenced)
    assert parsed["answer"] == "Grounded response [Source 1]."
    assert parsed["follow_up_questions"] == ["Next?"]


def test_local_compatible_endpoint_without_api_key():
    settings = Settings(
        _env_file=None, OPENROUTER_API_KEY="", OPENAI_API_KEY="",
        OPENAI_BASE_URL="http://127.0.0.1:8001/v1",
        OPENAI_CHAT_MODEL="openai/gpt-oss-20b",
        OPENAI_EMBEDDING_MODEL="sentence-transformers/all-MiniLM-L6-v2",
    )
    assert settings.has_llm
    assert settings.ai_mode == "openai-compatible"
    assert settings.active_chat_model == "openai/gpt-oss-20b"
    assert settings.active_embedding_model == "sentence-transformers/all-MiniLM-L6-v2"
    with build_llm_client(settings) as local:
        assert str(local.base_url) == "http://127.0.0.1:8001/v1/"


def test_local_embeddings_use_learned_provider_and_zero_cost(client, monkeypatch):
    from types import SimpleNamespace
    import app.services.ai_provider as provider

    calls = []

    def create(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(
            data=[SimpleNamespace(embedding=[0.6, 0.8])],
            usage=SimpleNamespace(total_tokens=5, cost=99),
        )

    fake = SimpleNamespace(embeddings=SimpleNamespace(create=create))
    monkeypatch.setattr(provider, "build_llm_client", lambda settings: fake)
    settings = Settings(
        _env_file=None, OPENAI_BASE_URL="http://127.0.0.1:8001/v1", LOCAL_INFERENCE=True,
    )
    vectors, tokens, cost = provider.embed_texts(["A local learned embedding."], settings)
    assert vectors == [[0.6, 0.8]]
    assert tokens == 5
    assert cost == 0
    assert calls[0]["encoding_format"] == "float"
    provider.embed_texts(["A local learned embedding."], settings)
    assert len(calls) == 1
    other_endpoint = settings.model_copy(update={"openai_base_url": "http://127.0.0.1:8002/v1"})
    provider.embed_texts(["A local learned embedding."], other_endpoint)
    assert len(calls) == 2


def test_local_chat_budget_and_zero_cost(client, monkeypatch):
    from types import SimpleNamespace
    import app.services.ai_provider as provider

    calls = []

    def create(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content='{"summary":"Local summary."}'))],
            usage=SimpleNamespace(total_tokens=42, cost=99),
        )

    fake = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    monkeypatch.setattr(provider, "build_llm_client", lambda settings: fake)
    settings = Settings(
        _env_file=None, OPENAI_BASE_URL="http://127.0.0.1:8001/v1",
        LOCAL_INFERENCE=True, CHAT_MAX_TOKENS=4096,
    )
    result = provider.generate_document_insights("RDD lineage permits recovery.", settings)
    assert result.summary == "Local summary."
    assert result.estimated_cost_usd == 0
    assert calls[0]["max_tokens"] == 4096


def test_provider_token_exhaustion_returns_clear_error(client, monkeypatch):
    import httpx
    from openai import APIStatusError
    import app.services.ai_provider as ai_prov

    doc_id = client.post(
        "/api/v1/documents/upload",
        files={"file": ("tokens.txt", b"Vault AI document content for token error test.", "text/plain")},
    ).json()["id"]
    sess_id = client.post("/api/v1/chat/sessions", json={"document_ids": [doc_id]}).json()["id"]

    class _FakeCompletions:
        def create(self, **_kwargs):
            req = httpx.Request("POST", "https://openrouter.ai/api/v1/chat/completions")
            resp = httpx.Response(402, request=req)
            raise APIStatusError(
                "Error code: 402 - This request would exceed your available credits.",
                response=resp,
                body=None,
            )

    class _FakeEmbeddings:
        def create(self, **_kwargs):
            class _Item:
                embedding = [0.1] * 256

            class _Usage:
                total_tokens = 10
                cost = 0.0

            class _Resp:
                data = [_Item()]
                usage = _Usage()

            return _Resp()

    class _FakeClient:
        chat = type("_Chat", (), {"completions": _FakeCompletions()})()
        embeddings = _FakeEmbeddings()

    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test")
    monkeypatch.setattr(ai_prov, "build_llm_client", lambda _s: _FakeClient())

    res = client.post(
        f"/api/v1/chat/sessions/{sess_id}/messages",
        json={"question": "Summarize this document"},
    )
    assert res.status_code == 402
    assert "payment or request-budget rejection" in res.json()["detail"].lower()
    assert "This request would exceed your available credits." in res.json()["detail"]


@pytest.mark.parametrize(
    "upstream_status, exception_type, message, expected_status",
    [
        (402, APIStatusError, "Requested tokens exceed this API key's budget.", 402),
        (429, RateLimitError, "Requests per minute exceeded. Retry in 30 seconds.", 429),
        (400, APIStatusError, "Invalid max_tokens: exceeds model context limit.", 502),
        (503, APIStatusError, "Provider capacity limit reached.", 502),
    ],
)
def test_provider_errors_preserve_reason_and_classification(
    upstream_status, exception_type, message, expected_status,
):
    request = httpx.Request("POST", "https://example.test/chat/completions")
    response = httpx.Response(upstream_status, request=request)

    def fail():
        raise exception_type(
            "Generic SDK error",
            response=response,
            body={"error": {"message": message}},
        )

    with pytest.raises(AIProviderError) as caught:
        _call_provider(fail)

    assert caught.value.status_code == expected_status
    assert message in caught.value.detail
    assert "exhausted" not in caught.value.detail


def test_sse_stream_uses_live_llm_streaming_and_persists(client, monkeypatch):
    import json
    import app.services.ai_provider as ai_prov

    doc_id = client.post(
        "/api/v1/documents/upload",
        files={
            "file": (
                "stream_doc.txt",
                b"Vault SLA guarantees 99.95% uptime with 15-minute incident response.",
                "text/plain",
            )
        },
    ).json()["id"]
    sess_id = client.post("/api/v1/chat/sessions", json={"document_ids": [doc_id]}).json()["id"]

    captured_kwargs = {}

    class _Delta:
        def __init__(self, content):
            self.content = content

    class _Choice:
        def __init__(self, content):
            self.delta = _Delta(content)

    class _Usage:
        total_tokens = 42
        cost = 0.00012

    class _Chunk:
        def __init__(self, content=None, usage=None):
            self.choices = [_Choice(content)] if content is not None else []
            self.usage = usage

    class _FakeCompletions:
        def create(self, **kwargs):
            captured_kwargs.update(kwargs)
            return iter(
                [
                    _Chunk("Vault SLA "),
                    _Chunk("guarantees 99.95% uptime "),
                    _Chunk("[Source 1]."),
                    _Chunk(usage=_Usage()),
                ]
            )

    class _FakeEmbeddings:
        def create(self, **_kwargs):
            class _Item:
                embedding = [0.1] * 256

            class _EmbUsage:
                total_tokens = 5
                cost = 0.0

            return type("_Resp", (), {"data": [_Item()], "usage": _EmbUsage()})()

    class _FakeClient:
        chat = type("_Chat", (), {"completions": _FakeCompletions()})()
        embeddings = _FakeEmbeddings()

    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test")
    monkeypatch.setattr(ai_prov, "build_llm_client", lambda _s: _FakeClient())

    with client.stream(
        "POST",
        f"/api/v1/chat/sessions/{sess_id}/messages/stream",
        json={"question": "What uptime does Vault SLA guarantee?"},
    ) as res:
        assert res.status_code == 200
        assert "text/event-stream" in res.headers["content-type"]
        raw = "".join(res.iter_text())

    assert captured_kwargs.get("stream") is True
    assert "response_format" not in captured_kwargs

    token_deltas = []
    done_payload = None
    for frame in raw.strip().split("\n\n"):
        lines = frame.strip().splitlines()
        event_name = lines[0].replace("event:", "").strip()
        data = json.loads(lines[1].replace("data:", "", 1).strip())
        if event_name == "token":
            token_deltas.append(data["delta"])
        elif event_name == "done":
            done_payload = data

    assert token_deltas == ["Vault SLA ", "guarantees 99.95% uptime ", "[Source 1]."]
    assert done_payload is not None
    assert done_payload["cached"] is False
    assert done_payload["message"]["content"] == "Vault SLA guarantees 99.95% uptime [Source 1]."
    assert done_payload["message"]["tokens_used"] == 42
    assert len(done_payload["message"]["citations"]) >= 1
    assert len(done_payload["message"]["follow_up_questions"]) >= 1

    history = client.get(f"/api/v1/chat/sessions/{sess_id}").json()
    assert len(history["messages"]) == 2
    assert history["messages"][1]["content"] == "Vault SLA guarantees 99.95% uptime [Source 1]."


def test_sse_stream_emits_error_event_on_midstream_provider_failure(client, monkeypatch):
    import json
    import app.services.ai_provider as ai_prov

    doc_id = client.post(
        "/api/v1/documents/upload",
        files={"file": ("err_doc.txt", b"Vault error handling test document.", "text/plain")},
    ).json()["id"]
    sess_id = client.post("/api/v1/chat/sessions", json={"document_ids": [doc_id]}).json()["id"]

    class _FailingStream:
        def __iter__(self):
            return self

        def __next__(self):
            req = httpx.Request("POST", "https://openrouter.ai/api/v1/chat/completions")
            resp = httpx.Response(429, request=req)
            raise RateLimitError(
                "Rate limit hit mid-stream",
                response=resp,
                body={"error": {"message": "Rate limit hit mid-stream"}},
            )

    class _FakeCompletions:
        def create(self, **_kwargs):
            return _FailingStream()

    class _FakeEmbeddings:
        def create(self, **_kwargs):
            class _Item:
                embedding = [0.1] * 256

            class _EmbUsage:
                total_tokens = 5
                cost = 0.0

            return type("_Resp", (), {"data": [_Item()], "usage": _EmbUsage()})()

    class _FakeClient:
        chat = type("_Chat", (), {"completions": _FakeCompletions()})()
        embeddings = _FakeEmbeddings()

    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test")
    monkeypatch.setattr(ai_prov, "build_llm_client", lambda _s: _FakeClient())

    with client.stream(
        "POST",
        f"/api/v1/chat/sessions/{sess_id}/messages/stream",
        json={"question": "Summarize error handling"},
    ) as res:
        assert res.status_code == 200
        raw = "".join(res.iter_text())

    assert "event: error" in raw
    err_frame = [f for f in raw.strip().split("\n\n") if f.startswith("event: error")][0]
    err_data = json.loads(err_frame.splitlines()[1].replace("data:", "", 1).strip())
    assert err_data["status_code"] == 429
    assert "Rate limit hit mid-stream" in err_data["detail"]

    # Transaction rolled back cleanly so no partial messages were persisted
    history = client.get(f"/api/v1/chat/sessions/{sess_id}").json()
    assert history["messages"] == []
