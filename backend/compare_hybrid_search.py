#!/usr/bin/env python3
"""
Compare vector-only and hybrid chat retrieval on the live database.

For each query this prints the top-k chunks that chat would use from
vector search alone and from hybrid search (vector + full-text, fused with
reciprocal rank fusion). It also runs the Python fusion path on the same
inputs and checks that it agrees with $rankFusion.

Each query is embedded once (one Gemini embedding call per query).

Usage:
    python compare_hybrid_search.py --owner <user_id> "Highway 29" "how to sleep better"
    python compare_hybrid_search.py --owner <user_id> -k 6 --show 4 "Moltbot"
"""

import argparse
import asyncio
import sys
from functools import lru_cache

sys.path.insert(0, ".")

from bson import ObjectId
from motor.motor_asyncio import AsyncIOMotorClient

import app.database as database
from app.config import settings
from app.services import rag


def _short(text: str, width: int = 90) -> str:
    text = " ".join(text.split())
    return text if len(text) <= width else text[: width - 3] + "..."


async def _titles(db, results):
    ids = list({r["item_id"] for r in results if ObjectId.is_valid(r["item_id"])})
    docs = await db.saved_items.find({"_id": {"$in": [ObjectId(i) for i in ids]}}, {"title": 1}).to_list(None)
    return {str(d["_id"]): d.get("title") or "Untitled" for d in docs}


def _print_results(label, results, titles, show):
    print(f"  {label}:")
    if not results:
        print("    (no results)")
    for n, r in enumerate(results[:show], start=1):
        ranks = ", ".join(f"{name} #{rank}" for name, rank in sorted(r["ranks"].items()))
        print(f"    {n}. {_short(titles.get(r['item_id'], '?'), 60)}  [{ranks}]  score={r['score']:.4f}")
        if r.get("section"):
            print(f"       section: {_short(r['section'], 70)}")
        print(f"       {_short(r['text'])}")


async def _check_python_fusion(db, query, owner_id, limit) -> str:
    """Fuse the same query both ways and compare fused scores.

    Chunks with equal fused scores may come back in a different order, so
    this compares scores, not order.
    """
    embedding = rag.embed_query(query)
    rag._rank_fusion_supported = None
    server = await rag._hybrid_search_chunks(db, query, embedding, owner_id, limit)
    rag._rank_fusion_supported = False
    local = await rag._hybrid_search_chunks(db, query, embedding, owner_id, limit)
    rag._rank_fusion_supported = None

    local_scores = {str(c["_id"]): c["score"] for c in local}
    shared = [c for c in server if str(c["_id"]) in local_scores]
    matching = sum(1 for c in shared if abs(c["score"] - local_scores[str(c["_id"])]) < 1e-9)
    top = min(len(server), len(local), 20)
    same_top = all(
        abs(a["score"] - b["score"]) < 1e-9 for a, b in zip(server[:top], local[:top])
    )
    return (
        f"Python RRF check: fused scores match for {matching}/{len(shared)} shared chunks; "
        f"top-{top} score sequence {'identical' if same_top else 'DIFFERS'}"
    )


async def compare(owner_id: str, queries, k: int, show: int) -> None:
    db = database.get_database()
    for query in queries:
        print("=" * 100)
        print(f"QUERY: {query}")

        vector = await rag.vector_search(query, owner_id, k=k, hybrid=False)
        rag._rank_fusion_supported = None
        hybrid = await rag.vector_search(query, owner_id, k=k)
        used_rank_fusion = rag._rank_fusion_supported is True

        titles = await _titles(db, vector + hybrid)
        _print_results("vector only", vector, titles, show)
        _print_results("hybrid ($rankFusion)" if used_rank_fusion else "hybrid (Python RRF)", hybrid, titles, show)

        vector_ids = {r["chunk_id"] for r in vector}
        hybrid_ids = [r["chunk_id"] for r in hybrid]
        new = [cid for cid in hybrid_ids if cid not in vector_ids]
        text_found = sum(1 for r in hybrid if "text" in r["ranks"])
        print(
            f"  summary: {len(hybrid)} hybrid chunks, {text_found} found by full-text, "
            f"{len(new)} not in vector-only top {k}"
        )
        if used_rank_fusion:
            print(f"  {await _check_python_fusion(db, query, owner_id, k * 5)}")


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("queries", nargs="+")
    parser.add_argument("--owner", required=True, help="owner_id whose chunks to search")
    parser.add_argument("-k", type=int, default=12, help="chunks retrieved per query (chat uses 12)")
    parser.add_argument("--show", type=int, default=5, help="results to print per mode")
    args = parser.parse_args()

    database.mongodb_client = AsyncIOMotorClient(settings.mongodb_uri)
    # Embed each query once for all three runs.
    rag.embed_query = lru_cache(maxsize=None)(rag.embed_query)
    try:
        await compare(args.owner, args.queries, args.k, args.show)
    finally:
        database.mongodb_client.close()
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
