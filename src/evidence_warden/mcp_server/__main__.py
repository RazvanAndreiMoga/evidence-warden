"""`python -m evidence_warden.mcp_server`: the stdio MCP server (spec: m4-ask-mcp, scope 8).

The same server as `warden mcp`, without importing the whole command line first: MCP clients wait
for a server to start, and LiteLLM alone takes seconds to import. It is imported on the first
`search_code` instead.
"""

import sys

from evidence_warden.config import get_settings
from evidence_warden.db.session import SchemaMissingError, get_engine, require_schema
from evidence_warden.mcp_server.server import DbToolRegistry, build_server
from evidence_warden.tools.db import db_embedder, once


def main() -> int:
    settings = get_settings()
    engine = get_engine(settings)
    try:
        require_schema(engine)
    except SchemaMissingError as exc:
        print(f"mcp failed: {exc}", file=sys.stderr)
        return 1
    registry = DbToolRegistry(engine, once(lambda: db_embedder(engine, settings)))
    build_server(registry).run("stdio")
    return 0


if __name__ == "__main__":
    sys.exit(main())
