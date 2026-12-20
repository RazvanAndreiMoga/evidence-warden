# Journal

Problems and surprises, recorded as they happen. Newest first. This feeds the README's "What broke" section.

Format: **date: what happened.** Why it happened, and what was done about it.

---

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
