# ADR-0001: Stack and model aliases

- **Status:** accepted
- **Date:** 2026-12-20
- **Decider:** Răzvan-Andrei Moga

## Context

The build plan fixes the stack layer by layer and the *roles* of the models, but leaves the concrete models, and the embedding model, to this ADR. Two constraints shape the choices:

- **Budget.** About €100–150 for all one-off model runs, and €20 a month for the live demo.
- **Measurement integrity.** The project's claim is that its numbers are honest. Model choices must not quietly favour one side of a comparison.

Prices below were taken on 2026-12-20: from the Anthropic price list, the live OpenRouter model catalogue (`/api/v1/models`) and Voyage's pricing page. They are in USD per 1M tokens.

## Decision

### Stack

As planned:
- Python 3.12 with uv
- tree-sitter for parsing
- PostgreSQL 16 + pgvector with SQLAlchemy 2 and Alembic
- LangGraph with Pydantic v2 structured outputs
- LiteLLM as the model gateway and Langfuse for tracing
- FastAPI with server-sent events, and the official MCP Python SDK
- a small React + Vite + TypeScript UI
- Docker Compose locally, and AWS via SAM in production (ADR-0002)

M0 fixes these specifics:

| Layer | Choice |
|---|---|
| Python | 3.12 (pinned in `.python-version`), managed by uv; `uv.lock` is committed and CI installs with `--locked` |
| Quality gates | ruff (format + lint), mypy `strict`, pytest; pre-commit runs them, plus detect-secrets and basic file hygiene |
| Model gateway | LiteLLM **1.114.2**, the same version for the Python SDK and the proxy image (`ghcr.io/berriai/litellm:v1.114.2`) |
| Tracing | Langfuse Cloud, **EU region** (`https://cloud.langfuse.com`), fed by LiteLLM's `langfuse_otel` callback (OpenTelemetry) |
| Local database | `pgvector/pgvector:0.8.7-pg16-trixie`: the same pgvector version Neon runs in production (ADR-0002) |
| CLI | Typer (`warden`) |
| Settings | pydantic-settings; secrets as `SecretStr` |

Each of the remaining parts is added to `pyproject.toml` in the milestone that first needs it, not before.

### Model aliases

| Alias | Model (LiteLLM name) | In / out $ per 1M | Why |
|---|---|---|---|
| `writer` | `anthropic/claude-sonnet-5-5` | 2.00 / 10.00 | Planned as frontier, Claude Sonnet class |
| `verifier` | `openrouter/openai/gpt-6.2-sol` | 2.00 / 10.00 | A different family from the writer, at the same price |
| `asker` | `anthropic/claude-sonnet-5-5` | 2.00 / 10.00 | Planned as mid-price. In the current Claude line-up (Haiku 0.10 → Sonnet 2 → Opus 4 → Fable 8), Sonnet is the middle. To be revisited in M7 with measured cost per question. |
| `judge` | `openrouter/qwen/qwen3.8-2.4t-a95b` | 2.00 / 6.00 | Used only in evals. Starts outside the Claude family; M5 picks the final judge by measurement (see below). |
| `judge-alt` | `openrouter/openai/gpt-6.3-astra` | 8.00 / 40.00 | The second judge candidate, for the comparison in M5 only |
| `judge-ref` | `anthropic/claude-opus-5-5` | 4.00 / 20.00 | Same family as `asker`: measured to show the family effect, never the judge |
| `cheap` | `anthropic/claude-haiku-5-5` | 0.10 / 0.50 | Planned as small and cheap, for development and the CI gate |
| `open` | `openrouter/qwen/qwen3.8-2.4t-a95b` | 2.00 / 6.00 | Planned as open-weight, Qwen class. This is the strongest Qwen whose weights are published (it has a Hugging Face ID). |
| `open-small` | `openrouter/qwen/qwen3.8-27b` | 0.25 / 2.00 | The second open-weight writer of the M6 comparison: small enough for one large GPU |
| `embed` | `voyage/voyage-code-4`, 1024 dimensions | 0.12 / – | Code-specific; the first 200M tokens are free |

Rationale for the choices that weren't obvious:

- **The verifier is not Claude.** In M6 the writer changes (Claude vs Qwen) while the verifier stays fixed. A Claude verifier would be grading its own family's writing in that comparison, and self-preference bias would favour the frontier side. GPT-6.2 Sol costs the same as the writer. If M3 calibration (kappa against my 150 labels) comes out below 0.6, the first fix is to move up to `openai/gpt-6.3-astra` (8 / 40), which is a config change.
- **Why `open` is not `qwen4-max`.** The "Max" Qwen models are API-only: no weights are published. The newest open-weight Qwen 4 model (`qwen4-35b-a3b`, 0.02 / 0.15) is far smaller. M6 adds a small model as a second data point, `open-small`: Qwen 3.8 27B, because its size is the only thing that changes from `open`: same maker, same generation.
- **The judge is chosen by measurement, and starts outside the Claude family.** The plan asked for "the strongest model". What a judge actually needs is to agree with a careful human, and model *family* turns out to matter as much as size.
  - **Evidence:**
    - LLM judges favour output from their own model family, not only their own output.
    - A study that controls for answer quality found significant family bias in the Claude and GPT families ([Play Favorites](https://arxiv.org/abs/2508.06709), 2025).
    - Another found a significant same-family lift for every family it tested ([Who Judges Matters](https://arxiv.org/abs/2609.17857), 2026).
    - The size varies by task, and part of the effect is the judge finding familiar text more predictable.
    - A stronger Claude judge (Opus or Fable) doesn't remove the effect; a judge from another family does.
  - **The rule:**
    - An evaluator never grades output from its own family.
    - The verifier (GPT) grades the Claude and Qwen writers.
    - The judge (Qwen) grades the Ask agent's Claude answers.
    - A unit test enforces this.
  - **Why Qwen 3.8 first:** it is the cheapest non-Claude candidate, at roughly $1–2 per full eval run. GPT-6.3 Astra costs about $6.
  - **How M5 decides:**
    - Run Qwen 3.8 and GPT-6.3 Astra on the 30 answers I label myself, and keep the cheaper one that agrees with my labels well enough.
    - Run Opus 5.5 as well, as a same-family reference. It shows how large the family effect is on this task, but it can't be chosen while the Ask agent is Claude.
    - The whole comparison costs about $5, and its agreement table goes in the README.
- **Embeddings: voyage-code-4.** The Ask agent embeds questions live, so the model must be an API. It is code-specific, which matters for the Recall@10 ≥ 0.8 target. It is effectively free at this project's volume. The optional general-vs-code experiment can use `voyage-4`: same key, same 1024 dimensions, so the `vector(1024)` column doesn't change. M1 must send `input_type="document"` when indexing and `input_type="query"` when searching.

### Rules that follow from this

1. **No sampling parameters.** The plan had the verifier run "at temperature 0". That isn't possible any more:
   - Claude 5.x models reject `temperature`/`top_p`/`top_k` with an HTTP 400.
   - None of the current OpenAI models on OpenRouter accept `temperature`.

   Repeatability comes from fixed prompt files, structured outputs and record/replay in CI instead. The gateway never sends sampling parameters. (Journal, 2026-12-20.)
2. **Prices are pinned, not fetched.** Costs come from LiteLLM's price map.
   - **What the map covers:** it has cache-read and long-context prices. Flat per-token prices would overstate cost once the writer uses prompt caching.
   - **Pinned to the bundled copy:** by default, LiteLLM downloads the newest map when it is imported, so the same code could report different costs on different days. `LITELLM_LOCAL_MODEL_COST_MAP=True`, set both in the app and in the proxy container, keeps the copy bundled with 1.114.2.
   - **Unknown models:** a model that copy doesn't know (today the Qwen 3.8 models, for `open`, `open-small` and `judge`, and GPT-6.3 Astra, for `judge-alt`) gets explicit prices, cache reads included, in `infra/litellm/config.yaml`.
   - **Checked by a test:** a unit test confirms that every alias produces a non-zero cost.

   The 2026-12-20 map agrees with the table above.
3. **Fallbacks only where measurement doesn't depend on the model.**
   - `asker` falls back to `cheap` (a live-demo availability fallback).
   - `writer`, `verifier`, `judge` (with its two comparison aliases), `open` and `open-small` have **no** fallbacks: a silent model switch would corrupt every number built on them.
   - Every run records the model that actually answered (`runs.model`).
4. **Reproducible open-weight runs.** OpenRouter may route one model to different hosts and quantizations. M6 pins each open-weight writer to one host (`provider.only`, `allow_fallbacks: false`) and reports which host served it: Fireworks for `open`, which doesn't state its precision (no host of this model does), and Crusoe for `open-small`, unquantized (bf16).
5. **Effort is tuned, not defaulted.** Defaults differ between models (Sonnet 5.5: `high`; Haiku 5.5 and Opus 5.5: `medium`). M2 measures quality against cost for `writer` at two effort levels before the full runs. Result (21 December, spec m2-write C10): `high` cost the same as `medium` and was valid more often at draft, so `writer` runs at `high`, the default of `warden write`.

## Consequences

- Five external accounts: Anthropic, OpenRouter, Voyage, Langfuse and (later) AWS. Their keys live only in `.env` and, in development, only inside the proxy container.
- Switching any model is a one-line change to `infra/litellm/config.yaml`, plus an update to this table. A unit test fails if `src/` ever names a provider model directly.
- The model comparison and the calibration can each change one alias without touching code.

## Alternatives considered

- **A Claude verifier (same family, separate prompt).** Allowed by the plan, and needs fewer keys. Rejected because of the M6 self-preference risk.
- **OpenAI or Google direct instead of OpenRouter.** Direct APIs give native structured outputs and data controls, but cost one more key each. OpenRouter covers both the verifier and `open` with one key; it can be revisited if structured-output support through OpenRouter turns out to be weak.
- **`voyage-code-3`.** It is now listed among Voyage's older models, with no free tokens and a higher price (0.18).
- **A Claude judge (Fable 5.2, then Opus 5.5).** Strongest and simplest, but it would grade Claude answers. Kept as a measured reference in M5.
- **OpenAI or Titan embeddings.** These are general-purpose, not code-specific; the code-vs-general question is better answered by the optional experiment.

## Changes

- **2026-12-20:** `judge` moved from `claude-fable-5-2` to `claude-opus-5-5`, for cost, before any eval ran.
- **2026-12-20:** `judge` moved from `claude-opus-5-5` to `qwen3.8-2.4t-a95b`, before any eval ran: family bias matters more than size here (see rationale). M5 confirms the choice by measurement.
- **2026-12-23:** added `judge-alt` and `judge-ref`, so that M5 can compare the judge candidates without editing the config between runs.
- **2026-12-23:** the judge stays on Qwen 3.8. The rule, fixed before any label existed, asked for a kappa of at least 0.6 on both labels; it reached 0.93 on both, so the other two candidates were not run. OpenRouter must not send Qwen to Alibaba's endpoint, which ignores the output schema.
- **2026-12-23:** `asker` runs at `low` effort, chosen on the 18 tuning questions (rule 5; spec m5-evals).
