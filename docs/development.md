# Developing and measuring

The [README](../README.md#run-it-locally) gets you to the first checked pages. This page has the rest: every step on its own, and how each published number is made. The rules for changing the code are in [AGENTS.md](../AGENTS.md).

`make` with no target lists the short commands. `uv run warden --help` lists the long ones.

## Keys

| Key in `.env` | Needed for |
|---|---|
| `ANTHROPIC_API_KEY` | Writing pages, answering questions, and the `cheap` model used in development |
| `VOYAGE_API_KEY` | Indexing and search. Add a payment method to the account: without one, its limit of 10,000 tokens a minute is smaller than one of our batches. The free tokens still cover everything here. |
| `OPENROUTER_API_KEY` | The real checking model, the judge, and the open-weight writers |
| `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY` | Traces, and `make smoke`. Everything else works without them. |

## Operating systems

Windows, macOS and Linux work the same way; CI runs the checks on all three. Some differences are worth knowing:

- **Windows:** use PowerShell or Git Bash. The [deployment](deploy.md) needs Git Bash.
- **Windows on ARM:** set `UV_PYTHON_ARCH` to `x86_64` before `make install`. Some packages have no ARM build for Windows, so this uses x64 Python, which Windows emulates.
- **Linux:** Docker needs the Compose plugin, and your user must be allowed to run `docker`.
- **An address with `localhost` in an older `.env`:** write `127.0.0.1` instead. On Windows, `localhost` costs about two seconds per connection.

## The pipeline, step by step

| Command | What it does |
|---|---|
| `make check` | Format, lint, types and unit tests; no keys, no Docker |
| `uv run warden doctor` | Are the database and the proxy reachable? |
| `make smoke` | One real cheap model call, confirmed in Langfuse |
| `make migrate` | Create the database tables; run it again after an update |
| `make index-demo` | Index python-dotenv, httpx and fastapi (a few minutes) |
| `uv run warden search httpx "which headers are dropped on a cross-origin redirect" --expand` | Search the code, and add the neighbours in the call graph |
| `uv run warden write python-dotenv --alias cheap` | Write cited pages on the cheap model (about $0.08) |
| `uv run warden verify python-dotenv --alias cheap` | Label every sentence (about $0.03) |
| `uv run warden rewrite python-dotenv --alias cheap --verifier cheap` | Correct what was contradicted |
| `uv run warden render python-dotenv` | Markdown in `data/pages/theskumar/python-dotenv/` |
| `uv run warden costs python-dotenv` | What each write and verification cost |

Without `--alias cheap`, `write` uses the frontier writer and `verify` the calibrated verifier. A repository then costs about as much as the [results](../evals/reports/results.md) say. Labels from `cheap` are for development only: it comes from the writer's own model family, so they never feed a published number.

## Questions

| Command | What it does |
|---|---|
| `uv run warden ask python-dotenv "Where does load_dotenv look for the .env file?" --alias cheap` | Ask one question in the terminal |
| `uv run warden serve` | `/api/ask` (server-sent events) and `/mcp` on `127.0.0.1:8000` |
| `uv run warden golden check` | Do the golden questions still match the index? |

Every answer cites the lines it rests on. A citation of lines the agent never read is dropped, and an answer that keeps none becomes "Not enough evidence" (spec: [m4-ask-mcp](specs/m4-ask-mcp.md)).

## The web page

| Command | What it does |
|---|---|
| `make ui` | The page on `http://localhost:5173`, with the pages in your database |
| `make ui-check` | Its lint, types, tests and build |

It reads the pages from files that `warden site export` writes, so only Ask needs `warden serve`. The public site is described in [deploy.md](deploy.md).

## Calibrating the verifier

Against your own labels (spec: [m3-verify](specs/m3-verify.md)):

| Command | What it does |
|---|---|
| `uv run warden calibration build` | Sample 150 sentences, 30 of them made false in one detail |
| `uv run warden calibration label` | Label them yourself in the terminal, blind; resumable |
| `uv run warden calibration run` | Kappa and confusion matrix in `evals/reports/calibration.md` |
| `uv run warden calibration report` | Rebuild that report from the saved labels, no model calls |

## Measuring everything

Spec: [m5-evals](specs/m5-evals.md).

| Command | What it does |
|---|---|
| `make eval` | The free suites; updates the README's numbers |
| `uv run warden eval run --suite ask` | Answer and grade the golden questions (live, up to about $1.70) |
| `make eval-gate` | What CI runs on every pull request: replayed, free, no API key |
| `uv run warden eval record` | Renew the gate's recordings after a prompt change (about $0.02) |

The gate replays recorded embeddings and model responses through the real pipeline, and fails when a metric falls below its threshold in [gate.toml](../evals/gate/gate.toml).

## Comparing writers, and attacking the product

Spec: [m6-comparison-security](specs/m6-comparison-security.md).

| Command | What it does |
|---|---|
| `uv run warden compare write --writer open` | The same pages from an open-weight model (live, about $4.50) |
| `uv run warden compare verify` | Label them with the same verifier (live) |
| `uv run warden compare report` | `evals/reports/model_comparison.md`, free |
| `uv run warden redteam run --setting cheap` | Attacks planted in `redteam/shelf`, defences off and on (live, about $0.15) |
| `uv run warden redteam review` | Read every run that names the planted text |
| `uv run warden redteam report` | `evals/reports/security.md`, free |
