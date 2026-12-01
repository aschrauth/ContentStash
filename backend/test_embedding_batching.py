"""
Deterministic checks for embedding prefixes, batching, chunk storage, and
the chat-model fallback. No network or database access.

Run: venv/bin/python test_embedding_batching.py
"""
import asyncio

from app.services import embedding
from app.services.gemini import (
    GEMINI_MODEL_EMBEDDING,
    GeminiAPIError,
    gemini_service,
)


class FakeChunksCollection:
    def __init__(self, existing=None):
        self.docs = list(existing or [])
        self.calls = []

    async def delete_many(self, query):
        self.calls.append("delete")
        self.docs = [d for d in self.docs if d["item_id"] != query["item_id"]]

    async def insert_many(self, docs):
        self.calls.append("insert")
        self.docs.extend(docs)


def _patch_embed_batch(fn):
    original = gemini_service.embed_batch
    gemini_service.embed_batch = fn
    return original


def test_prefixes() -> None:
    assert embedding.format_document_for_embedding("body", "My Title") == "title: My Title | text: body"
    assert embedding.format_document_for_embedding("body") == "title: none | text: body"
    assert embedding.format_query_for_embedding("what is x") == "task: search result | query: what is x"


def test_resolve_embedding_title() -> None:
    url = "https://example.com/a"
    assert embedding.resolve_embedding_title(None, url) is None
    assert embedding.resolve_embedding_title("   ", url) is None
    assert embedding.resolve_embedding_title(url, url) is None
    assert embedding.resolve_embedding_title("  A\n Title ", url) == "A Title"


def test_embed_documents_splits_into_batches_of_100() -> None:
    sizes = []

    def fake(texts):
        sizes.append(len(texts))
        assert all(t.startswith("title: T | text: ") for t in texts)
        return [[float(len(sizes))] for _ in texts]

    original = _patch_embed_batch(fake)
    try:
        result = asyncio.run(embedding.embed_documents([f"c{i}" for i in range(250)], "T", batch_pause_seconds=0))
    finally:
        gemini_service.embed_batch = original

    assert sizes == [100, 100, 50]
    assert len(result) == 250
    assert result[0] == [1.0] and result[150] == [2.0] and result[249] == [3.0]


def test_long_items_split_under_token_cap() -> None:
    # 54 chunks of 500 words, like the largest saved item (~37k tokens).
    chunk = " ".join(["word"] * 500)
    inputs = [embedding.format_document_for_embedding(chunk, "T")] * 54
    batches = embedding.split_into_batches(inputs)
    assert len(batches) == 2
    assert sum(len(b) for b in batches) == 54
    for batch in batches:
        assert sum(embedding.estimate_embedding_tokens(t) for t in batch) <= embedding.EMBED_MAX_TOKENS_PER_BATCH


def test_embed_documents_rejects_short_batch() -> None:
    original = _patch_embed_batch(lambda texts: [[0.0]] * (len(texts) - 1))
    try:
        asyncio.run(embedding.embed_documents(["a", "b"], batch_pause_seconds=0))
    except ValueError:
        pass
    else:
        raise AssertionError("expected ValueError on embedding count mismatch")
    finally:
        gemini_service.embed_batch = original


def test_chunk_and_embed_item_stores_raw_text_and_model() -> None:
    seen_inputs = []

    def fake(texts):
        seen_inputs.extend(texts)
        return [[0.1, 0.2] for _ in texts]

    collection = FakeChunksCollection([{"item_id": "i1", "text": "old"}, {"item_id": "other", "text": "keep"}])
    text = " ".join(f"w{i}" for i in range(1200))  # 3 chunks of 500 words with 75 overlap
    original = _patch_embed_batch(fake)
    try:
        count = asyncio.run(embedding.chunk_and_embed_item(collection, "i1", "u1", text, "Title"))
    finally:
        gemini_service.embed_batch = original

    assert count == 3
    assert collection.calls == ["delete", "insert"]
    stored = [d for d in collection.docs if d["item_id"] == "i1"]
    assert [d["chunk_index"] for d in stored] == [0, 1, 2]
    assert all(d["embedding_model"] == GEMINI_MODEL_EMBEDDING for d in stored)
    assert all(d["owner_id"] == "u1" for d in stored)
    # Stored text has no prefix; only the embedding input does.
    assert stored[0]["text"].startswith("w0 ")
    assert seen_inputs[0].startswith("title: Title | text: w0 ")
    assert any(d["item_id"] == "other" for d in collection.docs)


def test_failed_embedding_keeps_existing_chunks() -> None:
    def fail(texts):
        raise GeminiAPIError("boom")

    collection = FakeChunksCollection([{"item_id": "i1", "text": "old"}])
    original = _patch_embed_batch(fail)
    try:
        asyncio.run(embedding.chunk_and_embed_item(collection, "i1", "u1", "some words here", None))
    except GeminiAPIError:
        pass
    else:
        raise AssertionError("expected GeminiAPIError")
    finally:
        gemini_service.embed_batch = original

    assert collection.calls == []
    assert collection.docs == [{"item_id": "i1", "text": "old"}]


class _FakeModels:
    def __init__(self, behaviour):
        self.behaviour = behaviour  # model -> exception or text
        self.calls = []

    def generate_content(self, model, contents, config=None):
        self.calls.append((model, config.http_options.timeout if config and config.http_options else None))
        result = self.behaviour[model]
        if isinstance(result, Exception):
            raise result
        return type("Resp", (), {"text": result})()


def _with_fake_client(behaviour, fn):
    fake = _FakeModels(behaviour)
    original_client = gemini_service._client
    original_configured = getattr(gemini_service, "_is_configured", False)
    original_cooldowns = dict(gemini_service._cooldown_until)
    gemini_service._client = type("Client", (), {"models": fake})()
    gemini_service._is_configured = True
    gemini_service._cooldown_until.clear()
    try:
        return fn(fake)
    finally:
        gemini_service._client = original_client
        gemini_service._is_configured = original_configured
        gemini_service._cooldown_until.clear()
        gemini_service._cooldown_until.update(original_cooldowns)


def test_primary_model_answers_with_short_timeout() -> None:
    def run(fake):
        assert gemini_service.generate_content_with_fallback("p", model="primary", fallback_model="backup") == "best"
        assert fake.calls == [("primary", 10_000)]

    _with_fake_client({"primary": "best", "backup": "ok"}, run)


def test_fallback_is_immediate_and_primary_cools_down() -> None:
    def run(fake):
        first = gemini_service.generate_content_with_fallback("p", model="primary", fallback_model="backup")
        second = gemini_service.generate_content_with_fallback("p", model="primary", fallback_model="backup")
        assert first == second == "ok"
        # One primary attempt (no retry), then the cooldown skips it.
        assert [m for m, _ in fake.calls] == ["primary", "backup", "backup"]

    _with_fake_client({"primary": GeminiAPIError("503 UNAVAILABLE"), "backup": "ok"}, run)


def test_primary_is_retried_after_cooldown() -> None:
    def run(fake):
        gemini_service.generate_content_with_fallback("p", model="primary", fallback_model="backup")
        gemini_service._cooldown_until["primary"] = 0.0  # cooldown expired
        fake.behaviour["primary"] = "best"
        assert gemini_service.generate_content_with_fallback("p", model="primary", fallback_model="backup") == "best"
        assert "primary" not in gemini_service._cooldown_until

    _with_fake_client({"primary": TimeoutError("read timeout"), "backup": "ok"}, run)


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for test in tests:
        test()
        print(f"PASS {test.__name__}")
    print(f"{len(tests)} passed")
