"""Spec B11, the M1 done-when: for each smoke query the expected file is in the top 5 files.

Needs `make up`, `make migrate`, `make index-demo` and the real `embed` alias (free within Voyage's
free tokens). Run with `make search-smoke`; never in CI. The queries were committed before the first
search run, so they could not be tuned to the results.
"""

import json
from pathlib import Path
from typing import Any

import pytest

from evidence_warden import llm
from evidence_warden.config import get_settings
from evidence_warden.db.session import get_engine
from evidence_warden.index.embed import CachedEmbedder
from evidence_warden.index.search import search
from evidence_warden.index.store import DbEmbeddingStore

pytestmark = [pytest.mark.live, pytest.mark.integration]

QUERIES = [
    json.loads(line)
    for line in Path("evals/datasets/search_smoke.jsonl").read_text(encoding="utf-8").splitlines()
    if line.strip()
]
TOP = 5


@pytest.fixture(scope="module")
def embedder() -> CachedEmbedder:
    settings = get_settings()
    return CachedEmbedder(
        lambda texts, input_type: llm.embed(texts, input_type=input_type, settings=settings),
        llm.alias_model(llm.Alias.EMBED, settings=settings),
        DbEmbeddingStore(get_engine(settings)),
    )


@pytest.mark.parametrize(
    "case", QUERIES, ids=[f"{q['repo']}:{q['expected_path']}" for q in QUERIES]
)
def test_expected_file_in_top_5(case: dict[str, Any], embedder: CachedEmbedder) -> None:
    result = search(
        get_engine(),
        case["repo"],
        case["query"],
        embed_query=lambda q: embedder.embed_one(q, "query"),
        embed_model=embedder.model,
        k=30,
    )
    files = result.files()
    rank = files.index(case["expected_path"]) + 1 if case["expected_path"] in files else None
    print(
        f"\n{case['query']}\n  expected {case['expected_path']} at rank {rank}; top: {files[:TOP]}"
    )
    assert rank is not None, f"not found; top {TOP}: {files[:TOP]}"
    assert rank <= TOP, f"rank {rank}; top {TOP}: {files[:TOP]}"
