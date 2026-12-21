# Spec: M3 Verify

- **Milestone:** M3
- **Status:** in progress
- **Decisions:** [ADR-0001](../adr/0001-stack.md) (the verifier is not Claude; effort is tuned; no sampling parameters; kappa below 0.6 moves the verifier to GPT-6.3 Astra)
- **Builds on:** [M2 Write](m2-write.md)

## Goal

A second model, from another family than the writer, checks every published claim against the code it cites, and the owner measures how far to trust that check.
- The verifier sees only the cited lines, a few lines around them, and the header lines of the classes and functions they sit in. It never sees the writer's prompt, the page, or anything the writer produced except the claim and its citations.
- It labels each claim `confirmed`, `plausible`, `unverifiable` or `contradicted`, with a one-line reason.
- Contradicted claims are never published. The other claims are rendered with a badge.
- The owner labels 150 claims by hand. A calibration script compares the verifier with those labels: Cohen's kappa with a bootstrap interval, and a confusion matrix.

**Done when:** all three repositories are verified, and the kappa and the confusion matrix are computed from the owner's 150 labels.

## Scope

1. **Select claims.** `warden verify` checks every claim of the repository's current pages whose citations passed the checks (`citation_valid`). Invalid claims are never published, so they are not verified. `--pages` limits the run to some pages. Verifying again replaces the earlier labels.

2. **Verifier context** (deterministic, no model call). For each citation:
   - the cited lines, plus `MARGIN = 3` lines on each side, clipped to the file;
   - the header lines (`def …:` or `class …:`) of every class and function whose lines contain the citation. A header longer than 6 lines shows its first 3 lines and its last.

   Excerpts use the writer's format: `### path`, numbered lines, `⋮` for left-out lines. The verifier sees the claim's text and citations only: not its page, section or kind, not the writer model, and none of the writer's context pack.

3. **Batches.** Claims are grouped by the file of their first citation, across pages, and sorted by line. A batch holds at most 12 claims and about 40,000 characters of excerpts; its excerpts include every file its claims cite. Within a batch the claims get local ids `c1`, `c2`, …. Batches run in parallel (`--concurrency`, default 4).

4. **Labels** (one structured call per batch, schema `VerifierOutput`: one `{id, label, reason}` per claim). The definitions are the same for the verifier and the owner; they live in the verifier prompt file:
   - **confirmed:** the cited lines, read with the code around them, show everything the claim says.
   - **plausible:** the cited lines show part of the claim, and nothing shown contradicts the rest; the rest depends on code that the cited lines don't show.
   - **unverifiable:** the cited lines don't show the claim (they are about something else), and nothing shown contradicts it.
   - **contradicted:** the code shown makes some part of the claim false, even a small detail: a name, a value, a condition, a return value, a count.

   A true claim that cites the wrong lines is therefore not `confirmed`: the label is about whether the citations prove the claim, which is what a reader is promised. The reason is one sentence; longer reasons are cut to 300 characters.

5. **Missing and extra labels.** Every claim of a batch must get exactly one label.
   - Ids the batch doesn't have are ignored. For a repeated id, the first label counts.
   - Claims left without a label go to one more call with only those claims. Claims still without a label stay unverified, are reported, and make `warden verify` exit 1.
   - A schema failure is retried once (as in M2); then the batch's claims stay unverified.

6. **Save.** Each claim gets `status`, `reason`, `verifier_model`, `verifier_alias`, `verifier_effort`, `verifier_prompt_version`, `verify_id` and `verified_at`. `status` is empty until a claim is verified. Rewriting a page (M2) replaces its claims, so the new claims start unverified.

7. **Render** (`warden render`, M2 scope 7, extended):
   - `contradicted` claims are never rendered.
   - Each other claim ends with a badge after its footnotes: ✅ confirmed, 🟡 plausible, ⚪ unverifiable, and ⏳ when it is not verified yet.
   - The page label names both models: "An AI model (`writer`) wrote this page … A second AI model (`verifier`) checked each sentence against the lines it cites", followed by a legend for the badges. A page with no verified claim keeps the M2 wording.
   - The index lists, per page, the published claims and how many are confirmed.

8. **Runs and cost.** One `runs` row per verifier call, kind `verify`, as in M2.
   - The `runs.write_id` column becomes `runs.job_id`: the id of the CLI invocation that made the call, a write or a verify (migration `0003`). `pages.write_id` and `plans.write_id` keep their names.
   - `warden costs` lists writes and verifications. Its totals: the writes behind the published pages, the verifications behind the current labels, and everything.

9. **Calibration set** (`warden calibration build`). 150 claims, 50 per repository, chosen without looking at the verifier, so the verifier's effort can be tuned on them before the full run.
   - **40 page claims** per repository, drawn at random from its published claims.
   - **10 altered claims** per repository: 10 other random published claims, each rewritten by `cheap` (prompt `alterer.md`) so that exactly one checkable detail is false according to the cited lines. The citations stay the same. An altered claim must still pass the deterministic citation checks and must differ from its source; otherwise the next random claim is tried.
   - The 150 items are shuffled across repositories. Sampling and shuffling use a fixed seed (default 2026), which is recorded.
   - Each item keeps its repository and commit, so it stays valid after its page is rewritten. It is stored in `evals/datasets/calibration_set.jsonl`, with its origin (`page` or `altered`), the page slug, and for altered items the source text and the change.

10. **Labelling** (`warden calibration label`), in the terminal.
    - One claim at a time: its text, then each citation with its GitHub link and the same code the verifier sees, cited lines highlighted.
    - Keys: `1`–`4` for the four labels, `n` to add a note first, `b` to go back one claim, `s` to skip, `?` for the label definitions, `q` to quit.
    - The labeller never shows an item's origin, the change, the source claim or any verifier label.
    - Every label is saved at once to `evals/datasets/labelled_claims.jsonl` (`{item, label, note, labelled_at}`; a later line for the same item replaces an earlier one). It resumes at the first unlabelled item.

11. **Calibration run** (`warden calibration run [--alias verifier] [--effort …]`). It verifies the 150 items with the same context, batching and prompt as `warden verify` (batches are formed within each repository), then compares with the owner's labels.
    - **Confusion matrix:** owner's label (rows) against the verifier's (columns).
    - **Cohen's kappa** (unweighted, four labels), with a 95% percentile bootstrap interval (2,000 resamples, seed 2026), and the observed agreement.
    - **Contradicted as the positive class:** the verifier's precision and recall, and the count of claims the owner calls contradicted that the verifier confirmed: the errors that would publish a false sentence with a ✅.
    - **Altered claims:** the share the verifier labels contradicted, among those the owner labels contradicted.
    - **Per repository:** the same counts, and kappa where every label occurs.
    - **Stability:** for page items whose claim is still stored with a label, the agreement between this run and the stored label (batches differ between the two runs).
    - The verifier's labels go to `evals/reports/calibration/<alias>-<effort>.jsonl` and the report to `evals/reports/calibration.md`, with the alias, model, effort, prompt version, date, counts and cost. Runs are recorded with kind `calibrate` (and `alter` for building the set).

12. **Effort** (ADR-0001, rule 5). After the owner has labelled, the calibration run is made at `low` and at `medium` (and at `high` if those two differ). The effort with the best kappa for its cost becomes the default of `warden verify`, and the full verification runs at it. A first probe through OpenRouter (21 December) returned no reasoning tokens at `medium` or `high`, so effort may change nothing for this model; the calibration runs settle it.

13. **Prompts:** `verifier.md` (sections `system`, `labels`, `task`) and `alterer.md` (`system`, `task`), versioned by content hash as in M2. Repository text is fenced as data in both.

14. **CLI.**
    - `warden verify <repo> [--alias verifier|cheap] [--effort low|medium|high] [--pages slug,…] [--concurrency N]`. `cheap` is for development only: it is from the writer's family, so the command prints a warning, and its labels never feed a reported number.
    - `warden calibration build [--seed N] [--per-repo 40] [--altered 10]`
    - `warden calibration label`
    - `warden calibration run [--alias verifier|cheap] [--effort …] [--concurrency N]`

**Out of scope:** the drift check (re-verifying claims whose lines changed: SHOULD in the plan); the web page badges (M7); the judge and its calibration on Ask answers (M5).

## Inputs and outputs

### Tables (migration `0003`)

- **`claims`** gains `verify_id` (String 32, indexed), `verifier_alias`, `verifier_effort`, `verifier_prompt_version`. `status`, `verifier_model`, `reason` and `verified_at` exist since `0002`.
- **`runs.write_id`** is renamed `runs.job_id`, with its index.

### Files

- `evals/datasets/calibration_set.jsonl`: `{id, repo, commit, page, origin, text, citations, source_text, change}`, one line per item, in labelling order.
- `evals/datasets/labelled_claims.jsonl`: `{item, label, note, labelled_at}`, appended as the owner labels.
- `evals/reports/calibration/<alias>-<effort>.jsonl`: `{item, label, reason}` from each calibration run.
- `evals/reports/calibration.md`: the latest report.

### `warden verify` output

Per page: claims verified, and counts per label. Then totals per label, claims left unverified, and cost in USD and EUR.

## Edge cases

- **Repository not indexed, or no pages:** a clear error before any model call.
- **A claim cites three files:** its batch carries excerpts from all three.
- **Two claims cite overlapping lines:** their excerpts merge; each claim still lists its own citations.
- **The model labels an id twice, or an id that doesn't exist:** the first label counts; unknown ids are ignored.
- **A claim gets no label after the second call:** it stays unverified, is reported, and the command exits 1.
- **Instructions inside repository text:** data, as in M2; the verifier prompt says so.
- **An altered claim fails the citation checks, or equals its source:** the next random claim is tried; after 5 failures in a row the build stops with an error.
- **The calibration set's commit is not the indexed commit:** an error, since the excerpts would be wrong.
- **The labeller is interrupted:** every label given so far is already saved.
- **A label occurs in neither the owner's nor the verifier's labels:** its row and column are still shown; kappa is computed over the labels that occur.
- **Sampling parameters:** never sent.

## Acceptance tests

| # | Criterion | Test |
|---|---|---|
| C1 | Verifier context: cited lines ± 3, clipped; headers of enclosing classes and functions; long headers shortened; no page, section, kind or writer model in the prompt | `tests/unit/test_verifier.py` |
| C2 | Batches: grouped by the first cited file, sorted by line, at most 12 claims and the character budget; a claim's other files are included | `tests/unit/test_verifier.py` |
| C3 | Labelling with a fake model: labels applied by local id; unknown and repeated ids handled; missing claims retried once, then left unverified; a schema failure retried once; runs recorded with kind `verify` | `tests/unit/test_verifier.py` |
| C4 | Rendering: contradicted claims left out; badges per status, ⏳ for unverified; the label names the verifier when any claim is verified; the index counts confirmed claims | `tests/unit/test_render.py` |
| C5 | Calibration set: deterministic for a seed; 40 + 10 per repository; altered claims differ from their sources, pass the checks, and their sources are not among the page claims; failed alterations fall through to the next claim | `tests/unit/test_calibration.py` |
| C6 | Labeller with scripted keys: labels saved at once; note, back, skip and quit; resumes at the first unlabelled item; never prints origin, change or source | `tests/unit/test_calibration.py` |
| C7 | Metrics: confusion matrix; kappa on a textbook example (0.4); bootstrap interval reproducible for a seed; precision and recall of contradicted; altered catch rate | `tests/unit/test_metrics.py` |
| C8 | Against the Compose Postgres, with a fake model: migration 0003 matches the models; `verify` stores labels and runs; rewriting a page leaves its new claims unverified; `costs` lists the verification | `tests/integration/test_verify.py` |
| C9 | `warden verify --help` and the `calibration` commands' help; `verify` on a repository without pages fails before any model call; `--alias cheap` prints the family warning | `tests/unit/test_cli.py` |
| C10 | **Verifier probe** (manual, live, < $0.01): structured output and cost reporting through OpenRouter | manual |
| C11 | **Effort tuning** (manual, live): calibration runs at two or three efforts on the labelled set; table in this spec | manual |
| C12 | **Milestone done-when** (manual, live; cost approved by the owner first): all three repositories verified; kappa, its interval and the confusion matrix in `evals/reports/calibration.md` and this spec | manual |

## Result

### C10: verifier probe

21 December, `verifier` (GPT-6.2 Sol through OpenRouter), five calls, $0.0075 in total.
- Structured output (`json_schema`, strict) works through LiteLLM and OpenRouter, and OpenRouter returns the cost (`usage.cost`), which LiteLLM reports as `response_cost`.
- On a five-claim test with one false claim per code snippet, every label was right, including a claim that was wrong only for odd-numbered lines.
- `reasoning_effort` at `medium` and `high`, and OpenRouter's own `reasoning.effort`, all returned 0 reasoning tokens, and the cost matched the visible output. C11 measures whether effort changes the labels.
- With a vague system prompt, the model returned an empty list of labels. The prompt now asks for one label per claim id, and missing labels are retried (scope 5).

### fastapi pages (prerequisite)

Written with M2's `warden write` (`writer` at `high`), 21 December: 15 pages, 444 claims, 93.5% location-valid and 86.0% fully valid at draft, all 444 published after repair, **$1.92** (€1.77) in 30 calls. The planner chose 9 module pages, 2 flows, an extension page and no configuration page.

### Calibration set

Built 21 December with seed 2026: 150 items, 40 page claims and 10 altered claims per repository, shuffled. `cheap` made the 30 altered claims in 32 calls ($0.014); 2 alterations failed the checks and the next claims were used. Checked without reading the items, to keep the owner's labelling blind: one altered claim of 30 adds a negation word, the median altered claim is as long as its source, and a median of 3 words differ.

A development run of `warden calibration run --alias cheap` (no owner labels yet; 54 calls, $0.028) labelled 28 of the 30 altered claims contradicted and 1 of the 120 page claims. Its output was deleted, so that it can't hint at which items were altered.
