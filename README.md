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
make migrate                 # create the database tables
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

## Read more

- [AGENTS.md](AGENTS.md): how work is done here, by people and coding agents
- [docs/adr/](docs/adr/): decisions, starting with the [stack](docs/adr/0001-stack.md) and [hosting](docs/adr/0002-hosting-and-db.md)
- [docs/specs/](docs/specs/): one spec per feature
- [docs/journal.md](docs/journal.md): what broke, and how it was fixed

## License

[MIT](LICENSE)
