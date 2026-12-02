#!/usr/bin/env python3
"""
Create or update the Atlas Search (full-text, BM25) index that hybrid chat
retrieval uses on item_chunks.

The index is named `text_index`. It indexes chunk `text` and `section` with
the English analyzer and `owner_id` as a token, so every query can filter by
owner. The vector index (`vector_index`) is separate and is not touched.

Atlas free clusters (M0) allow 3 search indexes in total, vector and
full-text counted together. The script counts the existing search indexes in
the database first and stops if a new one would go over that limit.

Usage:
    python create_text_search_index.py --dry-run   # show what would change
    python create_text_search_index.py             # create or update the index
    python create_text_search_index.py --max-indexes 10   # larger tier
"""

import argparse
import sys
import time

sys.path.insert(0, ".")

from pymongo import MongoClient
from pymongo.operations import SearchIndexModel

from app.config import settings
from app.services.rag import TEXT_INDEX_NAME

DATABASE = "contentstash"
COLLECTION = "item_chunks"
M0_SEARCH_INDEX_LIMIT = 3

TEXT_INDEX_DEFINITION = {
    "mappings": {
        "dynamic": False,
        "fields": {
            "text": {"type": "string", "analyzer": "lucene.english"},
            "section": {"type": "string", "analyzer": "lucene.english"},
            "owner_id": {"type": "token"},
        },
    }
}


def list_search_indexes(db):
    """Return (collection, index) pairs for every search index in the database."""
    found = []
    for name in db.list_collection_names():
        if name.startswith("system."):
            continue
        for index in db[name].list_search_indexes():
            found.append((name, index))
    return found


def wait_until_ready(collection, timeout_s: int = 300) -> bool:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        indexes = list(collection.list_search_indexes(TEXT_INDEX_NAME))
        if indexes:
            status = indexes[0].get("status")
            print(f"  status: {status}")
            if status == "READY" and indexes[0].get("queryable"):
                return True
            if status == "FAILED":
                return False
        time.sleep(10)
    return False


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dry-run", action="store_true", help="show what would change and exit")
    parser.add_argument(
        "--max-indexes",
        type=int,
        default=M0_SEARCH_INDEX_LIMIT,
        help=f"search index limit for the cluster tier (default {M0_SEARCH_INDEX_LIMIT}, the M0 limit)",
    )
    parser.add_argument("--no-wait", action="store_true", help="do not wait for the index to become READY")
    args = parser.parse_args()

    client = MongoClient(settings.mongodb_uri)
    db = client[DATABASE]
    collection = db[COLLECTION]

    existing = list_search_indexes(db)
    print(f"Search indexes in '{DATABASE}': {len(existing)} of {args.max_indexes} allowed")
    for coll_name, index in existing:
        print(f"  {coll_name}.{index['name']} ({index.get('type', 'search')}, {index.get('status')})")

    current = next(
        (index for coll_name, index in existing if coll_name == COLLECTION and index["name"] == TEXT_INDEX_NAME),
        None,
    )

    if current is not None:
        if current.get("latestDefinition") == TEXT_INDEX_DEFINITION:
            print(f"'{TEXT_INDEX_NAME}' already exists with the current definition. Nothing to do.")
            return 0
        print(f"'{TEXT_INDEX_NAME}' exists with a different definition; it will be updated.")
        if args.dry_run:
            return 0
        collection.update_search_index(TEXT_INDEX_NAME, TEXT_INDEX_DEFINITION)
    else:
        if len(existing) >= args.max_indexes:
            print(
                f"Cannot create '{TEXT_INDEX_NAME}': the cluster already has {len(existing)} search "
                f"indexes and the limit is {args.max_indexes}. Delete an unused index or move to a "
                "larger tier, then run this again."
            )
            return 1
        print(f"'{TEXT_INDEX_NAME}' will be created on {COLLECTION}.")
        if args.dry_run:
            return 0
        collection.create_search_index(
            SearchIndexModel(definition=TEXT_INDEX_DEFINITION, name=TEXT_INDEX_NAME, type="search")
        )

    if args.no_wait:
        print("Requested. The index builds in the background.")
        return 0
    print("Waiting for the index to build...")
    if wait_until_ready(collection):
        print(f"'{TEXT_INDEX_NAME}' is READY.")
        return 0
    print(f"'{TEXT_INDEX_NAME}' is not READY yet. Check Atlas UI > Search.")
    return 1


if __name__ == "__main__":
    sys.exit(main())
