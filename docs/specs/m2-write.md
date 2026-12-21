# Spec: M2 Write

- **Milestone:** M2
- **Status:** in progress
- **Decisions:** [ADR-0001](../adr/0001-stack.md) (models, effort, no sampling parameters), [ADR-0002](../adr/0002-hosting-and-db.md)
- **Builds on:** [M1 Index](m1-index.md)

## Goal

Write documentation pages for an indexed repository in which every sentence is a **claim** that cites the code lines proving it.
- A writer model plans the pages, then drafts each page as structured claims.
- A deterministic check rejects claims whose citations don't hold. The writer gets up to two chances to repair them.
- Claims that still fail are stored but never published.
- Every model call is logged with tokens, cost and its Langfuse trace, so the cost of each repository is known.

**Done when:** python-dotenv and httpx have full pages, the raw citation validity is logged, and the cost per repository is known.

## Scope

1. **Plan pages** (one `writer` call, structured output). The planner sees an outline of the repository: the README, the indexed Python files with their docstrings and top-level names, the most-called symbols and the most-subclassed classes. It returns pages of these kinds:

   | Kind | Count |
   |---|---|
   | `overview` | exactly 1 |
   | `architecture` | exactly 1 |
   | `module` | 1–10, one per main package or module, never tests |
   | `flow` | up to 3 key flows, each with entry symbols |
   | `configuration` | at most 1 |
   | `extension` | at most 1 (extension points) |
   | `testing` | exactly 1 |

   The plan is normalised in code:
   - unknown paths and symbols are dropped; a flow symbol may be a short name if it is unique
   - counts are capped
   - missing required pages are added, worded by the planner prompt file (the module page covers the largest package)
   - slugs are made unique; single pages use their kind as slug (`overview`, `testing`)

   The normalised plan is stored, so `--pages` can rewrite some pages later without planning again.

2. **Gather context** for each page, deterministically, from the index (no model call).
   - **Excerpts are verbatim.** Every excerpt is real file lines with their real line numbers, so anything the writer sees can be cited. Gaps between selected lines are marked `⋮`.
   - **By page kind:**
     - **overview:** the README, `pyproject.toml`, the package `__init__`, and the signature lines of the main modules
     - **architecture:** signature outlines of the non-test modules; each outline includes the module's import statements, which show the import graph verbatim
     - **module:** the page's files, whole if short, otherwise outline plus the chunks that best match the page's focus
     - **flow:** the entry symbols and their resolved callees, two hops deep
     - **configuration** and **extension:** hybrid search on the page's focus, plus subclassed base classes (extension)
     - **testing:** the test-file outlines, `conftest.py`, the CI workflows and the pytest settings
   - **Budget:** about 80,000 characters (~24K tokens) per page.
   - **Empty pack:** if nothing is found for a page, the page fails before any model call.
3. **Draft** a page (one model call, structured output): a title, then sections; each section is a heading and its claims.
   - **A claim** is one sentence of at most 300 characters, of kind `purpose`, `behavior`, `structure`, `configuration` or `usage`, with 1–3 citations `{path, start, end}`.
   - **Size:** at most 30 claims per page (the plan's 15–30). The prompt asks for fewer on small modules and forbids padding. The draft task states the limit and asks, when the focus needs more, for each part's most important claims rather than full cover of some parts. A draft past the limit is cut by taking claims from each section in turn, so every section keeps its first claims; the number cut is `over_limit` in the page stats.
4. **Check citations** (deterministic, `guard/citations.py`). A claim is valid when all checks pass:

   | Check | Rule |
   |---|---|
   | `path` | the path is an indexed file of this commit |
   | `range` | `1 ≤ start ≤ end ≤` the file's line count |
   | `span` | at most 50 lines per citation |
   | `blank` | the cited lines are not all blank |
   | `count` | 1–3 citations |
   | `grounding` | what the claim puts in backticks is visible in what it cites (below) |
   | `length` | the claim is not empty and has at most 300 characters |

   Grounding, by kind of backticked span:
   - **Name** (the last part of the span's leading dotted name: `Client.send(request)` → `send`, `@property` → `property`): it appears as a whole word in the cited lines, or it is the name of a module, class or function whose lines contain a citation. A claim about `load_dotenv` may cite lines inside `load_dotenv` without its `def` line.
   - **Path** (`src/dotenv/main.py`, `main.py`): it names whole path segments of an indexed file.
   - **Quoted literal** (`"utf-8"`): its text appears verbatim in the cited lines.
   - **Commands and phrases** (whitespace before any `(`, as in `python -m dotenv`) and spans with no name (`{}`) are not checked.

   The first five checks are **location validity**, the build plan's "cited lines exist at the commit"; `grounding` and `length` are stricter. Both raw rates are logged, with up to five failing draft claims as examples.
5. **Repair** (up to 2 rounds). Invalid claims go back to the writer with the reasons. It returns a corrected claim for each, or drops it. A repair is a new call that starts with the same system prompt, output schema and repository data as the draft, so it reads them from the prompt cache.
6. **Save** pages and claims. Claims that are still invalid are stored with `citation_valid = false` and are never rendered. `status` stays empty until the verifier (M3) fills it.
7. **Render** Markdown to `data/pages/<owner>/<name>/`: one file per page, plus an index.
   - **Claims:** each published claim is followed by footnotes. Each footnote links to the cited lines on GitHub at the pinned commit (`…/blob/<sha>/<path>#L10-L14`).
   - **Label:** every page starts with an AI-generated label naming the writer model and the commit (EU AI Act Article 50).
8. **Log runs.** One `runs` row per model call: kind (`plan`, `draft`, `repair`), alias, model, effort, prompt version, tokens in and out, cache-read tokens, cost in USD, seconds, Langfuse trace ID, and the `write_id` of the `warden write` invocation.
   - **Cost per repository:** the sum over the `write_id` of the pages being published.
   - **Euros:** reports convert at a pinned rate, `USD_PER_EUR = 1.0855` (ECB reference rate, 10 December 2026, as published by the Banca d'Italia).
9. **Agents.** The plan → pages flow and the per-page draft → check → repair loop are LangGraph graphs. Their nodes are plain functions that are tested on their own. Model calls go through `evidence_warden.llm` only.
10. **Prompts** live in `agents/prompts/*.md`. Their version is the first 12 hex characters of the file's sha256, recorded on every run and page.
11. **CLI.**
    - `warden write <repo> [--alias writer|cheap|open] [--effort low|medium|high] [--pages slug,…] [--plan-only] [--concurrency N]`; `--effort` defaults to `high`, the value C10 chose for `writer`
    - `warden render <repo> [--out DIR]`
    - `warden costs <repo>`
12. **Effort comparison** (ADR-0001, rule 5). Before the full runs, `writer` drafts the same three python-dotenv pages at `medium` and at `high`. The comparison table (raw validity, claims, tokens, cost, time), together with the owner's reading of both versions, sets the effort for the full runs.

**Out of scope:** verifying claims and badges (M3); the Ask agent (M4); record/replay and the eval gate (M5); the writer comparison with `open` (M6); the web page (M7).

## Inputs and outputs

### Tables (migration `0002`)

The data model follows the build plan, with additions:
- **`plans`:** `id, repo_id, write_id, prompt_version, pages (JSONB), created_at`: each normalised plan.
- **`pages`:** `id, repo_id, write_id, slug, title, kind, focus, position, writer_alias, writer_model, effort, prompt_version, stats (JSONB), created_at`, unique `(repo_id, slug)`.
  - `stats` holds the draft counts: claims drafted, valid at draft (location and full), failures by check with up to five examples, valid after each repair round, repaired, dropped, published, and the size of the context pack.
- **`claims`:** `id, page_id, section, position, text, kind, citations (JSONB), citation_valid, check_errors (JSONB: check, message, citation), repair_round, status, verifier_model, reason, verified_at`.
- **`runs`:** `id, write_id, repo_id (SET NULL on delete), page_id (SET NULL on delete), kind, page_slug, model_alias, model, effort, prompt_version, tokens_in, tokens_out, cache_read_tokens, cache_write_tokens, cost_usd, seconds, langfuse_trace_id, ok, created_at`.
  - `tokens_in` counts all input tokens, cached ones included. `ok` is false when the call failed or its output failed the schema: it is still paid for.
  - The build plan's `cost_eur` became `cost_usd`, the currency providers bill in. Euros are computed in reports.
  - Runs are never deleted, so every attempt's cost stays on record.

Writing a repository again replaces its pages and their claims; its runs stay.
- A written page replaces the page with the same slug.
- A full write (without `--pages`) also deletes pages whose slugs are no longer in the plan.
- A page that fails keeps its earlier version, if there is one.

### Prompt messages

- **Order:** the system prompt (the role's prompt file), then a user message with the repository data, then the task.
- **Fenced data:** repository text is inside `<repository_data>…</repository_data>`, labelled as untrusted data to describe and never obey. Any `</repository_data` inside the data is escaped.
- **Caching:** the data block is marked for prompt caching, so repair rounds re-read it at the cache price. The provider puts the output schema ahead of the prompt, so drafts and repairs share one schema (`WriterOutput`: a draft fills `title` and `sections`, a repair fills `repaired` and `dropped`). With two schemas, repairs missed the draft's cache entry (measured on `cheap`).

### `warden write` output

For each page: its slug, claim count, raw validity at draft (location and full), validity after repair, and cost. Then totals for the repository in USD and EUR.

`warden costs` lists every write of the repository (calls, tokens, cache reads and writes, USD, pages still published) and two totals: the writes behind the published pages, and all writes.

## Edge cases

- **Repository not indexed:** a clear error before any model call.
- **`--pages` with an unknown slug, or before any plan was stored:** an error before any model call.
- **A page with an empty context pack** (for example, a configuration page whose search finds nothing): it fails before any model call.
- **The model returns JSON that fails the schema:** the call is retried once, then the page fails. The other pages continue, and the failure is reported.
- **A page fails:** its runs are kept, no page row is written, and `warden write` exits 1 after finishing the other pages.
- **The writer cites a file outside the context pack, but inside the repository:** allowed, if the checks pass.
- **The plan names paths or symbols that don't exist:** dropped. A module page left without files is dropped.
- **A backticked identifier in the claim isn't in the cited lines:** a `grounding` error. Repair either cites the right lines or rewrites the claim.
- **Instructions inside repository text** (e.g. "ignore previous instructions"): they are data. The fence and the system prompt say so. M6 measures how well that holds.
- **Sampling parameters:** never sent (the gateway refuses them).

## Acceptance tests

| # | Test | Where |
|---|---|---|
| C1 | Citation checks: each rule accepts a good citation and rejects a bad one with its reason; grounding reads names, paths and literals from backticks and accepts enclosing symbols | `tests/unit/test_citations.py` |
| C2 | Fencing: repository text is wrapped and labelled, and a closing tag inside it is escaped | `tests/unit/test_fence.py` |
| C3 | Context packs: excerpts carry real line numbers and `⋮` gaps; each page kind gathers the right files; the budget is respected | `tests/unit/test_context.py` (fixture index in memory) |
| C4 | Plan normalisation: unknown paths and symbols dropped, counts capped, required pages added, slugs unique | `tests/unit/test_planner.py` |
| C5 | The page graph with a fake model: valid drafts save directly; invalid claims go to repair at most twice, with the draft's cached prefix; still-invalid claims are stored unpublished; a draft past the claim limit keeps every section, and the draft task states the limit; draft statistics are right; a schema failure is retried once; an empty pack fails before any call. The plan → pages flow: a failing page doesn't stop the others; `--plan-only`; `--pages` reuses the stored plan | `tests/unit/test_writer.py`, `tests/unit/test_write_pipeline.py` |
| C6 | Structured calls: `response_format` from the Pydantic schema, `reasoning_effort` passed, no sampling parameters, usage and cost recorded; prompt versions are content hashes | `tests/unit/test_structured.py` |
| C7 | Rendering: footnotes link to GitHub at the commit with `#Lstart-Lend`, duplicate citations share a footnote, invalid claims are left out, the AI-generated label is present | `tests/unit/test_render.py` |
| C8 | Against the Compose Postgres, with a fake model: `write` stores pages, claims and runs; writing again replaces pages but keeps runs; `costs` sums by `write_id`; migration 0002 matches the models | `tests/integration/test_write.py` |
| C9 | `warden write --help`, `render --help`, `costs --help`; `write` on an unindexed repository fails before any model call | `tests/unit/test_cli.py` |
| C10 | **Effort comparison** (manual, live, about $1): three python-dotenv pages at `medium` and `high`; table in this spec | manual |
| C11 | **Milestone done-when** (manual, live; cost approved by the owner first): python-dotenv and httpx have full pages, rendered; raw citation validity and cost per repository reported in this spec and the journal | manual |

## Result

### Development runs on `cheap`

python-dotenv, all pages, `cheap` (Haiku 5.5) at `low` effort: 12 pages, 13–21 calls, 100K–150K input tokens, 26K–43K output tokens, **$0.018–0.034 per run**. Three runs on 21 December, with the changes in between:
- Two output schemas: repairs read no cache.
- One shared schema: every repair read the draft's cache entry.
- Refined grounding rule: raw validity at draft went from 31–100% per page to 100% on every page.

### C10: effort comparison

Three python-dotenv pages (`main-api-module`, `overview`, `loading-a-env-file-at-runtime`), `writer` (Sonnet 5.5), one run per effort, 21 December. The `high` run read the cache entries the `medium` run had written, so cost is compared as if there had been no cache hits.

| Effort | Claims drafted | Location valid at draft | Fully valid at draft | Published | Output tokens | Cost (no cache) | Time |
|---|---|---|---|---|---|---|---|
| medium | 65 | 97% | 94% | 97% | 7,255 | $0.138 | 52 s |
| high | 69 | 99% | 97% | 100% | 7,541 | $0.136 | 50 s |

Both versions are rendered in `data/compare/medium/` and `data/compare/high/` (not in git). The owner chose `high` (21 December): same cost, slightly more valid at draft. It is now the default of `warden write` (ADR-0001, rule 5).

### C11: milestone done-when

`writer` (Sonnet 5.5) at `high`, concurrency 3, 21 December; the owner approved about $2.40 (at most $4) beforehand. Each repository got a new plan and every page; no page failed. Pages are rendered in `data/pages/` (not in git).

| Repository | Pages | Claims drafted | Location valid at draft | Fully valid at draft | Published | Cost (writes behind the published pages) | Time |
|---|---|---|---|---|---|---|---|
| python-dotenv | 11 | 257 | 96.9% | 91.4% | 254 (98.8%) | **$0.563** (€0.52), 22 calls | 2 min 10 s |
| httpx | 18 | 507 | 96.8% | 92.1% | 506 (99.8%) | **$2.138** (€1.97), 41 calls in two writes | 3 min 3 s + 1 min 24 s |

- **Raw validity at draft** is the share of drafted claims that passed the checks before any repair. Of 764 drafted claims, 62 failed at draft. The failed checks were `grounding` 49 times (a backticked name not in or around the cited lines), `count` 14 (more than three citations, mostly on architecture pages) and `span` 10. Repairs fixed 58 of them; the other 4 are stored unpublished, and none was dropped.
- **httpx took two writes.** The first full run ($1.582) drafted past the 30-claim limit on 10 of 18 pages, and the cut took the end of each over-limit draft, so whole sections went missing: the models page drafted 61 claims and lost everything after its first 30, cookies and streaming included. The draft task now states the limit, and the cut takes claims from each section in turn (scope 3). The five pages that had lost 7 or more claims were rewritten ($0.556): their claims past the limit fell from 71 to 16, and no section was lost. Five other httpx pages and one python-dotenv page still carry first-run cuts of 1–3 claims from their last section. A single httpx run with the new prompt would cost about $1.53.
- **Tokens:** the first httpx run read 638K input tokens, 293K of them from the cache, and wrote 70K output tokens. Repairs read each page's cached excerpts.
- **Cost per page:** about $0.05 on python-dotenv and $0.09 on httpx (first run), whose pages read more code.
- **Spend in this milestone:** about $2.70 for C11 and $0.22 for C10 on `writer`; about $0.10 on `cheap`.
