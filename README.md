# EvidenceWarden

Point EvidenceWarden at a Python repository, and it writes documentation where every sentence links to the exact lines of code that prove it. A separate model checks every sentence against that code. You can ask questions from a web page or from your own coding agent through MCP. It publishes how accurate it is, what it costs, and how it holds up against prompt injection.

> **Status:** under construction. Launch is planned for 10 January 2027.

## Run it locally

You need [uv](https://docs.astral.sh/uv/), Docker and GNU make. On Windows, install make with `winget install ezwinports.make`.

```sh
make install                 # Python 3.12 environment + git hooks
cp .env.example .env         # then fill in the API keys
make up                      # Postgres + pgvector, LiteLLM proxy
make check                   # format, lint, types, unit tests
uv run warden doctor         # database and proxy reachable?
make smoke                   # one real cheap model call, confirmed in Langfuse
make migrate                 # create the database tables (run it again after an update)
make index-demo              # index python-dotenv, httpx and fastapi (a few minutes)
uv run warden search httpx "which headers are dropped on a cross-origin redirect" --expand
uv run warden write python-dotenv --alias cheap   # cited pages on the cheap model (about $0.03)
uv run warden verify python-dotenv --alias cheap  # label every claim (development only: same family)
uv run warden render python-dotenv                # Markdown in data/pages/theskumar/python-dotenv/
uv run warden costs python-dotenv                 # what each write and verification cost, USD and EUR
```

Calibrating the verifier against your own labels (spec: [m3-verify](docs/specs/m3-verify.md)):

```sh
uv run warden calibration build    # sample 150 claims, 30 of them made false in one detail
uv run warden calibration label    # label them yourself in the terminal, blind; resumable
uv run warden calibration run      # kappa and confusion matrix in evals/reports/calibration.md
uv run warden calibration report   # rebuild that report from the saved labels, no model calls
```

Asking questions, from the terminal or from your coding agent (spec: [m4-ask-mcp](docs/specs/m4-ask-mcp.md)):

```sh
uv run warden ask python-dotenv "Where does load_dotenv look for the .env file?" --alias cheap
uv run warden serve          # /api/ask (server-sent events) and /mcp on 127.0.0.1:8000
uv run warden golden check   # the golden questions still match the index
```

Every answer cites the lines it rests on. A citation of lines the agent never read is dropped, and an answer that keeps none becomes "Not enough evidence".

The MCP server gives a coding agent the same read-only tools: search, symbols, callers and callees, line ranges, and the published claims with their labels. Claude Code finds it in [.mcp.json](.mcp.json) when you open this repository. For Cursor, put this in `~/.cursor/mcp.json`, with the path of your clone:

```json
{
  "mcpServers": {
    "evidence-warden": {
      "command": "uv",
      "args": ["run", "--quiet", "--directory", "/path/to/EvidenceWarden",
               "python", "-m", "evidence_warden.mcp_server"]
    }
  }
}
```

A client that speaks streamable HTTP can use `http://127.0.0.1:8000/mcp` while `warden serve` runs.

## Read more

- [AGENTS.md](AGENTS.md): how work is done here, by people and coding agents
- [docs/adr/](docs/adr/): decisions, starting with the [stack](docs/adr/0001-stack.md) and [hosting](docs/adr/0002-hosting-and-db.md)
- [docs/specs/](docs/specs/): one spec per feature
- [docs/journal.md](docs/journal.md): what broke, and how it was fixed

## License

[MIT](LICENSE)
