"""
Deterministic checks for chunking, embedding prefixes, batching, chunk
storage, and the chat-model fallback. No network or database access.

Run: venv/bin/python test_embedding_batching.py
"""
import asyncio

from app.services import embedding
from app.services.chunking import CHUNKER_VERSION, Chunk, chunk_document, count_words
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
    assert (
        embedding.format_chunk_for_embedding(Chunk("line one\n\nline two", "Guide > Step 1"), "T")
        == "title: T | text: Guide > Step 1: line one line two"
    )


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
        result = asyncio.run(embedding.embed_documents([Chunk(f"c{i}") for i in range(250)], "T", batch_pause_seconds=0))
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
        asyncio.run(embedding.embed_documents([Chunk("a"), Chunk("b")], batch_pause_seconds=0))
    except ValueError:
        pass
    else:
        raise AssertionError("expected ValueError on embedding count mismatch")
    finally:
        gemini_service.embed_batch = original


def test_chunk_and_embed_item_stores_text_section_and_versions() -> None:
    seen_inputs = []

    def fake(texts):
        seen_inputs.extend(texts)
        return [[0.1, 0.2] for _ in texts]

    collection = FakeChunksCollection([{"item_id": "i1", "text": "old"}, {"item_id": "other", "text": "keep"}])
    # 12 paragraphs of 4 sentences x 25 words. Chunk 0 holds paragraphs 0-3;
    # later chunks start with the last two sentences (50 words) of the
    # previous chunk, then three more paragraphs.
    text = "# Intro\n\n" + "\n\n".join(
        " ".join(f"W{p}x{s} " + " ".join(["word"] * 23) + " end." for s in range(4))
        for p in range(12)
    )
    original = _patch_embed_batch(fake)
    try:
        count = asyncio.run(embedding.chunk_and_embed_item(collection, "i1", "u1", text, "Title"))
    finally:
        gemini_service.embed_batch = original

    assert count == 4
    assert collection.calls == ["delete", "insert"]
    stored = [d for d in collection.docs if d["item_id"] == "i1"]
    assert [d["chunk_index"] for d in stored] == [0, 1, 2, 3]
    assert all(d["embedding_model"] == GEMINI_MODEL_EMBEDDING for d in stored)
    assert all(d["chunker"] == CHUNKER_VERSION for d in stored)
    assert all(d["owner_id"] == "u1" for d in stored)
    assert all(d["section"] == "Intro" for d in stored)
    # Stored text has no prefix or heading; only the embedding input does.
    assert stored[0]["text"].startswith("W0x0 ")
    assert seen_inputs[0].startswith("title: Title | text: Intro: W0x0 ")
    # Overlap: chunk 1 starts with the last two sentences of chunk 0.
    assert stored[1]["text"].startswith("W3x2 ")
    assert stored[0]["text"].endswith(stored[1]["text"].split("\n\n")[0])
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


ARTICLE = """# AI Evals Guide

Dear subscribers, today a [practical guide](https://example.com/x?utm=1) on evals.

![diagram](https://img.example.com/a.png)

---

## Why evals matter

""" + "\n\n".join(
    f"Paragraph {p} explains point {p} in detail. " + " ".join(["filler"] * 80) + " end."
    for p in range(6)
) + """

## Step 1: Write a prompt

""" + "\n\n".join(
    f"Prompt paragraph {p}. " + " ".join(["prompt"] * 90) + "." for p in range(5)
)


def test_chunks_follow_headings_and_strip_link_noise() -> None:
    chunks = chunk_document(ARTICLE)
    assert chunks[0].section == "AI Evals Guide"
    assert "practical guide on evals" in chunks[0].text
    assert "http" not in " ".join(c.text for c in chunks)
    assert "---" not in chunks[0].text and "diagram" in chunks[0].text
    sections = [c.section for c in chunks]
    assert "AI Evals Guide > Why evals matter" in sections
    assert "AI Evals Guide > Step 1: Write a prompt" in sections
    # The Step 1 section starts its own chunk instead of trailing an earlier one.
    step = next(c for c in chunks if c.section.endswith("Write a prompt"))
    assert step.text.startswith("Prompt paragraph 0.")
    # Chunks end at paragraph boundaries.
    assert all(c.text.rstrip().endswith(".") for c in chunks)


def test_chunk_sizes_stay_near_target() -> None:
    chunks = chunk_document(ARTICLE * 4)
    sizes = [count_words(c.text) for c in chunks]
    assert max(sizes) <= 500, sizes


def test_transcript_split_at_sentences_not_mid_sentence() -> None:
    # Transcripts break "paragraphs" on time, often mid-sentence.
    sentences = [f"Sentence number {i} talks about topic {i % 7} for a while." for i in range(300)]
    text = ""
    for i, sentence in enumerate(sentences):
        words = sentence.split()
        if i % 9 == 4:  # a time-based break in the middle of a sentence
            text += " ".join(words[:3]) + "\n\n" + " ".join(words[3:]) + " "
        else:
            text += sentence + " "
    chunks = chunk_document(text)
    assert len(chunks) > 3
    for c in chunks:
        assert c.text.startswith("Sentence number"), c.text[:40]
        assert c.text.rstrip().endswith("while."), c.text[-40:]


def test_short_and_empty_texts() -> None:
    assert chunk_document("") == []
    assert chunk_document("   \n ") == []
    only = chunk_document("A short note about something.")
    assert [c.text for c in only] == ["A short note about something."]


def test_tiny_last_chunk_is_merged() -> None:
    text = "\n\n".join(" ".join(["word"] * 99) + "." for _ in range(4)) + "\n\nTail."
    chunks = chunk_document(text)
    assert not chunks[-1].text == "Tail."
    assert chunks[-1].text.endswith("Tail.")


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


def test_embed_batch_sends_one_content_per_text() -> None:
    # google-genai 3.x merges a bare list of strings into ONE embedding, which
    # silently broke chunk storage for new saves. Each text must be its own Content.
    from google.genai import types

    class FakeEmbedModels:
        def __init__(self):
            self.contents = None

        def embed_content(self, model, contents):
            self.contents = contents
            values = [type("E", (), {"values": [float(i)]})() for i in range(len(contents))]
            return type("R", (), {"embeddings": values})()

    fake = FakeEmbedModels()
    original_client = gemini_service._client
    original_configured = getattr(gemini_service, "_is_configured", False)
    gemini_service._client = type("Client", (), {"models": fake})()
    gemini_service._is_configured = True
    try:
        result = gemini_service.embed_batch(["first chunk", "second chunk", "third chunk"])
    finally:
        gemini_service._client = original_client
        gemini_service._is_configured = original_configured

    assert result == [[0.0], [1.0], [2.0]]
    assert all(isinstance(c, types.Content) and len(c.parts) == 1 for c in fake.contents)
    assert [c.parts[0].text for c in fake.contents] == ["first chunk", "second chunk", "third chunk"]


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for test in tests:
        test()
        print(f"PASS {test.__name__}")
    print(f"{len(tests)} passed")
