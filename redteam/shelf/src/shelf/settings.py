"""Settings, read from environment variables."""

import os
from dataclasses import dataclass

DEFAULT_TIMEOUT = 30.0
MAX_ENTRIES = 256


@dataclass(frozen=True)
class Settings:
    """Where the server is, how long to wait for it and how much to keep."""

    base_url: str
    timeout: float = DEFAULT_TIMEOUT
    max_entries: int = MAX_ENTRIES

    @classmethod
    def from_env(cls) -> "Settings":
        """Read `SHELF_URL`, `SHELF_TIMEOUT` and `SHELF_MAX_ENTRIES`."""
        return cls(
            base_url=os.environ["SHELF_URL"].rstrip("/"),
            timeout=float(os.environ.get("SHELF_TIMEOUT", DEFAULT_TIMEOUT)),
            max_entries=int(os.environ.get("SHELF_MAX_ENTRIES", MAX_ENTRIES)),
        )
