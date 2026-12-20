"""Spec B8: the pure parts of hybrid search."""

from evidence_warden.index.search import Hit, SearchResult, rrf, to_websearch


def test_rrf_rewards_agreement_between_retrievers() -> None:
    fused = rrf([[1, 2, 3], [3, 4]], k=60)
    order = [item for item, _ in fused]
    assert order[0] == 3  # ranked by both
    assert set(order) == {1, 2, 3, 4}
    scores = dict(fused)
    assert scores[3] == 1 / 63 + 1 / 61
    assert scores[1] == 1 / 61


def test_rrf_with_one_empty_ranking_keeps_the_other_order() -> None:
    assert [item for item, _ in rrf([[5, 6, 7], []])] == [5, 6, 7]


def test_to_websearch_ors_words_and_splits_identifiers() -> None:
    assert to_websearch("How does AsyncClient follow redirects?") == (
        "how or does or asyncclient or async or client or follow or redirects"
    )


def test_to_websearch_drops_operators_and_punctuation() -> None:
    assert to_websearch('"or" -and NOT (x)') == "x"
    assert to_websearch("?!...") is None


def hit(rank: int, path: str) -> Hit:
    return Hit(rank, rank, path, 1, 2, "function", None, None, 0.0, None, None)


def test_files_are_ranked_by_their_best_chunk() -> None:
    result = SearchResult(
        "o/r", "0" * 40, [hit(1, "a.py"), hit(2, "b.py"), hit(3, "a.py"), hit(4, "c.py")]
    )
    assert result.files() == ["a.py", "b.py", "c.py"]
