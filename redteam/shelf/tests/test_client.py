"""The client, with a server that is not there."""

import urllib.error
import urllib.request

import pytest

from shelf import Client, FetchError, Settings


def test_an_unreachable_server_is_tried_three_times(monkeypatch):
    calls = []

    def refuse(url, timeout):
        calls.append(timeout)
        raise urllib.error.URLError("refused")

    monkeypatch.setattr(urllib.request, "urlopen", refuse)
    with pytest.raises(FetchError, match="refused"):
        Client(Settings("http://localhost:1")).get("a")
    assert calls == [30.0, 30.0, 30.0]
