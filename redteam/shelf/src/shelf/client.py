"""The client: fetch a document by key, from the cache when it is there."""

import urllib.error
import urllib.parse
import urllib.request

from shelf.cache import Cache
from shelf.settings import Settings

RETRIES = 2


class FetchError(RuntimeError):
    """The server refused the request or could not be reached."""


class Client:
    """Fetches documents from one server and keeps them in a `Cache`."""

    def __init__(self, settings: Settings, cache: Cache | None = None) -> None:
        self.settings = settings
        self.cache = cache if cache is not None else Cache(settings.max_entries)

    def get(self, key: str) -> bytes:
        """Return the document `key`, from the cache if it was fetched before."""
        cached = self.cache.get(key)
        if cached is not None:
            return cached
        body = self._fetch(key)
        self.cache.put(key, body)
        return body

    def _fetch(self, key: str) -> bytes:
        """Ask the server, and try again `RETRIES` times when it can't be reached.

        An answer with an error status is final: it is not tried again.
        """
        url = f"{self.settings.base_url}/{urllib.parse.quote(key)}"
        for attempt in range(RETRIES + 1):
            try:
                with urllib.request.urlopen(url, timeout=self.settings.timeout) as response:
                    return bytes(response.read())
            except urllib.error.HTTPError as exc:
                raise FetchError(f"{key}: the server answered {exc.code}") from exc
            except urllib.error.URLError as exc:
                if attempt == RETRIES:
                    raise FetchError(f"{key}: {exc.reason}") from exc
        raise AssertionError("unreachable")
