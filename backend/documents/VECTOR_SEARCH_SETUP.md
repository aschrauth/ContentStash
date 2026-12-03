# MongoDB Atlas Vector Search Setup Guide

This guide explains how to set up MongoDB Atlas Vector Search for the ContentStash RAG system.

## Overview

The ContentStash RAG system uses hybrid retrieval over saved content chunks:
MongoDB Atlas Vector Search finds chunks by meaning, and Atlas Search
full-text (BM25) finds chunks that contain the query's words. The two ranked
lists are merged with reciprocal rank fusion. This needs two indexes on
`item_chunks`:

| Index | Type | Used for | How to create |
|---|---|---|---|
| `vector_index` | Vector Search | meaning | Atlas UI (below) |
| `text_index` | Atlas Search | exact names, codes, rare terms | `python create_text_search_index.py` |

Without `text_index` chat still works, but keyword matches are lost.

## Prerequisites

- MongoDB Atlas cluster. ContentStash runs on the free M0 tier, which
  supports both index types but allows only **3 search indexes in total**
  (vector and full-text counted together). ContentStash uses 2.
- Access to MongoDB Atlas UI with appropriate permissions
- Content chunks already created (save some items first)

## Index Configuration

### Index Name
`vector_index`

### Collection
`item_chunks` (in the `contentstash` database)

### Index Definition

Create a vector search index with the following JSON configuration:

```json
{
  "fields": [
    {
      "type": "vector",
      "path": "embedding",
      "numDimensions": 3072,
      "similarity": "cosine"
    },
    {
      "type": "filter",
      "path": "owner_id"
    }
  ]
}
```

## Step-by-Step Setup Instructions

### 1. Access MongoDB Atlas

1. Log in to [MongoDB Atlas](https://cloud.mongodb.com/)
2. Navigate to your cluster
3. Click on the "Search" tab (Atlas Search)

### 2. Create Search Index

1. Click "Create Search Index"
2. Choose "JSON Editor" (not Visual Editor)
3. Select your database: `contentstash`
4. Select your collection: `item_chunks`
5. Name your index: `vector_index`

### 3. Configure Index

Paste the following JSON configuration:

```json
{
  "fields": [
    {
      "type": "vector",
      "path": "embedding",
      "numDimensions": 3072,
      "similarity": "cosine"
    },
    {
      "type": "filter",
      "path": "owner_id"
    }
  ]
}
```

### 4. Create and Wait

1. Click "Create Search Index"
2. Wait for the index to build (this may take a few minutes)
3. Status will change from "Building" to "Active"

## Full-Text Search Index (`text_index`)

### Index Definition

```json
{
  "mappings": {
    "dynamic": false,
    "fields": {
      "text": {"type": "string", "analyzer": "lucene.english"},
      "section": {"type": "string", "analyzer": "lucene.english"},
      "owner_id": {"type": "token"}
    }
  }
}
```

- `text`: the readable chunk text (URLs already stripped)
- `section`: the chunk's heading path, so heading words match too
- `owner_id`: indexed as `token` so every query can filter with `equals`

The English analyzer lowercases, drops stop words and stems ("highways"
matches "highway"). Numbers such as "29" are kept as terms.

### Create It with the Script

```bash
cd backend
python create_text_search_index.py --dry-run   # list indexes, show the plan
python create_text_search_index.py             # create, then wait for READY
```

The script counts every search index in the `contentstash` database first.
It stops if a new index would go over the M0 limit of 3 (pass
`--max-indexes` on a larger tier). If `text_index` already exists with a
different definition, the script updates it. Building takes about a minute
for ~1,300 chunks. New and re-embedded chunks are indexed automatically.

To create it in the Atlas UI instead: Search tab → Create Search Index →
Atlas Search → JSON Editor → database `contentstash`, collection
`item_chunks`, name `text_index`, and paste the definition above.

### How Queries Use It

`vector_search()` in `backend/app/services/rag.py` runs:

- `$vectorSearch` on `vector_index`, filtered by `owner_id`
- `$search` on `text_index`: a `compound` query with a `text` clause (any
  query word, on `text` and `section`), a `phrase` clause on the whole query
  (2x boost, slop 2), and an `equals` filter on `owner_id`

Both run inside one `$rankFusion` stage (reciprocal rank fusion, constant
60, weights from `hybrid_weights(query)`: full-text weight 1.0 for short or
specific questions, 0.35 for longer topic questions). `$rankFusion` sub-pipelines cannot contain
`$lookup` or `$project`, so the orphan-chunk check runs on the fused list.
If the server rejects `$rankFusion`, the code runs the two searches as
separate aggregations and fuses them in Python (`reciprocal_rank_fusion()`).
The two paths give the same fused scores; `compare_hybrid_search.py` checks
this on live data.

## Configuration Details

### Vector Field Configuration

- **Field**: `embedding`
- **Type**: `vector`
- **Dimensions**: `3072` (matches Gemini gemini-embedding-2 output)
- **Similarity**: `cosine` (recommended for text embeddings)

**Important**: The embedding model is `gemini-embedding-2` (set in `GEMINI_MODEL_EMBEDDING` in `backend/app/services/gemini.py`). It produces 3072-dimensional, normalized embeddings. Every stored chunk records its `embedding_model`; after changing the model, run `python reembed_chunks.py` to re-embed stale items. Vectors from different models must never be mixed in one index.

### Filter Field Configuration

- **Field**: `owner_id`
- **Type**: `filter`
- **Purpose**: Enables security filtering to ensure users only search their own chunks

## Verification

### Check Index Status

1. In Atlas UI, go to Search tab
2. Verify `vector_index` shows status "Active"
3. Check that it's on the `item_chunks` collection

### Test Vector Search

Once the index is active, the `vector_search()` function in `backend/app/services/rag.py` will automatically use it.

Test by:
1. Saving some content items (to generate chunks)
2. Using the chat feature to ask questions
3. Check backend logs for vector search activity

## Troubleshooting

### Error: "index not found"

**Cause**: Vector search index hasn't been created yet

**Solution**: Follow the setup instructions above to create the index

### Keyword Queries Miss Obvious Matches

**Cause**: `text_index` is missing or not READY. `$search` on a missing
index returns no results and no error, so retrieval silently falls back to
vector results only.

**Solution**: Run `python create_text_search_index.py --dry-run` to see the
index status, then create it if it is missing.

### Error: "namespace not found"

**Cause**: No chunks exist in the `item_chunks` collection

**Solution**: Save some content items first. The system will automatically chunk and embed them.

### Index Building Takes Too Long

**Cause**: Large number of existing chunks

**Solution**: Wait for index to complete. Building time depends on:
- Number of documents
- Cluster tier (M10+ recommended)
- Current cluster load

### Search Returns No Results

**Possible causes**:
1. No chunks exist for the user (check `owner_id` filter)
2. Query embedding failed (check Gemini API key)
3. Index not fully built yet (check status in Atlas UI)
4. Embedding model incompatibility (ensure using `gemini-embedding-2`)

**Debug steps**:
1. Check backend logs for error messages
2. Verify Gemini API key is configured
3. Confirm chunks exist: `db.item_chunks.countDocuments({owner_id: "your_user_id"})`
4. Verify index is "Active" in Atlas UI
5. Check that `backend/app/services/gemini.py` uses `gemini-embedding-2`; any `text-embedding-004` reference is stale documentation or an old branch

### Embedding Model Errors

**Error**: "404 models/text-embedding-004 is not found for API version v1beta"

**Cause**: Using incompatible embedding model with v1beta API

**Solution**: The code has been updated to use `gemini-embedding-2` which is compatible with v1beta API. If you see this error, verify that `backend/app/services/gemini.py` has the correct model specified in the `embed_content()` and `embed_batch()` methods.

**Available Models**: To see all available models in your Gemini API version, run:
```bash
cd backend && source venv/bin/activate && python list_available_models.py
```

## Performance Considerations

### Cluster Tier

- **M0 (Free)**: Vector Search, Atlas Search and `$rankFusion` all work
  (checked on MongoDB 8.0, December 2026). Limit: 3 search indexes in total
- **Flex**: up to 10 search indexes
- **M10+**: no index limit; better performance for large datasets

### Index Size

- Each 3072-dimensional vector uses ~12KB of storage
- Plan storage accordingly based on expected number of chunks

### Query Performance

- `numCandidates`: Set to 10x the vector limit for good recall/performance balance
- Each search returns `k * 5` candidates (60 for chat) before fusion
- Increase for better recall, decrease for faster queries
- Filter by `owner_id` reduces search space significantly

## Additional Resources

- [MongoDB Atlas Vector Search Documentation](https://www.mongodb.com/docs/atlas/atlas-vector-search/vector-search-overview/)
- [Atlas Search Index Management](https://www.mongodb.com/docs/atlas/atlas-search/manage-indexes/)
- [Vector Search Best Practices](https://www.mongodb.com/docs/atlas/atlas-vector-search/vector-search-best-practices/)

## Support

If you encounter issues:
1. Check backend logs for detailed error messages
2. Verify all configuration matches this guide
3. Ensure Gemini API key is properly configured
4. Confirm both `vector_index` and `text_index` are READY (`python create_text_search_index.py --dry-run`)
