# Spec: M0 Setup

- **Milestone:** M0
- **Status:** implemented
- **Decisions:** [ADR-0001](../adr/0001-stack.md), [ADR-0002](../adr/0002-hosting-and-db.md)

## Goal

A repository where every later milestone can start coding at once:
- one command checks the code
- one command starts the local services
- one command proves that a model call goes through LiteLLM and lands in Langfuse

## Scope

1. **Python project.** uv, Python 3.12, with the `src/evidence_warden` package and a `warden` console script.
   - Tooling: ruff (format + lint), mypy (strict), pytest, pre-commit.
2. **Local services.** `infra/docker-compose.yml` runs Postgres 16 with pgvector, plus the LiteLLM proxy.
   - Both bind to `127.0.0.1` only.
3. **Model aliases.** `infra/litellm/config.yaml` defines the seven model aliases (roles and models in ADR-0001): `writer`, `verifier`, `asker`, `judge`, `cheap`, `open` and `embed`.
   - **Prices:** they come from LiteLLM's bundled price map, which knows cache-read and long-context prices. It is pinned with the LiteLLM version through `LITELLM_LOCAL_MODEL_COST_MAP=True`, because LiteLLM otherwise downloads the latest map when it is imported.
   - **Unknown models:** a model the map doesn't know gets explicit prices in the config.
4. **Model gateway.** `evidence_warden.llm` is the only module that calls models.
   - It accepts an alias, never a provider model name.
5. **Settings.** `evidence_warden.config.Settings` reads the environment and `.env`.
   - Secrets are `SecretStr` and never appear in `repr` or logs.
6. **`warden doctor`.** A command that checks the local setup; see below.
7. **CI.** `.github/workflows/ci.yml` runs `make check`, the pre-commit hooks, and the Postgres integration test on every pull request and on every push to `main`.

Out of scope: database schema and migrations (M1), the in-process LiteLLM SDK mode for production (M7), and eval workflows (M5).

## Inputs and outputs

### `make` targets

| Target | Does | Needs |
|---|---|---|
| `make install` | `uv sync --locked`, installs the git hooks | uv |
| `make check` | ruff format check, ruff lint, mypy, unit tests | nothing external |
| `make up` / `make down` | start / stop the Compose services (`SERVICES=postgres` starts just one) | Docker, `.env` |
| `make test-integration` | tests marked `integration` | Postgres running |
| `make smoke` | `warden doctor --live` | `.env` with real keys, `make up` |

### `evidence_warden.llm.complete(alias, messages, *, trace_id=None, **params)`

- **Input:** an `Alias` (except `embed`), chat messages, and an optional 32-hex trace ID.
- **Output:** the LiteLLM `ModelResponse`.
- **How it calls:** through the proxy, as model `litellm_proxy/<alias>`.
- **Trace ID:** when given, it is sent as a W3C `traceparent` header and as Langfuse trace metadata, so the call can be found in Langfuse.

### `warden doctor [--live]`

| Check | Passes when |
|---|---|
| `database` | it connects to `DATABASE_URL` and the `vector` extension is available |
| `proxy` | `GET /v1/models` on the proxy lists every alias in `Alias` |
| `langfuse` (`--live` only) | one `cheap` call succeeds, and Langfuse's observations API (`GET /api/public/v2/observations`, filtered by the call's trace ID) lists it within the timeout |

It prints one line per check. The exit code is 0 only if every check passes.

## Edge cases

- **No `.env`:** Settings fall back to the local Compose defaults, and `make check` still passes.
- **Unknown alias or provider name passed to `complete`:** it raises `ValueError` before any network call.
- **`embed` passed to `complete`:** it raises `ValueError`, because embeddings get their own function in M1.
- **Proxy is down or the master key is wrong:** the `proxy` check fails with the HTTP status or connection error, not a traceback.
- **Langfuse is slow to ingest:** the live check polls until a timeout (default 60 s), then fails with a hint to check the keys and the region.
- **Langfuse rejects the keys (401/403):** the live check fails at once.
- **Langfuse answers any other non-200 status** (for example 410 from a retired endpoint): the live check fails at once with the status and the start of the reply, instead of waiting for the timeout.
- **Provider keys:** these live only in the proxy container's environment. The application process never reads them in development.

## Acceptance tests

| # | Test | Where |
|---|---|---|
| A1 | `Settings` reads `.env`/environment; defaults match `.env.example`; secrets hidden in `repr` | `tests/unit/test_config.py` |
| A2 | The LiteLLM config defines each of the seven aliases exactly once. Every model has a known provider prefix, keys come only from the environment, there are no sampling parameters, and only `asker` has a fallback. | `tests/unit/test_litellm_config.py` |
| A3 | The config loads into a `litellm.Router` (the M7 production path). A mocked call on every alias gets a cost above zero. | `tests/unit/test_litellm_config.py` |
| A4 | No provider model name appears in `src/` (AGENTS.md rule 6) | `tests/unit/test_no_hardcoded_models.py` |
| A5 | `complete` calls `litellm_proxy/<alias>` with the proxy URL and master key. It sends the trace headers, and it rejects `embed` and unknown names. | `tests/unit/test_llm.py` |
| A6 | `doctor` reports pass/fail correctly for the proxy and Langfuse checks (HTTP mocked). The Langfuse check queries the v2 observations API with the trace ID and a time window, ignores other traces, and fails fast on 401/403 and on unexpected statuses. | `tests/unit/test_doctor.py` |
| A7 | `warden --help` and `warden doctor --help` work | `tests/unit/test_cli.py` |
| A8 | Against the Compose Postgres: connect, create `vector`, run a distance query | `tests/integration/test_postgres.py` |
| A9 | **Milestone done-when:** `make check` passes locally and in CI, and `make smoke` shows the `cheap` call's trace in Langfuse | manual |
