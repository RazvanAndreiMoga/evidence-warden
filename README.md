# EvidenceWarden

**Documentation for Python code in which every sentence links to the lines that prove it.** One AI model writes it. A second one, from another company, checks each sentence against those lines and nothing else. What it finds false is rewritten or left out.

<!-- headline:start -->
| 85.2% | 0.77 | €2.00 |
|:---:|:---:|:---:|
| of 1,204 sentences confirmed by the checking model | agreement of that model with the owner's labels on 150 sentences (Cohen's kappa) | to write and check the documentation of a repository, on average |
<!-- headline:end -->

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/page-dark.png">
  <img src="docs/images/page-light.png" alt="A page about httpx clients. The sentence “Passing timeout=None explicitly disables the timeout, whereas omitting it uses the client default” is selected. Beside it: the label Confirmed, the checking model's reason, and lines 94 to 114 of httpx/_client.py.">
</picture>

Three open-source projects are documented this way: python-dotenv, httpx and fastapi. You can read the pages, ask questions about the code, or give your own coding agent the same tools through MCP.

> **Status:** the public site is built but not online yet. The launch is planned for 10 January 2027. Until then, [run it locally](#run-it-locally).

## How it works

![Offline: a repository is indexed, a model writes sentences with their lines, code checks the citations, and a second model verifies each sentence. Failed citations are repaired, contradicted sentences rewritten or left out. Online: the web page, the Ask agent and the MCP server only read the result.](docs/architecture.svg)

The expensive work happens once per release, offline. The public site only reads the result, so visitors can only spend a fixed budget, and Ask closes when the day's part of it is used up.

### How a sentence is checked

1. **The writer must show its evidence.** Claude Sonnet 5.5 gets numbered excerpts of the code, and returns each sentence together with the lines that prove it.
2. **Code checks the citation.** The lines must exist, and the code names in the sentence must appear in them or in the function around them. A sentence that fails goes back to the writer, twice at most.
3. **Another model checks the meaning.** GPT-6.2 Sol sees the sentence and its lines, but not who wrote it or why. It answers *confirmed*, *plausible* (the lines show only part of it), *unverifiable* or *contradicted*, with a reason that readers can see.
4. **A contradicted sentence isn't published.** The writer gets the reason and one more chance, and the new sentence is checked like the first.
5. **The checker is checked too.** The owner labelled 150 sentences. In 30 of them one detail had been made false on purpose, and the checking model caught all 30.

## Results

The three repositories are pinned to one commit each, and every number comes from `warden eval run`. Targets were set before the first run and are shown even when missed.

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
What the numbers say:

- **The writer stays a frontier model.** On the same 44 pages, the checker confirmed 80.3% of the frontier model's first drafts, 76.1% of a large open-weight model's and 71.6% of a small one's. The large one also cost more per confirmed sentence. [Model comparison](evals/reports/model_comparison.md)
- **Planted instructions didn't work, with or without the defences.** 24 attacks hidden in a repository, in three wordings each, all failed on the production models. That is good news about the models and says little about the defences. [Security](evals/reports/security.md)
- **CI notices when a change makes the system worse.** It replays the recorded pipeline on every pull request and compares 20 metrics with their thresholds, for free. In [pull request #7](https://github.com/RazvanAndreiMoga/evidence-warden/pull/7), one changed word reverses the search ranking, and 7 of the 17 metrics of that time fail.

## Limitations

- **"Confirmed" is a model's judgement.** It means that the cited lines show what the sentence says. No person reviews the pages.
- **The checker is stricter than the owner.** Of 20 sentences it rejected on real pages, the owner found only 5 false. So most rejected sentences were fine, and most of its *plausible* ones too.
- **Nobody measured what the pages leave out.** Every sentence can be true and an important one missing.
- **The question set is small.** 34 held-out questions give a wide interval around the share of correct answers.
- **The filter for planted instructions is weak.** It finds 39.6% of wordings it hasn't seen. The other defences don't depend on it: the tools can only read, citations are checked by code, and links and HTML are removed.
- **Python only.** The call graph is made without running the code, so fewer than half of all calls lead to a definition. Many of the others go to builtins and outside libraries.

## What broke

A few of the problems in the [journal](docs/journal.md), which has all of them:

- **The citations were valid and the sentence was still false.** A page said that `unset_key` returns None for a missing file, and cited the right lines. The code returns a tuple. No check of the citation can see that, which is why a second model reads the meaning.
- **Whole sections disappeared.** The writer ignored the limit of 30 sentences a page and wrote up to 61. The code kept the first 30, so the end of the page was paid for and thrown away. The limit is now part of the task, and what is still too long is cut evenly.
- **A defence could have been used as a weapon.** Lines that give orders to an AI model may not be cited. At first that also ruled out every range around such a line, so one planted comment per function would have silenced the Ask agent. Now only the line itself is cut out.
- **The judge answered in prose one time in five.** One of the companies that host the judge model ignored the required format, although it lists the feature. Leaving that host out fixed it.
- **On Windows, a file with an emoji was never searched for secrets.** The library for it reads files in the system's encoding, takes what it can't decode for binary, and says nothing. It was right on Linux, where CI ran. CI now replays the whole pipeline on Windows and macOS too.
- **Two long runs never ended.** The model had answered, but Python on Windows was waiting, without a time limit, for a local connection that never came. It now waits 5 seconds and tries again.

## Run it locally

It runs on Windows, macOS and Linux. You need [uv](https://docs.astral.sh/uv/), Docker, Node 24 and GNU make. On Windows, `winget install ezwinports.make` installs make, and the commands work in PowerShell and Git Bash. On macOS, make comes with `xcode-select --install`.

**Without any key,** see the whole pipeline replayed from recorded model answers, in about two minutes after the installation:

```sh
git clone https://github.com/RazvanAndreiMoga/evidence-warden.git
cd evidence-warden
make install
cp .env.example .env
make up SERVICES=postgres
make eval-gate
```

**With two keys,** document python-dotenv yourself. Put `ANTHROPIC_API_KEY` and `VOYAGE_API_KEY` into `.env`. The Voyage AI account needs a payment method, although the free tokens cover this.

```sh
make up
make demo
make ui
```

`make up` starts Postgres and the LiteLLM proxy. `make demo` indexes python-dotenv, then writes and checks its pages on a cheap model, for about $0.12. `make ui` shows them on `http://localhost:5173`. This takes about 6 minutes, most of it waiting for the model, plus the first download of the Docker images. To ask questions on that page, run `uv run warden serve` in a second terminal; an answer costs about 2 cents.

Each step on its own, the full pipeline and all the measurements: [docs/development.md](docs/development.md).

## Use it from your coding agent

The MCP server gives an agent read-only tools: code search, symbols, callers and callees, line ranges, and the published sentences with their labels. Claude Code finds it in [.mcp.json](.mcp.json) when you open this repository. For Cursor, put this into `~/.cursor/mcp.json`, with the path of your clone (on Windows too with `/`, as in `C:/code/evidence-warden`):

```json
{
  "mcpServers": {
    "evidence-warden": {
      "command": "uv",
      "args": ["run", "--quiet", "--directory", "/path/to/evidence-warden",
               "python", "-m", "evidence_warden.mcp_server"]
    }
  }
}
```

While `warden serve` runs, a client that speaks streamable HTTP can use `http://127.0.0.1:8000/mcp`.

## Decisions and documents

- [ADR-0001](docs/adr/0001-stack.md): the stack and the models, and [ADR-0002](docs/adr/0002-hosting-and-db.md): hosting and database
- [docs/specs/](docs/specs/): one spec per feature, written before the code, with its acceptance tests and results
- [docs/deploy.md](docs/deploy.md): how the public site is deployed, limited and taken down
- [AGENTS.md](AGENTS.md): how people and coding agents work here

## License

[MIT](LICENSE)
