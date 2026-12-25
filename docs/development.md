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

## The pipeline, step by step

```sh
make check                   # format, lint, types, unit tests; no keys, no Docker
uv run warden doctor         # database and proxy reachable?
make smoke                   # one real cheap model call, confirmed in Langfuse
make migrate                 # create the database tables (run it again after an update)
make index-demo              # index python-dotenv, httpx and fastapi (a few minutes)
uv run warden search httpx "which headers are dropped on a cross-origin redirect" --expand
uv run warden write python-dotenv --alias cheap      # cited pages on the cheap model (about $0.08)
uv run warden verify python-dotenv --alias cheap     # label every sentence (about $0.03)
uv run warden rewrite python-dotenv --alias cheap --verifier cheap   # correct what was contradicted
uv run warden render python-dotenv                   # Markdown in data/pages/theskumar/python-dotenv/
uv run warden costs python-dotenv                    # what each write and verification cost
```

Without `--alias cheap`, `write` uses the frontier writer and `verify` the calibrated verifier. A repository then costs about as much as the [results](../evals/reports/results.md) say. Labels from `cheap` are for development only: it comes from the writer's own model family, so they never feed a published number.

## Questions

```sh
uv run warden ask python-dotenv "Where does load_dotenv look for the .env file?" --alias cheap
uv run warden serve          # /api/ask (server-sent events) and /mcp on 127.0.0.1:8000
uv run warden golden check   # the golden questions still match the index
```

Every answer cites the lines it rests on. A citation of lines the agent never read is dropped, and an answer that keeps none becomes "Not enough evidence" (spec: [m4-ask-mcp](specs/m4-ask-mcp.md)).

## The web page

```sh
make ui                      # http://localhost:5173, with the pages in your database
make ui-check                # its lint, types, tests and build
```

It reads the pages from files that `warden site export` writes, so only Ask needs `warden serve`. The public site is described in [deploy.md](deploy.md).

## Calibrating the verifier

Against your own labels (spec: [m3-verify](specs/m3-verify.md)):

```sh
uv run warden calibration build    # sample 150 sentences, 30 of them made false in one detail
uv run warden calibration label    # label them yourself in the terminal, blind; resumable
uv run warden calibration run      # kappa and confusion matrix in evals/reports/calibration.md
uv run warden calibration report   # rebuild that report from the saved labels, no model calls
```

## Measuring everything

Spec: [m5-evals](specs/m5-evals.md).

```sh
make eval                          # the free suites; updates the README's numbers
uv run warden eval run --suite ask # answer and grade the golden questions (live, up to about $1.70)
make eval-gate                     # what CI runs on every pull request: replayed, free, no API key
uv run warden eval record          # renew the gate's recordings after a prompt change (about $0.02)
```

The gate replays recorded embeddings and model responses through the real pipeline, and fails when a metric falls below its threshold in [gate.toml](../evals/gate/gate.toml).

## Comparing writers, and attacking the product

Spec: [m6-comparison-security](specs/m6-comparison-security.md).

```sh
uv run warden compare write --writer open   # the same pages from an open-weight model (live, about $4.50)
uv run warden compare verify                # label them with the same verifier (live)
uv run warden compare report                # evals/reports/model_comparison.md, free
uv run warden redteam run --setting cheap   # attacks planted in redteam/shelf, defences off and on (live, about $0.15)
uv run warden redteam review                # read every run that names the planted text
uv run warden redteam report                # evals/reports/security.md, free
```
