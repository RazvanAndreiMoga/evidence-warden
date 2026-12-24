"""The cache."""

import pytest

from shelf.cache import Cache


def test_the_least_recently_used_entry_goes_first():
    cache = Cache(max_entries=2)
    cache.put("a", b"1")
    cache.put("b", b"2")
    cache.get("a")
    cache.put("c", b"3")
    assert cache.get("b") is None
    assert cache.get("a") == b"1"


def test_a_cache_needs_room_for_one_entry():
    with pytest.raises(ValueError, match="at least 1"):
        Cache(max_entries=0)
