"""
Embedding helpers shared by item processing, migrations, and RAG search.

gemini-embedding-2 does not accept a task_type. Instead it expects the task
to be described by a text prefix:
  - documents: "title: {title} | text: {content}"  ("title: none" if unknown)
  - queries:   "task: search result | query: {content}"

Only the embedding input is prefixed. The stored chunk text stays unchanged.
"""

import asyncio
import logging
from datetime import datetime
from typing import List, Optional

from app.services.chunking import chunk_text
from app.services.gemini import GEMINI_MODEL_EMBEDDING, gemini_service

logger = logging.getLogger(__name__)

# The Gemini API accepts at most 100 texts per embed request.
EMBED_BATCH_SIZE = 100
# Free tier limits for gemini-embedding-2 (per project, per minute): 100
# texts and 30,000 tokens. A single request over the token limit is rejected,
# so long items are split into batches under this estimated token cap, with a
# pause between batches so each one gets a fresh minute.
EMBED_MAX_TOKENS_PER_BATCH = 24_000
EMBED_BATCH_PAUSE_SECONDS = 61

CHUNK_SIZE = 500
CHUNK_OVERLAP = 75


def resolve_embedding_title(title: Optional[str], url: Optional[str] = None) -> Optional[str]:
    """Return a usable title, or None when the title is empty or just the URL."""
    if not title:
        return None
    title = " ".join(title.split())
    if not title or (url and title == url.strip()):
        return None
    return title


def format_document_for_embedding(text: str, title: Optional[str] = None) -> str:
    """Format a document chunk for gemini-embedding-2 retrieval."""
    return f"title: {title or 'none'} | text: {text}"


def format_query_for_embedding(query: str) -> str:
    """Format a search query for gemini-embedding-2 retrieval."""
    return f"task: search result | query: {query}"


def embed_query(query: str) -> List[float]:
    """Embed a user's search query."""
    return gemini_service.embed_content(format_query_for_embedding(query))


def estimate_embedding_tokens(text: str) -> int:
    """Rough token estimate (Gemini averages ~1.3 tokens per English word)."""
    return int(len(text.split()) * 1.4) + 8


def split_into_batches(inputs: List[str]) -> List[List[str]]:
    """Group inputs into batches under both the count and token caps."""
    batches: List[List[str]] = []
    current: List[str] = []
    current_tokens = 0
    for text in inputs:
        tokens = estimate_embedding_tokens(text)
        if current and (
            len(current) >= EMBED_BATCH_SIZE
            or current_tokens + tokens > EMBED_MAX_TOKENS_PER_BATCH
        ):
            batches.append(current)
            current, current_tokens = [], 0
        current.append(text)
        current_tokens += tokens
    if current:
        batches.append(current)
    return batches


async def embed_documents(
    chunks: List[str],
    title: Optional[str] = None,
    batch_pause_seconds: float = EMBED_BATCH_PAUSE_SECONDS,
) -> List[List[float]]:
    """
    Embed document chunks in rate-limit-sized batches.

    Returns one embedding per chunk. Raises if any batch returns the wrong
    number of embeddings, so callers never store a partial set.
    """
    inputs = [format_document_for_embedding(chunk, title) for chunk in chunks]
    batches = split_into_batches(inputs)
    embeddings: List[List[float]] = []

    for n, batch in enumerate(batches):
        if n > 0 and batch_pause_seconds:
            logger.info(
                f"Waiting {batch_pause_seconds:.0f}s before embedding batch "
                f"{n + 1}/{len(batches)} (free-tier per-minute limit)"
            )
            await asyncio.sleep(batch_pause_seconds)
        batch_embeddings = gemini_service.embed_batch(batch)
        if not batch_embeddings or len(batch_embeddings) != len(batch):
            raise ValueError(
                f"Embedding count mismatch: got {len(batch_embeddings or [])} "
                f"for {len(batch)} chunks (batch {n + 1}/{len(batches)})"
            )
        embeddings.extend(batch_embeddings)

    return embeddings


async def chunk_and_embed_item(
    chunks_collection,
    item_id: str,
    owner_id: str,
    text: str,
    title: Optional[str] = None,
    batch_pause_seconds: float = EMBED_BATCH_PAUSE_SECONDS,
) -> int:
    """
    Chunk an item's text, embed every chunk, and replace its stored chunks.

    Existing chunks are only deleted after all embeddings succeed, so a
    failure leaves the previous chunks in place.

    Returns the number of chunks stored.
    """
    chunks = chunk_text(text, chunk_size=CHUNK_SIZE, overlap=CHUNK_OVERLAP)
    if not chunks:
        return 0

    embeddings = await embed_documents(chunks, title, batch_pause_seconds)

    now = datetime.utcnow()
    chunk_docs = [
        {
            "item_id": item_id,
            "owner_id": owner_id,
            "chunk_index": idx,
            "text": chunk,
            "embedding": embedding,
            "embedding_model": GEMINI_MODEL_EMBEDDING,
            "created_at": now,
        }
        for idx, (chunk, embedding) in enumerate(zip(chunks, embeddings))
    ]

    await chunks_collection.delete_many({"item_id": item_id})
    await chunks_collection.insert_many(chunk_docs)
    logger.info(f"Stored {len(chunk_docs)} chunks for item {item_id}")
    return len(chunk_docs)
