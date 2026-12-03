"""
Deterministic checks for hybrid retrieval: reciprocal rank fusion, the
search pipelines, and the fallbacks in vector_search(). No network or
database access.

Run: venv/bin/python test_hybrid_search.py
"""
import asyncio

from pymongo.errors import OperationFailure

from app.services import rag
from app.services.gemini import GeminiServiceError

OWNER = "owner-1"


def _chunk(chunk_id, item_id="item-a", index=0):
    return {"_id": chunk_id, "item_id": item_id, "text": f"text {chunk_id}", "chunk_index": index}


# --- reciprocal_rank_fusion -------------------------------------------------

def test_rrf_scores_follow_formula() -> None:
    fused = rag.reciprocal_rank_fusion(
        {"vector": [_chunk("a"), _chunk("b")], "text": [_chunk("b"), _chunk("c")]}, k=60
    )
    scores = {c["_id"]: c["score"] for c in fused}
    assert abs(scores["a"] - 1 / 61) < 1e-12
    assert abs(scores["b"] - (1 / 62 + 1 / 61)) < 1e-12
    assert abs(scores["c"] - 1 / 62) < 1e-12
    # Found by both searches beats found by one.
    assert [c["_id"] for c in fused] == ["b", "a", "c"]
    assert fused[0]["ranks"] == {"vector": 2, "text": 1}
    assert fused[1]["ranks"] == {"vector": 1}


def test_rrf_text_only_hit_enters_results() -> None:
    """A keyword hit the vector search missed still makes the fused list."""
    vector = [_chunk(f"v{i}") for i in range(10)]
    text = [_chunk("rare-term")]
    fused = rag.reciprocal_rank_fusion({"vector": vector, "text": text})
    ids = [c["_id"] for c in fused]
    assert "rare-term" in ids
    # Rank 1 in text ties rank 1 in vector; the first-seen chunk stays first.
    assert ids[:2] == ["v0", "rare-term"]


def test_rrf_ignores_raw_scores() -> None:
    vector = [{**_chunk("a"), "score": 0.2}, {**_chunk("b"), "score": 0.1}]
    text = [{**_chunk("b"), "score": 25.0}]
    fused = rag.reciprocal_rank_fusion({"vector": vector, "text": text})
    assert [c["_id"] for c in fused] == ["b", "a"]
    assert fused[0]["score"] < 1


def test_rrf_tied_scores_share_a_rank() -> None:
    """Matches $rankFusion: equal search scores get the same rank."""
    text = [
        {**_chunk("a"), "score": 9.0},
        {**_chunk("b"), "score": 2.4},
        {**_chunk("c"), "score": 2.4},
        {**_chunk("d"), "score": 1.0},
    ]
    fused = rag.reciprocal_rank_fusion({"text": text})
    assert [c["ranks"]["text"] for c in fused] == [1, 2, 2, 4]
    assert fused[1]["score"] == fused[2]["score"] == 1 / 62
    # Without scores, position is the rank.
    fused = rag.reciprocal_rank_fusion({"text": [_chunk("a"), _chunk("b")]})
    assert [c["ranks"]["text"] for c in fused] == [1, 2]


def test_rrf_weights() -> None:
    lists = {"vector": [_chunk("a")], "text": [_chunk("b")]}
    fused = rag.reciprocal_rank_fusion(lists, weights={"vector": 1.0, "text": 2.0})
    assert [c["_id"] for c in fused] == ["b", "a"]
    assert abs(fused[0]["score"] - 2 / 61) < 1e-12
    # A zero weight keeps the chunk but adds nothing to its score.
    fused = rag.reciprocal_rank_fusion(lists, weights={"text": 0.0})
    assert [c["_id"] for c in fused] == ["a", "b"]
    assert fused[1]["score"] == 0.0


def test_rrf_duplicate_in_one_list_counts_once() -> None:
    fused = rag.reciprocal_rank_fusion({"text": [_chunk("a"), _chunk("a"), _chunk("b")]})
    scores = {c["_id"]: c["score"] for c in fused}
    assert abs(scores["a"] - 1 / 61) < 1e-12
    assert fused[0]["ranks"] == {"text": 1}
    assert abs(scores["b"] - 1 / 63) < 1e-12  # b keeps its list position


def test_rrf_empty_and_single_list() -> None:
    assert rag.reciprocal_rank_fusion({}) == []
    assert rag.reciprocal_rank_fusion({"vector": [], "text": []}) == []
    only = rag.reciprocal_rank_fusion({"vector": [_chunk("a"), _chunk("b")], "text": []})
    assert [c["_id"] for c in only] == ["a", "b"]


def test_rrf_keeps_fields_and_does_not_mutate_input() -> None:
    original = {**_chunk("a", item_id="item-x", index=4), "section": "Intro", "score": 0.9}
    fused = rag.reciprocal_rank_fusion({"vector": [original]})
    assert fused[0]["item_id"] == "item-x"
    assert fused[0]["section"] == "Intro"
    assert fused[0]["chunk_index"] == 4
    assert original["score"] == 0.9 and "ranks" not in original


def test_rrf_ids_match_across_types() -> None:
    """ObjectId and its string form are the same chunk."""
    from bson import ObjectId

    oid = ObjectId()
    fused = rag.reciprocal_rank_fusion({"vector": [_chunk(oid)], "text": [_chunk(str(oid))]})
    assert len(fused) == 1
    assert fused[0]["ranks"] == {"vector": 1, "text": 1}


def test_ranks_from_score_details() -> None:
    details = {
        "value": 0.03,
        "details": [
            {"inputPipelineName": "vector", "rank": 3, "weight": 1},
            {"inputPipelineName": "text", "rank": 0, "weight": 1},  # not matched
        ],
    }
    assert rag._ranks_from_score_details(details) == {"vector": 3}
    assert rag._ranks_from_score_details(None) == {}


# --- pipelines ----------------------------------------------------------------

def _stage_names(pipeline):
    return [next(iter(stage)) for stage in pipeline]


def _assert_owner_filtered_search_stages(pipeline_stages):
    for stage in pipeline_stages:
        if "$vectorSearch" in stage:
            assert stage["$vectorSearch"]["filter"] == {"owner_id": OWNER}
            assert stage["$vectorSearch"]["index"] == rag.VECTOR_INDEX_NAME
        if "$search" in stage:
            filters = stage["$search"]["compound"]["filter"]
            assert {"equals": {"path": "owner_id", "value": OWNER}} in filters
            assert stage["$search"]["index"] == rag.TEXT_INDEX_NAME


def test_vector_pipeline_filters_owner_and_orphans() -> None:
    pipeline = rag.build_vector_pipeline([0.1, 0.2], OWNER, 40)
    assert _stage_names(pipeline) == ["$vectorSearch", "$project", "$lookup", "$match", "$project", "$limit"]
    _assert_owner_filtered_search_stages(pipeline)
    assert pipeline[0]["$vectorSearch"]["numCandidates"] == 400
    assert pipeline[1]["$project"]["score"] == {"$meta": "vectorSearchScore"}


def test_text_pipeline_filters_owner_and_orphans() -> None:
    pipeline = rag.build_text_pipeline("Highway 29", OWNER, 40)
    assert _stage_names(pipeline) == ["$search", "$limit", "$project", "$lookup", "$match", "$project"]
    _assert_owner_filtered_search_stages(pipeline)
    compound = pipeline[0]["$search"]["compound"]
    assert compound["must"][0]["text"]["query"] == "Highway 29"
    assert compound["should"][0]["phrase"]["query"] == "Highway 29"
    assert pipeline[2]["$project"]["score"] == {"$meta": "searchScore"}


def test_rank_fusion_pipeline() -> None:
    pipeline = rag.build_rank_fusion_pipeline("Highway 29", [0.1], OWNER, 40)
    assert _stage_names(pipeline) == ["$rankFusion", "$project", "$lookup", "$match", "$project", "$limit"]
    spec = pipeline[0]["$rankFusion"]
    subs = spec["input"]["pipelines"]
    assert set(subs) == {"vector", "text"}
    for stages in subs.values():
        # $rankFusion sub-pipelines may not hold $lookup or $project.
        assert set(_stage_names(stages)) <= {"$vectorSearch", "$search", "$limit"}
        _assert_owner_filtered_search_stages(stages)
    assert spec["combination"]["weights"] == rag.HYBRID_WEIGHTS
    assert pipeline[1]["$project"]["score"] == {"$meta": "score"}
    assert pipeline[-1] == {"$limit": 40}


def test_rank_fusion_pipeline_uses_given_weights() -> None:
    weights = {"vector": 1.0, "text": 0.35}
    pipeline = rag.build_rank_fusion_pipeline("how do I cook bacon well", [0.1], OWNER, 40, weights)
    assert pipeline[0]["$rankFusion"]["combination"]["weights"] == weights


# --- per-question weights -----------------------------------------------------

def test_specific_queries() -> None:
    for query in [
        "evals",                                # short
        "Flavacol",
        "A4 paper",                             # number
        "What did I save about Bib Gourmand?",  # capitalised name
        "What's new with Star Trek?",
        "notes on the SCARF model for teams",   # acronym
        'anything that mentions "world models" at all',  # quoted
        "what happened on Highway 29 last year",
    ]:
        assert rag.is_specific_query(query), query


def test_topic_queries() -> None:
    for query in [
        "What's the best way to flavor popcorn?",
        "Is autonomy important to people?",
        "I remember something about balloons",
        "I'm confused about evals.",
        "how are people thinking about claude code?",  # lowercase names are missed
        "",
    ]:
        assert not rag.is_specific_query(query), query


def test_hybrid_weights() -> None:
    assert rag.hybrid_weights("Bib Gourmand") == {"vector": 1.0, "text": rag.TEXT_WEIGHT_SPECIFIC}
    assert rag.hybrid_weights("What's the best way to flavor popcorn?") == {
        "vector": 1.0, "text": rag.TEXT_WEIGHT_TOPIC}
    assert rag.TEXT_WEIGHT_TOPIC < rag.TEXT_WEIGHT_SPECIFIC


# --- vector_search orchestration ----------------------------------------------

class FakeCursor:
    def __init__(self, docs):
        self.docs = docs

    async def to_list(self, length):
        return list(self.docs[:length])


class FakeChunks:
    """Answers aggregate() by the pipeline's first stage."""

    def __init__(self, responses):
        self.responses = responses
        self.pipelines = []

    def aggregate(self, pipeline):
        self.pipelines.append(pipeline)
        response = self.responses[next(iter(pipeline[0]))]
        if isinstance(response, Exception):
            raise response
        return FakeCursor(response)


class FakeDB:
    def __init__(self, responses):
        self.item_chunks = FakeChunks(responses)


def _run_search(responses, embed=lambda q: [0.1, 0.2], query="Highway 29", **kwargs):
    db = FakeDB(responses)
    saved = (rag.get_database, rag.embed_query, rag.gemini_service.is_available, rag._rank_fusion_supported)
    rag.get_database = lambda: db
    rag.embed_query = embed
    rag.gemini_service.is_available = lambda: True
    rag._rank_fusion_supported = None
    try:
        results = asyncio.run(rag.vector_search(query, OWNER, **kwargs))
        flag = rag._rank_fusion_supported
    finally:
        rag.get_database, rag.embed_query, rag.gemini_service.is_available, rag._rank_fusion_supported = saved
    return results, db.item_chunks.pipelines, flag


VECTOR_DOCS = [_chunk("v1", "item-a"), _chunk("both", "item-b"), _chunk("v2", "item-a", 1)]
TEXT_DOCS = [_chunk("both", "item-b"), _chunk("t1", "item-c")]


def test_hybrid_uses_rank_fusion_when_supported() -> None:
    fused_docs = [
        {**_chunk("both", "item-b"), "score": 0.032, "score_details": {"details": [
            {"inputPipelineName": "vector", "rank": 2}, {"inputPipelineName": "text", "rank": 1}]}},
        {**_chunk("v1", "item-a"), "score": 0.016, "score_details": {"details": [
            {"inputPipelineName": "vector", "rank": 1}]}},
    ]
    results, pipelines, flag = _run_search({"$rankFusion": fused_docs}, k=4)
    assert len(pipelines) == 1 and "$rankFusion" in pipelines[0][0]
    assert flag is True
    assert [r["chunk_id"] for r in results] == ["both", "v1"]
    assert results[0]["ranks"] == {"vector": 2, "text": 1}
    assert "score_details" not in results[0]


def test_hybrid_falls_back_to_python_fusion() -> None:
    unsupported = OperationFailure("Unrecognized pipeline stage name: '$rankFusion'")
    results, pipelines, flag = _run_search(
        {"$rankFusion": unsupported, "$vectorSearch": VECTOR_DOCS, "$search": TEXT_DOCS}, k=4
    )
    assert flag is False  # later queries skip $rankFusion
    assert [_stage_names(p)[0] for p in pipelines] == ["$rankFusion", "$vectorSearch", "$search"]
    ids = [r["chunk_id"] for r in results]
    assert ids[0] == "both"  # found by both searches
    assert set(ids) == {"both", "v1", "v2", "t1"}
    assert next(r for r in results if r["chunk_id"] == "t1")["ranks"] == {"text": 2}


def test_other_rank_fusion_errors_fall_back_without_disabling() -> None:
    results, pipelines, flag = _run_search(
        {"$rankFusion": OperationFailure("operation exceeded time limit"),
         "$vectorSearch": VECTOR_DOCS, "$search": TEXT_DOCS},
        k=4,
    )
    assert flag is None
    assert results[0]["chunk_id"] == "both"


def test_missing_text_results_still_return_vector_hits() -> None:
    results, _, _ = _run_search(
        {"$rankFusion": OperationFailure("Unrecognized pipeline stage name: '$rankFusion'"),
         "$vectorSearch": VECTOR_DOCS, "$search": OperationFailure("index not found")},
        k=4,
    )
    assert {r["chunk_id"] for r in results} == {"v1", "both", "v2"}


def test_vector_only_mode() -> None:
    docs = [{**c, "score": 0.9 - i / 10} for i, c in enumerate(VECTOR_DOCS)]
    results, pipelines, _ = _run_search({"$vectorSearch": docs}, hybrid=False, k=4)
    assert len(pipelines) == 1 and "$vectorSearch" in pipelines[0][0]
    assert results[0]["score"] == 0.9
    assert results[0]["ranks"] == {"vector": 1}


def test_embedding_failure_uses_text_only() -> None:
    def broken(_query):
        raise GeminiServiceError("quota exceeded")

    results, pipelines, _ = _run_search({"$search": TEXT_DOCS}, embed=broken, k=4)
    assert len(pipelines) == 1 and "$search" in pipelines[0][0]
    assert [r["chunk_id"] for r in results] == ["both", "t1"]

    results, pipelines, _ = _run_search({"$search": TEXT_DOCS}, embed=broken, hybrid=False)
    assert results == [] and pipelines == []


def test_search_passes_per_question_weights() -> None:
    cases = [
        # Full text weight: the top text hit (1/61) beats the 2nd vector hit (1/62).
        ("Highway 29", rag.TEXT_WEIGHT_SPECIFIC, ["v1", "t1", "v2"]),
        # Lower text weight: the top text hit (0.35/61) falls below it.
        ("what is the best way to flavor popcorn", rag.TEXT_WEIGHT_TOPIC, ["v1", "v2", "t1"]),
    ]
    for query, text_weight, order in cases:
        _, pipelines, _ = _run_search({"$rankFusion": VECTOR_DOCS}, query=query)
        assert pipelines[0][0]["$rankFusion"]["combination"]["weights"]["text"] == text_weight

        unsupported = OperationFailure("Unrecognized pipeline stage name: '$rankFusion'")
        vector = [_chunk("v1", "item-a"), _chunk("v2", "item-b")]
        text = [_chunk("t1", "item-c")]
        results, _, _ = _run_search({"$rankFusion": unsupported, "$vectorSearch": vector, "$search": text},
                                    query=query, k=3)
        assert [r["chunk_id"] for r in results] == order, (query, [r["chunk_id"] for r in results])


def test_diversity_filter_still_applies() -> None:
    many = [_chunk(f"a{i}", "item-a", i) for i in range(6)] + [_chunk("b0", "item-b")]
    unsupported = OperationFailure("Unrecognized pipeline stage name: '$rankFusion'")
    results, _, _ = _run_search({"$rankFusion": unsupported, "$vectorSearch": many, "$search": []}, k=3)
    # Round-robin: best of each article first, then the next round.
    assert [r["chunk_id"] for r in results] == ["a0", "b0", "a1"]


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for test in tests:
        test()
        print(f"PASS {test.__name__}")
    print(f"{len(tests)} passed")
