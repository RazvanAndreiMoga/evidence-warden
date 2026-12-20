# Journal

Problems and surprises, recorded as they happen. Newest first. This feeds the README's "What broke" section.

Format: **date: what happened.** Why it happened, and what was done about it.

---

## 2026-12-21 (M1)

- **Voyage's trial limits would have made indexing take hours.** Without a payment method, Voyage allows 3 requests and 10K tokens a minute. Its rate-limit page doesn't say so; the 429 reply does. At that rate fastapi (900K tokens) would take about 1.5 hours per full index. The owner added a card. The free tokens still apply, so indexing all three repositories cost $0 and took under 4 minutes. The embedder retries 429s with backoff anyway, and stores each batch in a cache as soon as it is paid for.
- **Our own secrets scan flagged the pinned commit SHAs.** A 40-character hex string looks like a high-entropy secret. The inline allowlist marker only works when `pragma:` comes directly after `#`: `# public commit SHA  pragma: allowlist secret` was ignored. The explanation now sits on its own comment line.
- **detect-secrets has two modes, and only one fits.** `scan_line` is meant for one-off strings: it searches eagerly and flagged words like `return`. Whole-file scanning, with the allowlist filter turned off, flags only real candidates: 31 in httpx and 43 in fastapi, all fake test credentials and docstring examples. They are redacted anyway; line numbers don't move.
- **Star imports hid half of httpx's call graph.** httpx's `__init__.py` re-exports everything with `from ._client import *` and similar lines, so 885 calls like `httpx.get(...)` in the tests didn't resolve. Following star imports raised resolved calls from 22% to 43%. Most of the rest are builtins and outside libraries, correctly left unresolved.
- **Files are read from git, not from a checkout.** This machine's git has `core.autocrlf=true`, so a checkout would rewrite line endings, and symlinks in a checkout could point outside it. The indexer reads blobs straight from git's object store instead. Lines are split on `\n` only: `str.splitlines()` also splits on form feeds and Unicode line separators, which would shift line numbers away from GitHub's.
- **fastapi ships instructions for coding agents.** Its repository contains `fastapi/.agents/skills/*.md`, written as instructions to AI coding agents. They are indexed as ordinary text. This is a real-world case for M6: repository text that addresses agents must be treated as data.
- **Search smoke test: 10 of 10, unchanged queries.** The queries were committed before the first search. The weakest result was fastapi's `encoders.py`, at rank 5 behind `routing.py` and `_compat`. Search wasn't tuned to the smoke set; the golden questions in M4 and M5 measure retrieval properly.
- **Schedule:** M1 was planned for 20–23 December; the code and the done-when check finished on the 21st, which makes up the day M0 lost.

## 2026-12-20 (M0)

- **The first `make smoke` failed although the trace was in Langfuse.** Langfuse Cloud removed `GET /api/public/traces` on 2026-11-16; it now answers 410 Gone. `doctor` treated every status other than 200 and 401/403 as "not ingested yet", so it waited the full 60 s and then blamed the keys or the region. The trace was there all along, found through `GET /api/public/v2/observations` (which needs a `fromStartTime`/`toStartTime` window). `doctor` now uses that endpoint, and any unexpected status fails at once with the status and the start of the reply. The 410 reply also contained a paragraph addressed to coding agents, asking them to pass a message on to the user. Under AGENTS.md rule 8 that is data, not an instruction: it was shown to the owner and nothing else was done with it.
- **CI failed on a test that passed locally.** Typer forces coloured output when `GITHUB_ACTIONS` is set, and the colour codes split `--live` in the help text, so the assertion failed only in CI. Reproduced with `GITHUB_ACTIONS=true`; the CLI tests now strip colour codes before comparing text. First catch for CI, on the first pull request.
- **"Verifier at temperature 0" is no longer possible.** Claude 5.x models reject `temperature`, `top_p` and `top_k` with an HTTP 400. On OpenRouter, none of the GPT-6.x models list `temperature` as a supported parameter either. Repeatability now comes from fixed prompt files, structured outputs and recorded responses in CI, and the gateway refuses sampling parameters outright. See ADR-0001, rule 1.
- **LiteLLM downloads its price map when it is imported.** By default it fetches the latest price list from GitHub, so cost figures could change between runs without any change of version, and tests touch the network. Fixed by setting `LITELLM_LOCAL_MODEL_COST_MAP=True` in the app, the tests and the proxy container.
- **Some models are missing from LiteLLM's price map.** The 1.114.2 map knows the Claude, GPT and Voyage models we use, but not `qwen3.8-2.4t-a95b`. Its prices are set explicitly in `infra/litellm/config.yaml`, and a test checks that every alias produces a non-zero cost.
- **Pydantic warns about LiteLLM's own types.** With warnings treated as errors, these `ReadOnly` notices from inside LiteLLM failed the test suite. The filter now ignores exactly that message and still treats every other warning as an error.
- **The secrets baseline breaks between Windows and Linux.** On Windows the detect-secrets hook rewrites `.secrets.baseline` with `\` paths and CRLF line endings, so it no longer matches on Linux CI. Its only entries were false positives (`api_key: os.environ/...` lines), so the hook now skips those lines, and fake keys get inline `pragma: allowlist secret` comments instead of baseline entries.
- **The first mypy run takes about a minute**, because it analyses all of LiteLLM. Later runs use the cache and take about 8 s.
- **The Windows machine was missing tools.** It had no GNU make and no GitHub CLI, and git was set to `core.autocrlf=true`. Installed `ezwinports.make` and `GitHub.cli` with winget; a new shell is needed before `make` is on the PATH. `.gitattributes` forces LF so that shell scripts and YAML stay identical on Linux CI.
- **Things that changed since the plan was written (16 Dec):**
  - `voyage-code-3` is now one of Voyage's older models, with no free tokens; `voyage-code-4` is the current code model.
  - Neon's free plan grew to 1 GB per project.
  - Qwen's "Max" models are API-only, so the open-weight comparison uses a Qwen model whose weights are published.
- **Schedule:** M0 was planned for 17–19 December and ran on the 20th, so M1 starts one day late.
