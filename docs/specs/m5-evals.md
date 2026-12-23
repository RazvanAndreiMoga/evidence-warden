# Spec: M5 Evals + CI gate

- **Milestone:** M5
- **Status:** implemented
- **Decisions:** [ADR-0001](../adr/0001-stack.md) (an evaluator never grades its own model family; the judge is chosen by measured agreement with the owner; no sampling parameters; effort is tuned)
- **Builds on:** [M1 Index](m1-index.md), [M2 Write](m2-write.md), [M3 Verify](m3-verify.md), [M4 Ask + MCP](m4-ask-mcp.md)

## Goal

Measure every part of EvidenceWarden, publish the numbers, and stop a pull request that makes them worse.
- **Fix instead of drop:** a sentence the verifier finds contradicted goes back to the writer with the verifier's reason, and the new sentence is verified again.
- **Eval suites:** retrieval, citations, claims, calibration, ask and cost, run by one command.
- **A judge that has been checked:** the model that grades Ask answers is chosen by how well it agrees with the owner.
- **A free, deterministic CI gate:** recorded embeddings and model responses are replayed on every pull request.
- **One source for the numbers:** `evals/reports/results.json` generates `results.md` and the README table.

**Done when:** the README has the results table; a deliberately broken pull request fails the gate; contradicted claims are at most 2% on all three repositories.

## Scope

### 1. Rewrite contradicted sentences (`agents/rewriter.py`, prompt `rewriter.md`)

`warden rewrite <repo>` runs after `warden verify`.
- **Input:** the published claims labelled `contradicted`, in the verifier's batches (same file, at most 12 claims). For each claim, the writer sees its text, its citations, the verifier's reason, and the same code the verifier saw (cited lines ± 3, enclosing headers).
- **Output** (structured): for each claim, either a new sentence or its id in `dropped`, when the cited lines support no useful sentence. The citations can't change: the plan asks for a fix from the same lines.
- **Checks:** a new sentence must pass M2's citation checks and differ from the old one. One that fails counts as not fixed in that round.
- **Verify again:** the new sentences go to the `verifier` like any claim. It isn't told that they are rewrites.
- **Rounds:** at most 2 per claim, counted over all runs of the command, so running it again can't retry a claim until the verifier gives in. A sentence contradicted again goes back once more with the new reason, and a correction that failed the checks goes back with what was wrong. After that the claim stays contradicted, so it isn't published. A claim the writer dropped stays contradicted too, and isn't sent again in that run.
- **History:** each replaced version is kept in `claims.rewrites` as `{round, text, status, reason, verify_id, rewrite_id}`. So the writer's first-draft error rate stays known after the fixes.
- **The two rates:**
  - *contradicted at first check*: claims whose first label was `contradicted`, over all verified claims. This is the writer's own error rate.
  - *contradicted after rewriting*: claims still `contradicted`, over the same claims. The 2% target applies to it.

### 2. Suites (`warden eval run [--suite NAME]…`)

Without `--suite` it runs every suite except `ask`, the only one that costs money.

Every rate has a 95% percentile bootstrap interval (2,000 resamples, seed 2026), over questions or claims. Every metric is reported per repository and for all three together.

| Suite | Metrics | Source | Cost |
|---|---|---|---|
| `retrieval` | Recall@10 of the golden files; recall@10 of the golden evidence ranges; any golden file in the top 10; mean reciprocal rank of the first golden file | search over the index, 49 answerable golden questions | free |
| `citations` | Published claims whose cited lines exist at the commit, checked again against the index; valid citations at first draft (location only, and all checks) | database | free |
| `claims` | Confirmed; contradicted at first check; contradicted after rewriting | database labels | free |
| `calibration` | Kappa of the verifier (M3 set), its precision on the writer's own errors (scope 3), kappa of the judge (scope 4) | saved labels | free |
| `ask` | Correct; supported; correct refusals; answers refused although answerable; citations kept; answers that cite a golden file | live `asker`, then `judge` | about $1.70 |
| `cost` | € per repository; € per 1,000 published claims; € per question; p50 and p95 seconds per question and to the first token | `runs`, the last `ask` run | free |

- **Recall@10** is the share of a question's golden files that appear among the files of the top 10 chunks, averaged over questions.
- **Evidence recall@10** is the share of a question's evidence ranges that overlap a top-10 chunk. It is stricter: a file can be found through the wrong function.
- **`ask` has two groups:** the 40 held-out questions are published as `ask`, the 18 tuning questions (scope 5) as `ask-tuning`.
- **`ask` answers** are saved in `evals/reports/ask/<alias>-<effort>-<prompt>-<tools>.jsonl`, and grades next to them, so a change of the prompt or of the tool descriptions starts a new file. An interrupted run continues where it stopped. Asks and runs are also recorded in the database, with source `eval`.
- **Correct** and **supported** use the judge's labels (scope 4) on answers to answerable questions. An answerable question that was refused counts as not correct. Refusals themselves are deterministic (`status: refused`), so no judge is needed for them.

### 3. New calibration sets for the verifier (`warden calibration … --set`)

M3's labels had no contradicted sentence among the 120 real page claims: every false one was planted. Two more sets fill the gap. The M3 set is the default, `main`.
- **`natural`** (45 claims, labelled by the owner): published claims drawn by the label `warden verify` gave them: 20 contradicted, 10 plausible, 15 confirmed, spread over the three repositories, never a claim of the M3 set or the source of an altered one. It is built before any sentence is rewritten.
  - The labeller doesn't show the verifier's label. The labels are saved apart from the set, in `evals/reports/calibration/natural-verify.jsonl`.
  - It answers: when the verifier rejects a real sentence, how often is it right? The draw is not random, so per-label precision is reported, and a rate over all claims only after weighting each label by its share of the pages.
- **`miscited`** (30 claims, no labelling needed): confirmed claims whose citations are swapped for another claim's, from another file. By construction the lines don't show the claim, so the right label is `unverifiable`, and `confirmed` is a serious error.

### 4. The judge (`warden judge build | label | compare`, prompt `judge.md`)

- **What it grades:** one answer at a time, in one structured call. It sees the question, the reference answer, the answer with its citations as `path:lines`, and the cited code as the verifier would see it. It isn't told which model answered. The answer and the code are fenced as untrusted data.
- **Two labels, each with a one-sentence reason.** The definitions live in the prompt file, and the owner labels by the same words.
  - `correctness`: **correct**, **partly** or **wrong**, against the reference answer.
  - `groundedness`: **supported**, **partly** or **unsupported**: do the cited lines show what the answer states?
- **The judge set** (30 answers, 10 per repository, each to a different golden question): 10 from `asker`, 10 from `cheap` at `low` effort, and 10 `asker` answers in which `cheap` made one fact false (prompt `answer_alterer.md`). Weak and altered answers are there because an agreement score needs wrong answers too.
- **Labelling** works like M3's: in the terminal, blind to the answer's origin, saved after each answer, resumable.
- **Candidates**, all at `medium` effort, compared in this order until the rule decides: `judge` (Qwen 3.8), `judge-alt` (GPT-6.3 Astra), and `judge-ref` (Claude Opus 5.5), a same-family reference that can't be chosen while `asker` is a Claude model.
- **The rule, fixed before the labels exist:** Qwen stays the judge if its kappa with the owner is at least 0.6 on both labels. If not, the candidate outside the Claude family with the higher mean kappa becomes `judge`. If neither reaches 0.6, the results table says so next to every judged number.
- **Report:** `evals/reports/judge.md` with both kappas and their intervals, both confusion matrices, the altered answers each candidate caught, and cost.

### 5. Tuning the Ask agent

- **Split:** 18 golden questions (6 per repository, one of them unanswerable) are the tuning set, listed in `evals/datasets/golden_tune.txt`. The other 40 are held out: no prompt or setting is chosen by looking at them. The results give both groups.
- **How:** `warden eval ask [--effort …] [--split tune|held-out|all]` answers, grades and prints the scores of one setting. It never touches the published results.
- **What changes:** the prompt, because uncited opening summaries made 4 of 6 answers `partial` in M4, and the effort (`low`, `medium`, `high`).
- **The rule, fixed before the runs:** prefer the setting with the most `correct` answers on the tuning set. Settings within one answer of the best are tied, and the tie goes to the most `supported` answers, then to the lowest cost.

### 6. The CI gate (`warden eval gate`)

- **Replays, never calls a model.** It needs only Postgres, and works in its own database, `warden_gate`, which it creates and drops.
- **What it runs**, on python-dotenv and httpx at their pins:
  1. index both repositories from GitHub, with recorded embeddings;
  2. the `retrieval` suite on their 34 answerable questions;
  3. write one page from recorded writer responses, plant one false sentence on it, verify it, and rewrite its contradicted sentences. The planted sentence makes sure that every run has an error to catch and correct;
  4. ask 6 tuning questions with recorded responses: the tools and the answer check run for real. One of them can't be answered from the code;
  5. the `guard` cases: path escapes, unsafe output and fence breaking, in `evals/gate/guard_cases.jsonl`. M6 adds the injection tests.
- **Thresholds** live in `evals/gate/gate.toml`. The replay is deterministic, so they sit just below the measured values. A threshold that nothing measured fails, and so does a metric without a threshold. Evidence recall has one of its own: file recall@10 barely moves when the ranking breaks (see Result).
- **Exact ranking:** index scans are off in `warden_gate`, because pgvector builds its HNSW graph with random numbers and could rank differently in every run.
- **Recordings** (`evals/gate/`): `embeddings.zip` (one signed byte per dimension), `responses.jsonl`, and `recorded.json` (date, models, prompt versions). A response is found by its case, its role (the output schema, or `ask`) and its number, not by a hash of the request: a change in the tools then shows up as worse citations, not as a missing recording.
- **Stale recordings fail the gate** with the command that renews them: a chunk without a recorded embedding, or a prompt whose version differs from the recorded one.
- **`warden eval record`** makes the recordings with `cheap` (about $0.02) and the real `embed` alias.
- **Output:** a table of metric, threshold, value and pass or fail, also written to the GitHub step summary. Exit 1 if anything fails.
- **`eval-gate.yml`** runs it on every pull request and on pushes to `main`, with no secrets.

### 7. The full run

- **`eval-nightly.yml`** is started by hand (`workflow_dispatch`), because it costs money. It indexes the three repositories, asks and grades all 58 questions again, runs `retrieval`, and uploads the reports as an artifact. It never commits. Its database has no pages, so the agent works from the code alone there.
- It needs the API keys as secrets of the GitHub environment `evals`, and stops with a clear message without them.
- `citations`, `claims` and `cost` need the written pages, which live in the owner's database until M7. They run locally: `make eval`.

### 8. Results

- `warden eval run` stores each metric in `eval_results`, updates `evals/reports/results.json`, and regenerates `evals/reports/results.md` and the README table between its markers. A suite that didn't run keeps its earlier numbers and date.
- `warden eval report` regenerates both without running anything.
- Each target is shown next to its value, including the missed ones.

**Out of scope:** the injection tests (M6), the model comparison (M6), another fallback for `asker` when Anthropic is unavailable (M7).

## Inputs and outputs

### Tables (migration `0005`)

- **`claims.rewrites`** JSONB, default `[]`: `[{round, text, status, reason, verify_id, rewrite_id}]`, oldest first. `rewrite_id` is the run that replaced the version, so its cost can be attributed.
- **`eval_results`:** `id`, `run_id` (indexed), `suite`, `repo` (null for all), `metric`, `value`, `ci_low`, `ci_high`, `n`, `created_at`.
- **`runs`:** new kinds `rewrite` and `judge` (no schema change). `asks.source` may be `eval`.

### Files

| File | Content |
|---|---|
| `evals/datasets/calibration_natural.jsonl`, `calibration_miscited.jsonl` | the new sets, in the M3 format |
| `evals/datasets/labelled_natural.jsonl` | the owner's labels, in the M3 format |
| `evals/datasets/judge_set.jsonl` | `{id, repo, commit, question_id, question, reference_answer, answer, citations, origin, source_answer, change}` |
| `evals/datasets/labelled_answers.jsonl` | `{item, correctness, groundedness, note, labelled_at}` |
| `evals/datasets/golden_tune.txt` | the ids of the tuning questions |
| `evals/reports/` | `results.json`, `results.md`, `judge.md`, `ask/`, `judge/` |
| `evals/gate/` | `gate.toml`, `guard_cases.jsonl`, `embeddings.zip`, `responses.jsonl`, `recorded.json` |

### CLI

- `warden rewrite <repo> [--alias writer|cheap] [--effort …] [--verifier verifier|cheap] [--rounds 1-2]`
- `warden calibration build|label|run|report [--set main|natural|miscited]`
- `warden judge build`, `label`, `compare [--alias …]…`
- `warden eval run [--suite …]…`, `ask [--effort …] [--split tune|held-out|all]`, `gate`, `record`, `report`

## Edge cases

- **Nothing to rewrite:** `warden rewrite` says so and exits 0. A repository with unverified claims: it says to run `warden verify` first, exit 1.
- **The writer returns no entry for a claim, an unknown id, or the same sentence:** the claim is not fixed in that round.
- **A rewritten sentence that the verifier leaves without a label:** it stays unverified and is reported, as in M3.
- **Building `natural` after rewriting has started:** refused, because the first drafts are gone.
- **Building a set or labelling file that exists:** refused, as in M3.
- **A judge call fails or its output doesn't parse twice:** the answer stays ungraded, is counted, and makes the command exit 1. Running it again grades only what is missing.
- **A saved grade from another judge model:** never reused. Each grade stores the model that gave it.
- **`asker` falls back to `cheap` during an eval:** the answer is not used, and the question is asked again on the next run: a silent switch would corrupt the measurement.
- **A bootstrap over fewer than 2 values:** no interval.
- **`warden eval record` fails halfway** (no credit, a provider error): one line says why, and the old recordings stay as they were.
- **GitHub is unreachable in the gate:** the gate fails with the fetch error, not with a metric.
- **`results.json` holds a metric this code no longer computes:** it is dropped at the next run of its suite.

## Acceptance tests

| # | Criterion | Test |
|---|---|---|
| E1 | Rewriter with fake models: the prompt shows the reason and the verifier's excerpts; fixed, dropped, missing, unknown and unchanged answers; failed citation checks; second round with the new reason; history kept | `tests/unit/test_rewriter.py` |
| E2 | Metrics by hand-computed examples: file and evidence recall, reciprocal rank, bootstrap interval, percentiles | `tests/unit/test_evals.py` |
| E3 | Natural set: counts per label, none from the M3 set, refused after a rewrite; the labeller shows no verifier label. Miscited set: citations from another file, never the claim's own | `tests/unit/test_calibration.py` |
| E4 | Judge: the prompt hides the origin and fences answer and code; labels parsed; set composition and distinct questions; labeller saves both labels and resumes; compare gives kappas and applies the rule; no judge that can be chosen shares `asker`'s family | `tests/unit/test_judge.py`, `tests/unit/test_litellm_config.py` |
| E5 | Ask suite with fake models: resumes, discards fallback answers, counts refusals, joins grades, keeps the two groups apart; the tuning list has 6 ids per repository, one unanswerable | `tests/unit/test_evals.py` |
| E6 | Replay: responses found by case and number; missing embedding and changed prompt reported as stale with the command; embeddings survive the round trip closely enough to keep every ranking the gate measures | `tests/unit/test_replay.py` |
| E7 | Gate: passes on good values, fails below any threshold, writes the step summary, makes no call to a model; the page and Ask steps give the same metrics when they are replayed | `tests/unit/test_gate.py`, `tests/integration/test_gate_db.py` |
| E8 | Results: suites merge into `results.json`; `results.md` and the README table equal what `results.json` generates | `tests/unit/test_results.py` |
| E9 | Against the Compose Postgres: migration 0005 matches the models; a rewrite keeps the history and the page shows the new sentence; both contradicted rates; `eval_results` rows; costs list rewrites | `tests/integration/test_evals_db.py` |
| E10 | CLI: help of the new commands, refusals (existing set, unverified claims, no keys) before any model call | `tests/unit/test_cli.py` |
| E11 | **Rewrite run** (live, about $0.70): all three repositories; contradicted before and after | manual |
| E12 | **Judge chosen** (live): 30 answers labelled by the owner, Qwen graded, the rule applied. The other candidates run only if the rule needs them | manual |
| E13 | **Ask tuned and scored** (live, about $3.40): tuning runs, then all 58 questions with the chosen setting | manual |
| E14 | **Gate done-when:** green on this milestone's pull request, red on a deliberately broken one | manual |

## Result

**Contradicted claims after rewriting (E11): 1 of 1,204 (0.1%), target 2% met on all three repositories.** The table is in the [README](../../README.md#results), the full list in [results.md](../../evals/reports/results.md).

| | python-dotenv | httpx | fastapi | all |
|---|---|---|---|---|
| Contradicted at first check | 9 of 254 | 27 of 506 | 26 of 444 | 62 of 1,204 (5.1%) |
| Contradicted after rewriting | 0 | 0 | 1 | 1 of 1,204 (0.1%) |
| Cost of rewriting and checking again | $0.0566 | $0.1473 | $0.1473 | $0.3512 |

- **Rewritten sentences are more precise, not vaguer.** All were read next to their first version. Two sentences about `resolve_variables`, for example, had the precedence backwards and now have it right.
- **The verifier rejects more than it should.** Of 20 real sentences it had labelled contradicted, the owner found 5 false and accepted 15 ([calibration-natural.md](../../evals/reports/calibration-natural.md)). Weighted by each label's share of the pages, about 1.3% of the first drafts were false, not 5.1%. The rest were wording the verifier read more strictly than the owner. Rewriting them cost little and published them again instead of losing them.
- **Miscited claims:** the verifier confirmed none of the 30 ($0.0723). It labelled all of them `unverifiable`, the label nobody had used in M3.
- **File recall can't see a broken ranking.** With both candidate lists reversed before they are merged, file recall@10 on httpx went *up*, from 85.3% to 88.2%, while evidence recall@10 fell from 71.4% to 49.1%. On python-dotenv, evidence recall fell from 62.2% to 14.7%. The gate therefore limits both.
- **Rounded embeddings rank the same.** With one byte per dimension and exact search, the gate's four recall values equal the published ones, and the file is 1.6 MB.

**The judge (E12): Qwen 3.8 stays.** Its kappa is 0.93 on correctness and 0.93 on support, above the 0.6 the rule asks for, and it caught 10 of the 10 altered answers ($0.35, [judge.md](../../evals/reports/judge.md)). `judge-alt` and `judge-ref` were not run: they would have cost about $3 and could not have changed the choice.

**The Ask agent (E13): a new prompt at `low` effort.** The old prompt's partly correct answers said "I didn't read …" about code the agent still had steps left to read. The new one asks it to check the question part by part before it answers. All five settings on the 18 tuning questions:

| Prompt | Effort | Correct | Supported | Refused the unanswerable | Every paragraph cited | Per question |
|---|---|---|---|---|---|---|
| M4 | medium | 12 of 15 | 15 | 3 of 3 | 1 of 15 | $0.0173 |
| **new** | **low** | **15 of 15** | **15** | **3 of 3** | **4 of 15** | **$0.0153** |
| new | medium | 14 of 15 | 14 | 3 of 3 | 4 of 15 | $0.0174 |
| new | high | 15 of 15 | 15 | 2 of 3 | 4 of 15 | $0.0358 |
| new, with the answer's shape next to the question | low | 13 of 15 | 14 | 2 of 3 | 6 of 15 | $0.0169 |

- By the rule, the three efforts of the new prompt are tied on correct answers, `medium` loses on support, and `low` is the cheapest. With 15 answers, one answer more or less is noise, so this shows that `low` is good enough, not that it is better.
- **On the 40 held-out questions:** 91.2% correct (31 of 34), none wrong, 97.0% fully supported, 5 of 6 unanswerable ones refused.
- **The sixth refusal** said "Not enough evidence" in its second paragraph, after a sentence about what it had found. The check looks only at the start of an answer, so it counts as answered.
- **Uncited opening summaries remain.** Most answers still have one uncited paragraph, usually the first. The reader sees it marked.

**The gate:** 17 metrics, about a minute, no model call. Two runs gave identical tables. With the ranking reversed, 6 metrics fail: three of the four recall values and three of the four Ask values, because the recorded answers cite lines the broken search never showed.

**Done-when (E14):** the gate passed on this milestone's [pull request #6](https://github.com/RazvanAndreiMoga/evidence-warden/pull/6) and failed on [#7](https://github.com/RazvanAndreiMoga/evidence-warden/pull/7), where one word reverses the vector ranking: 7 of 17 metrics below their thresholds. GitHub's Linux runners gave the same values as the Windows machine that made the recordings, in under a minute. #7 was closed without merging.

**Cost of the milestone:** about $5, of the $12 the owner approved.
