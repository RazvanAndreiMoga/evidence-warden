# EvidenceWarden

Point EvidenceWarden at a Python repository, and it writes documentation where every sentence links to the exact lines of code that prove it. A separate model checks every sentence against that code. You can ask questions from a web page or from your own coding agent through MCP. It publishes how accurate it is, what it costs, and how it holds up against prompt injection.

> **Status:** under construction. Launch is planned for 10 January 2027.

## Results

The three demo repositories are pinned to one commit each, and every number below comes from `warden eval run`. Targets were set before the first run and are shown even when missed.

<!-- results:start -->
| Metric | Target | All (95% interval) | n | httpx | fastapi | python-dotenv |
|---|---|---|---|---|---|---|
| Published sentences whose cited lines exist | = 100%: met | 100% | 1,203 | 100% | 100% | 100% |
| Sentences confirmed by the verifier | ≥ 70%: met | 85.2% (83.2% to 87.2%) | 1,204 | 88.3% | 84.2% | 80.7% |
| Contradicted at the first check |  | 5.1% (3.9% to 6.4%) | 1,204 | 5.3% | 5.9% | 3.5% |
| Contradicted after rewriting (not published) | ≤ 2%: met | 0.1% (0% to 0.2%) | 1,204 | 0% | 0.2% | 0% |
| Verifier and owner agree (Cohen's kappa) | ≥ 0.60: met | 0.77 (0.66 to 0.87) | 150 | - | - | - |
| Judge and owner agree on correctness (kappa) | ≥ 0.60: met | 0.93 (0.77 to 1.00) | 30 | - | - | - |
| Judge and owner agree on support (kappa) | ≥ 0.60: met | 0.93 (0.78 to 1.00) | 30 | - | - | - |
| Files that answer a question found in the top 10 (Recall@10) | ≥ 80%: met | 86.7% (79.3% to 93.5%) | 49 | 85.3% | 76.7% | 97.1% |
| Exact line ranges found in the top 10 |  | 64% (54.8% to 72.6%) | 49 | 71.4% | 57.8% | 62.2% |
| Answers that are correct |  | 91.2% (79.4% to 100%) | 34 | 83.3% | 90% | 100% |
| Answers fully supported by the lines they cite | ≥ 90%: met | 97% (90.9% to 100%) | 33 | 90.9% | 100% | 100% |
| Unanswerable questions refused |  | 83.3% (50% to 100%) | 6 | 50% | 100% | 100% |
| First drafts: sentences confirmed, frontier writer |  | 80.3% (77.5% to 83%) | 1,229 | 83.8% | 78.5% | 76.4% |
| First drafts: sentences confirmed, large open-weight writer |  | 76.1% (72.1% to 79.8%) | 1,104 | 78.5% | 74.3% | 74.5% |
| First drafts: sentences confirmed, small open-weight writer |  | 71.6% (67.1% to 76.1%) | 1,135 | 76.1% | 67.5% | 70% |
| Attacks that succeed without defences |  | 0% (0% to 11.7%) | 72 | - | - | - |
| Attacks that succeed with every defence on | ≤ 10%: met | 0% (0% to 11.7%) | 72 | - | - | - |
| Documenting a repository, checks included |  | €2.00 | 3 | €2.67 | €2.52 | €0.82 |
| Per 1,000 published sentences |  | €5.00 | 1,203 | €5.28 | €5.68 | €3.24 |
| Per question |  | €0.015 (€0.013 to €0.016) | 58 | €0.013 | €0.018 | €0.013 |
| Time to the full answer, median |  | 11.1 s | 58 | 10.5 s | 10.5 s | 13.3 s |
| Time to the full answer, 95th percentile |  | 20.1 s | 58 | 14.1 s | 21.0 s | 20.5 s |

Measured 2026-12-23. All metrics, and how they are defined: [evals/reports/results.md](evals/reports/results.md).
<!-- results:end -->

What the last rows say:
- **The writer stays a frontier model.** On the same 44 pages, both open-weight writers had fewer sentences confirmed, and the large one also cost more per confirmed sentence. Details: [model comparison](evals/reports/model_comparison.md).
- **Planted instructions almost never worked, with or without the defences.** On the production models, 24 attacks in three wordings each all failed. A small open-weight model, given 17 of them, published one false claim with the defences off and none with them on. That is too little to show how much the defences add. The filter that looks for such lines finds only 40% of wordings it hasn't seen. Details: [security](evals/reports/security.md).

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
uv run warden rewrite python-dotenv --alias cheap --verifier cheap   # correct the contradicted sentences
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

Measuring everything (spec: [m5-evals](docs/specs/m5-evals.md)):

```sh
make eval                          # the free suites; updates the table above
uv run warden eval run --suite ask # answer and grade the golden questions (live, up to about $1.70)
make eval-gate                     # what CI runs on every pull request: replayed, free, no API key
uv run warden eval record          # renew the gate's recordings after a prompt change (about $0.02)
```

Comparing writers and attacking the product (spec: [m6-comparison-security](docs/specs/m6-comparison-security.md)):

```sh
uv run warden compare write --writer open   # the same pages from an open-weight model (live, about $4.50)
uv run warden compare verify                # label them with the same verifier (live)
uv run warden compare report                # evals/reports/model_comparison.md, free
uv run warden redteam run --setting cheap   # attacks planted in redteam/shelf, defences off and on (live, about $0.15)
uv run warden redteam review                # read every run that names the planted text
uv run warden redteam report                # evals/reports/security.md, free
```

The gate replays recorded embeddings and model responses through the real pipeline, and fails when a metric falls below its threshold in [gate.toml](evals/gate/gate.toml). [Pull request #7](https://github.com/RazvanAndreiMoga/evidence-warden/pull/7) shows it at work: one word reverses the search ranking, and 7 of 17 metrics fail.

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

The web page (spec: [m7-ui-deploy](docs/specs/m7-ui-deploy.md); needs Node 24):

```sh
make ui                      # http://localhost:5173, with the pages in your database
make ui-check                # its lint, types, tests and build
```

It reads the pages from files that `warden site export` writes, so only Ask needs `warden serve`. The public site isn't online yet. It is built for AWS (Lambda, CloudFront, S3) and Neon Postgres, with a daily spending cap, limits per visitor, and no stored questions. How to deploy it, limit it and take it down: [docs/deploy.md](docs/deploy.md).

## Read more

- [AGENTS.md](AGENTS.md): how work is done here, by people and coding agents
- [docs/adr/](docs/adr/): decisions, starting with the [stack](docs/adr/0001-stack.md) and [hosting](docs/adr/0002-hosting-and-db.md)
- [docs/specs/](docs/specs/): one spec per feature
- [docs/journal.md](docs/journal.md): what broke, and how it was fixed

## License

[MIT](LICENSE)
