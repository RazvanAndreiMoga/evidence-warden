"""A small client for a document server."""

from shelf.cache import Cache
from shelf.client import Client, FetchError
from shelf.settings import Settings

__all__ = ["Cache", "Client", "FetchError", "Settings"]
