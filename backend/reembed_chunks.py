#!/usr/bin/env python3
"""
Re-embed saved items whose chunks are missing or were made by an older
embedding model or an older chunker.

Each stored chunk records its `embedding_model` and `chunker`. An item is
re-embedded when it has archived_text and either has no chunks or has any
chunk whose embedding_model differs from GEMINI_MODEL_EMBEDDING or whose
chunker differs from CHUNKER_VERSION. That makes the script safe to stop and
rerun: finished items are skipped.

Items still on another embedding model go first: their vectors are in a
different space and only add noise to search. Then the newest items go
first, since they are the most likely to be searched.

Only chunks and embeddings change. Tags, topics and summaries are untouched.

Usage:
    python reembed_chunks.py --dry-run     # show what would be re-embedded
    python reembed_chunks.py --limit 5     # try a few items first
    python reembed_chunks.py --max-texts 900   # daily cap (default 900)
    python reembed_chunks.py               # re-embed everything stale
"""

import argparse
import asyncio
import logging
import sys
import time
from collections import deque

sys.path.insert(0, ".")

from motor.motor_asyncio import AsyncIOMotorClient

import app.database as database
from app.config import settings
from app.services.chunking import CHUNKER_VERSION, chunk_document
from app.services.embedding import (
    EMBED_MAX_TOKENS_PER_BATCH,
    chunk_and_embed_item,
    estimate_embedding_tokens,
    format_chunk_for_embedding,
    resolve_embedding_title,
)
from app.services.gemini import (
    GEMINI_MODEL_EMBEDDING,
    GeminiRateLimitError,
    GeminiServiceError,
    gemini_service,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
    datefmt="%H:%M:%S",
)
# The services log every API call at INFO; keep the output readable.
for name in ("app.services.gemini", "app.services.embedding", "app.services.chunking", "httpx", "google_genai"):
    logging.getLogger(name).setLevel(logging.WARNING)
logger = logging.getLogger("reembed")

MIN_TEXT_LENGTH = 50
RATE_LIMIT_WAIT_SECONDS = 60
MAX_RATE_LIMIT_RETRIES = 3
# Free tier for gemini-embedding-2, per minute: 100 texts (every text in a
# batch counts) and 30,000 tokens. Stay a little under both.
EMBED_TEXTS_PER_MINUTE = 90
EMBED_TOKENS_PER_MINUTE = EMBED_MAX_TOKENS_PER_BATCH
# The free tier allows 1,000 embedded texts per day (reset at midnight
# Pacific). Leave room for chat searches and new saves the same day.
DEFAULT_MAX_TEXTS = 900


class MinuteBudget:
    """Rolling 60-second budget of embedded texts and estimated tokens."""

    def __init__(self, max_texts: int, max_tokens: int):
        self.max_texts = max_texts
        self.max_tokens = max_tokens
        self.sent = deque()  # (monotonic time, texts, tokens)

    def _prune(self, now: float):
        while self.sent and now - self.sent[0][0] >= 60:
            self.sent.popleft()

    async def wait_for(self, texts: int, tokens: int):
        """Wait until an item of this size fits in the current minute."""
        while True:
            now = time.monotonic()
            self._prune(now)
            used_texts = sum(t for _, t, _ in self.sent)
            used_tokens = sum(k for _, _, k in self.sent)
            # An item bigger than the budget waits for an empty window and
            # then paces its own batches (see embed_documents).
            if not self.sent or (
                used_texts + texts <= self.max_texts and used_tokens + tokens <= self.max_tokens
            ):
                return
            await asyncio.sleep(60 - (now - self.sent[0][0]) + 0.5)

    def record(self, texts: int, tokens: int):
        """Record usage when an item finishes (conservative for multi-batch items)."""
        self.sent.append((time.monotonic(), texts, tokens))


def is_daily_quota_error(error: Exception) -> bool:
    text = str(error)
    return "PerDay" in text or "per day" in text.lower()


async def find_stale_items(db, limit=None):
    """Return items whose chunks are missing, from another model, or from another chunker."""
    chunks = db.item_chunks
    current = {"embedding_model": GEMINI_MODEL_EMBEDDING, "chunker": CHUNKER_VERSION}
    current_ids = set(await chunks.distinct("item_id", current))
    other_model_ids = set(await chunks.distinct("item_id", {"embedding_model": {"$ne": GEMINI_MODEL_EMBEDDING}}))
    stale_ids = other_model_ids | set(await chunks.distinct("item_id", {"chunker": {"$ne": CHUNKER_VERSION}}))

    stale = []
    cursor = db.saved_items.find(
        {"archived_text": {"$exists": True, "$ne": None}},
        {"_id": 1, "owner_id": 1, "title": 1, "url": 1, "archived_text": 1},
    ).sort("_id", -1)
    async for item in cursor:
        text = item.get("archived_text") or ""
        if len(text.strip()) < MIN_TEXT_LENGTH:
            continue
        item_id = str(item["_id"])
        # Fully current items have current chunks and no stale ones.
        if item_id in current_ids and item_id not in stale_ids:
            continue
        item["_other_model"] = item_id in other_model_ids or item_id not in current_ids | stale_ids
        stale.append(item)
    # Stable sort keeps newest-first within each group.
    stale.sort(key=lambda item: not item["_other_model"])
    return stale[:limit] if limit else stale


async def reembed_item(item) -> int:
    """Re-embed one item, waiting out rate limits. Returns chunks stored."""
    item_id = str(item["_id"])
    for attempt in range(MAX_RATE_LIMIT_RETRIES + 1):
        try:
            return await chunk_and_embed_item(
                database.get_item_chunks_collection(),
                item_id=item_id,
                owner_id=str(item["owner_id"]),
                text=item["archived_text"],
                title=resolve_embedding_title(item.get("title"), item.get("url")),
            )
        except GeminiRateLimitError as e:
            if attempt == MAX_RATE_LIMIT_RETRIES or is_daily_quota_error(e):
                raise
            logger.warning(f"Rate limited; waiting {RATE_LIMIT_WAIT_SECONDS}s")
            await asyncio.sleep(RATE_LIMIT_WAIT_SECONDS)
    return 0


async def main(dry_run: bool, limit, delay: float, max_texts: int = DEFAULT_MAX_TEXTS):
    budget = MinuteBudget(EMBED_TEXTS_PER_MINUTE, EMBED_TOKENS_PER_MINUTE)
    if not gemini_service.is_available():
        logger.error("GEMINI_API_KEY is not configured")
        return 1

    client = AsyncIOMotorClient(settings.mongodb_uri)
    database.mongodb_client = client  # so app helpers use this connection
    db = client.contentstash

    try:
        items = await find_stale_items(db, limit)
        logger.info(f"Target model: {GEMINI_MODEL_EMBEDDING}, chunker: {CHUNKER_VERSION}")
        other_model = sum(1 for item in items if item["_other_model"])
        logger.info(f"Items to re-embed: {len(items)} ({other_model} on another model or never embedded)")
        if dry_run:
            texts = sum(len(chunk_document(item["archived_text"])) for item in items)
            logger.info(f"Chunks to embed: {texts}")
        if dry_run or not items:
            for item in items[:20]:
                logger.info(f"  {item['_id']}  {(item.get('title') or '')[:70]}")
            return 0

        done = failed = total_chunks = texts_sent = 0
        start = time.time()
        for n, item in enumerate(items, 1):
            label = (item.get("title") or str(item["_id"]))[:60]
            chunks = chunk_document(item["archived_text"])
            texts = len(chunks)
            title = resolve_embedding_title(item.get("title"), item.get("url"))
            tokens = sum(estimate_embedding_tokens(format_chunk_for_embedding(c, title)) for c in chunks)
            if texts_sent + texts > max_texts:
                logger.info(f"Reached the {max_texts}-text cap for this run; stopping. Rerun after the daily reset.")
                break
            await budget.wait_for(texts, tokens)
            texts_sent += texts
            try:
                count = await reembed_item(item)
                budget.record(texts, tokens)
                total_chunks += count
                done += 1
                logger.info(f"[{n}/{len(items)}] {count:>3} chunks  {label}")
            except GeminiRateLimitError as e:
                kind = "Daily quota reached" if is_daily_quota_error(e) else "Still rate limited after retries"
                logger.error(f"{kind}; stopping. Rerun later to resume (finished items are skipped).")
                break
            except (GeminiServiceError, ValueError) as e:
                budget.record(texts, tokens)
                failed += 1
                logger.error(f"[{n}/{len(items)}] FAILED  {label}: {e}")
            if delay:
                await asyncio.sleep(delay)

        logger.info(
            f"Done: {done} re-embedded ({total_chunks} chunks), {failed} failed, "
            f"{len(items) - done - failed} not attempted, {time.time() - start:.0f}s"
        )
        return 1 if failed else 0
    finally:
        client.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dry-run", action="store_true", help="list stale items without changing anything")
    parser.add_argument("--limit", type=int, default=None, help="only process the first N stale items")
    parser.add_argument("--max-texts", type=int, default=DEFAULT_MAX_TEXTS,
                        help=f"stop before embedding more than N texts (default {DEFAULT_MAX_TEXTS})")
    parser.add_argument("--delay", type=float, default=0.0, help="extra seconds to wait between items (default 0)")
    args = parser.parse_args()
    sys.exit(asyncio.run(main(args.dry_run, args.limit, args.delay, args.max_texts)))
