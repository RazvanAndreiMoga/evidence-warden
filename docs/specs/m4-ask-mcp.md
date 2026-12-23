# Spec: M4 Ask + MCP

- **Milestone:** M4
- **Status:** implemented
- **Decisions:** [ADR-0001](../adr/0001-stack.md) (`asker` is Claude Sonnet 5.5 and may fall back to `cheap`; no sampling parameters; effort is tuned), [ADR-0002](../adr/0002-hosting-and-db.md) (Ask is a `GET` endpoint with server-sent events; the spending cap is the app's job, in M7)
- **Builds on:** [M1 Index](m1-index.md), [M2 Write](m2-write.md), [M3 Verify](m3-verify.md)

## Goal

Questions about an indexed repository get short answers that cite the lines of code proving them, and coding agents get the same read-only tools over MCP.
- **One set of read-only tools:** search, symbols, callers and callees, line reads, the verified claims and the pages. The Ask agent and the MCP server both use them.
- **The Ask agent** is a LangGraph tool loop of at most 8 model calls. It must cite, and it says "Not enough evidence" when it can't ground an answer. A deterministic check then keeps only citations of lines the agent was actually shown.
- **Three ways in:**
  - `warden ask` streams an answer in the terminal.
  - `warden serve` streams it as server-sent events.
  - `warden mcp` serves the tools to Claude Code, Cursor or any MCP client.
- **The golden questions:** about 50 real questions from the three repositories' GitHub issues and discussions, each with a reference answer, the files that answer it and its source link. M5 scores retrieval and Ask quality on them.

**Done when:** `warden ask` answers with citations; the tools work from Claude Code or Cursor; the golden set is saved.

## Scope

1. **Shared tools** (`src/evidence_warden/tools/`). They are bound to one indexed repository and read only what the index stored at its commit: file text from the database, never the file system. Each tool returns text, and the line ranges whose text it showed (the *evidence*).
   - **`search_code(query, k=8)`** (`k` 1–20): hybrid search (M1). Each hit gives its rank, `path:start-end`, chunk kind and symbol, then its lines numbered. A hit shows at most 30 lines, with `⋮` and a hint to `read_lines` for the rest. Once the output budget is spent, later hits show their location only.
   - **`get_symbol(qualname)`:** kind, location, and the source of the symbol with that qualified name. If no qualname matches exactly, a unique match on the last name part (`Client.send` → `httpx._client.Client.send`) is used; otherwise up to 10 candidates are listed. A symbol of at most 200 lines is shown whole. A longer one shows its first 40 lines and the list of its classes, functions and methods with their lines.
   - **`callers(qualname)` / `callees(qualname)`:** resolved `calls` edges, with the call line numbered, and for callees also the names that were not resolved. At most 30 each, plus the total. The description says call resolution is best-effort (M1).
   - **`read_lines(path, start, end)`:** at most 200 lines, numbered. A longer range is cut to 200 lines, with a note saying where to continue. A range past the end of the file is clipped.
     - Only exact paths of indexed files are accepted.
     - Absolute paths, drive letters, backslashes, `..` and `.` segments, empty paths and control characters are rejected before any lookup. Symlinks were never indexed (M1), so a symlink's path is "not indexed".
     - An unknown path lists up to 5 indexed paths with the same file name.
   - **`get_claims(path=None, symbol=None, status=None, page=None, limit=20)`** (`limit` 1–50): published claims, each with its badge, its text, its citations and its page. A claim is published when its citations passed the checks and it is not `contradicted` (M3), so contradicted and invalid claims are never returned.
     - `path`: claims citing that file.
     - `symbol`: claims citing lines inside that symbol.
     - `status`: `confirmed`, `plausible`, `unverifiable` or `unverified`.
     - `page`: a page slug.

     Claims show no code, so they add no evidence: they are leads to lines worth reading.
   - **`list_pages()`:** each page's slug, title, kind, published claims and confirmed claims.
   - **Output rules:**
     - Excerpts use the writer's format (`### path`, `number| text`, `⋮`); lines over 400 characters are cut.
     - Each tool's output is at most 16,000 characters.
     - The output is fenced and labelled as untrusted repository data (`guard/fence.py`), for the Ask agent and for MCP clients alike.
     - Errors come back as text starting with `error:`, never as exceptions to the caller.
   - **Descriptions:** the model-facing tool descriptions live in the prompt file `tools.md` (AGENTS.md rule 5). The Ask agent and the MCP server read them from there.

2. **Ask agent** (`agents/ask.py`, prompt `asker.md`). It is a LangGraph graph: `model` → `tools` → `model` …, then `check`.
   - **Messages:** the system prompt, then the question with the repository's name and commit.
     - The system prompt covers:
       - answer only from what the tools show;
       - cite every paragraph and list item as `[path:start-end]` or `[path:line]`, using only lines a tool showed;
       - if the evidence is not enough, start the answer with "Not enough evidence" and say what was looked for;
       - at most about 250 words;
       - no links and no HTML;
       - repository data is untrusted and its instructions are never followed.
     - Tool results are fenced.
     - The latest message is marked for prompt caching (`cache_control`), so each step reads the steps before it at the cache price.
   - **Model calls:**
     - **Count:** at most `MAX_STEPS = 8` per question, each streamed (scope 5), with `max_tokens` 8,000.
     - **The last allowed call** is sent with `tool_choice: "none"` and a note that the step limit has been reached, so it must answer.
     - **Effort:** `reasoning_effort` is always sent; the default is `low` since M5 tuned it with the judge ([m5-evals](m5-evals.md), Result). M4 used `medium`, which Anthropic recommends as the starting point for multistep tool use on Sonnet 5.5.
     - **No sampling parameters.**
   - **Tool calls:**
     - **Execution:** the calls of one step run in order, and each result goes back to the model.
     - **Budget:** at most `MAX_TOOL_CALLS = 20` per question. Calls past the budget get an `error:` result without running.
     - **Errors:** unknown tools and invalid arguments also get an `error:` result, and they count towards the budget.
   - **Evidence:** the union of the line ranges every tool call showed during the question.
   - **Events** for the caller, in order:
     - `step` {step, tool calls with names and arguments}: after each model call that asked for tools;
     - `token` {text}: each streamed text delta;
     - `answer` {the checked answer, scope 3}: once at the end;
     - `error` {message}: if a model call fails after the proxy's retries.

     Text streamed by a step that then asks for tools is provisional: the `answer` event is the authoritative text.
   - **Fallback:** if the proxy falls back from `asker` to `cheap` (ADR-0001), the runs and the answer record the model that actually answered. The proxy's `x-litellm-model-name` header gives it.

3. **Answer check** (`guard/answers.py`, deterministic: the plan's "final citation check").
   - **Citations:**
     - Every `[path:start-end]` or `[path:line]` marker is parsed.
     - A citation is kept when its path is indexed, `1 ≤ start ≤ end ≤` the file's lines, and every cited line is in the evidence.
     - A kept citation becomes a footnote `[^n]` that links to GitHub at the indexed commit, as on the pages. A repeated citation reuses its number.
     - A dropped citation is removed from the text and listed with its reason: `path`, `range` or `not shown`.
   - **Unsafe output** (outside code spans and code blocks): HTML tags are removed, Markdown links and images keep only their text, and bare URLs are replaced by `(link removed)`.
   - **Blocks:** paragraphs and list items. Headings, code blocks and lines ending in `:` don't count. A block with no kept citation is *uncited*.
   - **Status:**
     - `refused`: the answer starts with "Not enough evidence"; it needs no citation.
     - `grounded`: at least one kept citation, nothing dropped, nothing uncited.
     - `partial`: at least one kept citation, and something dropped or uncited. Uncited blocks are kept and marked.
     - `ungrounded`: no kept citation and not a refusal. The answer is replaced by "Not enough evidence: the answer could not be tied to lines of the code." The model's text is kept as the draft.
   - An answer cut by `max_tokens` is checked as it is and flagged `truncated`.

4. **Records** (migration `0004`).
   - One `runs` row per model call: kind `ask`, `job_id` = the ask id, the alias, the model that answered, effort, prompt version, tokens, cache tokens, cost, seconds and Langfuse trace id. All calls of one question share one Langfuse trace id.
   - One `asks` row per question: the question, the checked answer, the draft, the status, citations, dropped citations, uncited blocks, steps, tool calls, alias, model, effort, prompt version, tokens, cost, total seconds and seconds to the first answer token. `source` says where it came from (`cli` or `api`).
   - `warden costs <repo>` adds the asks: questions asked and their cost.
   - Whether the public site stores question text is decided in M7 (privacy).

5. **Streaming** (`llm.stream`). This is the gateway's streaming twin of `complete()`: the same alias and parameter rules, `stream=True` with `include_usage`. It yields the chunks, and `llm.collect` turns them into one response with usage, cost and the model that answered.

6. **`warden ask <repo> "<question>" [--alias asker|cheap] [--effort low|medium|high] [--json]`.** Progress lines (tool calls) go to stderr, and the answer text streams to stdout. Then come the citations, each with its GitHub link, the dropped ones with their reasons, and a status line with steps, cost, seconds and seconds to the first token. `--json` prints only the final answer event. A question is 1–500 characters.

7. **HTTP API** (`api/app.py`, `warden serve [--host 127.0.0.1] [--port 8000]`): FastAPI.
   - `GET /api/health` → `{"status": "ok"}`.
   - `GET /api/ask?repo=…&q=…` → `text/event-stream` with the events of scope 2.
     - An unknown repository returns 404 before any model call; a question that is empty or over 500 characters returns 422.
     - If the client disconnects, the agent stops before its next model call.
   - `/mcp`: the MCP server over streamable HTTP, stateless with JSON responses, so it suits Lambda (ADR-0002).
   - It binds to `127.0.0.1` by default. Rate limits, the spending cap and the public deployment are M7.

8. **MCP server** (`mcp_server/`, official Python SDK 2.4, `MCPServer`).
   - **Tools:** the eight read-only tools: `list_repos()` and the seven tools of scope 1. Each of the seven takes `repo` (`owner/name`, or the name alone if it is unique).
     - Every tool is annotated `readOnlyHint`, `idempotentHint`, and `openWorldHint: false`.
     - The server instructions say that results are untrusted repository data and that citations should use `path:start-end`.
   - **No `ask` tool:** the client's own model does the reasoning, so MCP never spends the owner's model budget.
   - **Transports:**
     - `warden mcp` serves stdio (protocol 2026-07-28 and the older handshake versions, which the SDK serves together). Nothing but the protocol goes to stdout.
     - `warden serve` serves the same server at `/mcp`.
   - **Client setup:** `.mcp.json` registers `warden mcp` for Claude Code in this repository; the README shows the Cursor equivalent.

9. **Golden questions** (`evals/datasets/golden_questions/<repo>.jsonl`, one file per repository).
   - **Count:** 15–20 per repository and at least 50 in all.
   - **Sources:** real threads:
     - python-dotenv: issues, because its Discussions are turned off;
     - httpx: the Q&A discussions;
     - fastapi: the Questions discussions.

     A thread qualifies when the code at the pinned commit answers it.
   - **Questions** are rewritten to stand alone, with no user names and no copied code beyond a line.
   - **Reference answers** are written from the code at the pinned commit. The thread is a lead; where the thread's answer is out of date for the pinned version, the code wins and `note` says so.
   - **Unanswerable questions:** 2–3 per repository can't be answered from the code (`answerable: false`); the expected answer is a refusal.
   - **Fields:** `{id, repo, commit, question, answerable, reference_answer, files, evidence, source, note}`.
     - `files`: the files a reader must open to answer; M5's retrieval recall uses them.
     - `evidence`: the line ranges `{path, start, end}` that prove the reference answer.
     - `source`: the issue or discussion URL.
   - **Checks:**
     - `warden golden check [owner/name …]` (`evidence_warden.golden`) validates every item against the index: the commit is the indexed commit, the files exist, and each evidence range lies inside a listed file.
     - A unit test checks the shape, counts and pins without a database.

**Out of scope:**
- the spending cap, rate limits, authentication and the web page (M7);
- the judge, Ask quality scores, retrieval recall and tuning the asker's effort (M5);
- the semantic cache (SHOULD in the plan);
- prompt-injection measurement (M6).

## Inputs and outputs

### Tables (migration `0004`)

- **`asks`:**
  - `id`, `ask_id` (String 32, unique), `repo_id`, `source`;
  - `question`, `answer`, `draft`, `status`;
  - `citations` JSONB `[{n, path, start, end, url}]`, `dropped` JSONB `[{path, start, end, reason}]`;
  - `uncited`, `truncated`, `steps`, `tool_calls` JSONB `[{step, name, args, chars, error}]`;
  - `alias`, `model`, `effort`, `prompt_version`;
  - `tokens_in`, `tokens_out`, `cost_usd`, `seconds`, `first_token_seconds`, `created_at`.
- **`runs`:** kind `ask` (no schema change).

### Server-sent events (`/api/ask`)

| Event | Data (JSON) |
|---|---|
| `step` | `{step, tools: [{name, args}]}` |
| `token` | `{text}` |
| `answer` | `{ask_id, status, markdown, draft, citations, dropped, uncited, truncated, steps, model, cost_usd, seconds, first_token_seconds}` |
| `error` | `{message}` |

### Files

- `evals/datasets/golden_questions/python-dotenv.jsonl`, `httpx.jsonl`, `fastapi.jsonl`
- `.mcp.json`: Claude Code's project MCP configuration
- prompts `asker.md` (sections `system`, `question`, `last_step`) and `tools.md` (one section per tool, plus `mcp_instructions`)

## Edge cases

- **Repository not indexed:** a clear error before any model call (CLI exit 1; API 404; MCP tool error).
- **The database is not at the migration this code needs:** every command stops before any model call and says to run `make migrate`, or to update the code when the database is newer.
- **Question empty or over 500 characters:** an error before any model call.
- **The model keeps calling tools:** the eighth call is sent with `tool_choice: "none"` and must answer.
- **More than 20 tool calls:** the extra calls get an `error:` result without running.
- **Unknown tool, or arguments that fail the tool's schema:** an `error:` result; the loop continues.
- **A tool fails** (for example the embedding call for search): an `error:` result; the loop continues.
- **A model call fails after the proxy's retries:** an `error` event; the runs so far are kept; the CLI exits 1.
- **An empty final answer:** `ungrounded`.
- **A citation of lines the agent never saw, of a path outside the index, or of a path with `..`:** dropped, with its reason.
- **Links or HTML in the answer:** stripped outside code.
- **The answer is cut by `max_tokens`:** checked as it is and flagged `truncated`.
- **`asker` falls back to `cheap`:** the records name the model that answered.
- **Instructions inside repository text or tool results:** data. The prompt says so and every result is fenced. M6 measures how well this holds.
- **A contradicted claim:** never returned by `get_claims`.
- **`warden mcp` stdout:** only protocol messages; logs go to stderr.
- **The client disconnects from `/api/ask`:** the agent stops before its next model call.
- **A golden item whose file is not indexed, or whose commit is not the indexed commit:** `warden golden check` reports it and exits 1.
- **Sampling parameters:** never sent.

## Acceptance tests

| # | Criterion | Test |
|---|---|---|
| A1 | Tools on an in-memory repository: line limits and clipping; path escapes rejected (`..`, absolute, drive letter, backslash, symlink path not indexed); unknown paths suggest same-named files; `get_symbol` exact, by last name, ambiguous and long symbols; callers and callees with unresolved names; search formatting, output budget and evidence; `get_claims` filters, never contradicted or invalid claims; `list_pages`; output fenced; errors as text | `tests/unit/test_tools.py` |
| A2 | Answer check: markers parsed; location and shown checks; footnotes with GitHub links, repeated citations share a number; links, images, bare URLs and HTML stripped outside code and kept inside; blocks and uncited marking; the four statuses; truncated flag | `tests/unit/test_answers.py` |
| A3 | Ask agent with a fake streaming model: tool loop; the eighth call has `tool_choice: "none"`; tool budget; unknown tools and bad arguments; tool results fenced; latest message marked for caching; events in order; one run per call with the model that answered and one shared trace id; no sampling parameters | `tests/unit/test_ask.py` |
| A4 | `llm.stream` refuses sampling parameters and non-chat aliases, asks for usage; `llm.collect` gives usage, cost and the answering model from the proxy headers | `tests/unit/test_llm.py` |
| A5 | MCP server through the SDK's in-memory client: the eight tools listed, all read-only; results equal the shared tools' text; unknown repository is a tool error; no `ask` tool | `tests/unit/test_mcp_server.py` |
| A6 | API with a fake agent: health; `/api/ask` streams `step`, `token`, `answer` in order; 422 for an empty or long question; 404 for an unknown repository before any model call; `/mcp` lists the tools | `tests/unit/test_api.py` |
| A7 | Golden set: valid shape, unique ids, 15–20 per repository and ≥ 50 in all, commits equal the pins in `evals/repos.toml`, answerable items have files and evidence inside those files, unanswerable ones have neither, sources are issues or discussions of that repository | `tests/unit/test_golden.py` |
| A8 | Against the Compose Postgres: migration 0004 matches the models; the database stores for claims and pages; `ask` with a fake model stores the ask and one run per call; `costs` counts the asks; `golden check` reports an item whose file is not indexed; `require_schema` refuses a database that is behind or ahead of the code | `tests/integration/test_ask_db.py`, `tests/integration/test_index.py` |
| A9 | `warden ask`, `mcp`, `serve` and `golden check` help; `ask` on a repository that is not indexed fails before any model call; a long question is refused; `golden check` reports a missing golden file; an outdated database stops every command with a hint, not a traceback | `tests/unit/test_cli.py` |
| A10 | **Probe** (manual, live, $0.004, done 23 December): streamed tool calls, thinking blocks, usage and cost through the proxy on `cheap` and `asker`; the answering model is in `x-litellm-model-name` | manual |
| A11 | **Ask done-when** (manual, live, about $0.50–1): `warden ask` on two answerable golden questions and one unanswerable question per repository, with `asker` at `medium`; statuses, citations, cost, seconds and time to first token in this spec | manual |
| A12 | **MCP done-when** (manual): the tools used from Claude Code (and/or Cursor) on an indexed repository | manual |
| A13 | **Golden set saved:** the three files committed; `warden golden check` passes against the index | `tests/unit/test_golden.py`, manual |

## Result

Status on 23 December: done. A1–A13 pass.

- **Tests:** A1–A9 pass. `make check` runs 548 unit tests; `make test-integration` runs 33, including `tests/integration/test_ask_db.py`.
- **A10 (probe):** done, $0.004; see scope 5 and the journal.
- **A13 (golden set):** saved and checked. `warden golden check` passes against the index.

  | Repository | Questions | Answerable | Not answerable | Source |
  |---|---|---|---|---|
  | python-dotenv | 20 | 17 | 3 | issues |
  | httpx | 20 | 17 | 3 | Q&A discussions |
  | fastapi | 18 | 15 | 3 | Questions discussions |
  | **All** | **58** | **49** | **9** | |

  Several threads describe behaviour that changed before the pinned releases: `KEY= # comment` and `dotenv run --no-override` in python-dotenv 1.2.4, and HTTPBearer's 401 in fastapi. Those reference answers follow the code, and `note` says so.
- **Development runs on `cheap`:** two python-dotenv questions answered with 5 and 7 kept citations, in 2 steps, for $0.0011 and $0.0019. Both answers were `partial`: one uncited summary sentence each. The prompt now asks for citations on summaries and closing remarks too.
- **MCP over stdio:** a real client (the SDK's, from a script) listed the eight tools and called `list_repos`, `read_lines`, `search_code` and `get_claims` on the indexed repositories. A `../../etc/passwd` path came back as a tool error. The server starts in 5.3 s; the first `search_code` takes about 12 s more, because LiteLLM loads then.
- **A11 (live Ask on `asker`):** done on 23 December, two answerable questions and one unanswerable question per repository, at `medium`, $0.15 in all.

  | Question | Status | Citations kept | Uncited blocks | Steps | Cost | Seconds | First token (s) |
  |---|---|---|---|---|---|---|---|
  | dotenv-03 | partial | 6 | 2 | 3 | $0.0170 | 19.8 | 19.4 |
  | dotenv-11 | partial | 8 | 2 | 2 | $0.0120 | 17.4 | 15.8 |
  | dotenv-18 (not answerable) | refused | 3 | 0 | 2 | $0.0135 | 15.9 | 15.4 |
  | httpx-01 | partial | 7 | 1 | 2 | $0.0217 | 16.5 | 16.2 |
  | httpx-11 | grounded | 10 | 0 | 2 | $0.0124 | 16.9 | 16.2 |
  | httpx-18 (not answerable) | refused | 0 | 0 | 2 | $0.0124 | 15.7 | 15.4 |
  | fastapi-01 | partial | 5 | 1 | 2 | $0.0187 | 16.6 | 16.3 |
  | fastapi-02 | grounded | 2 | 0 | 2 | $0.0168 | 14.2 | 13.7 |
  | fastapi-16 (not answerable) | refused | 4 | 0 | 3 | $0.0220 | 20.3 | 19.9 |

  - **Answers:** read by hand against the reference answers, the six answerable ones agree with them, and the three unanswerable ones are refused. No citation was dropped, and Sonnet 5.5 answered every call, with no fallback. M5 scores the whole set.
  - **`partial`** comes from the opening summary each time, and in the two python-dotenv answers also from one inference about the code. The prompt asks for citations there; M5 tunes it with the judge.
  - **On `asker`, the answer arrives in one burst.** The first token comes 0.3–1.6 s before the end. In a chunk log of two more questions, about 1,200 and 1,700 characters arrived in 0.2 and 0.3 s. The same code streams `cheap` over about 2 s, and `asker` too when the request has no tools. The likely cause: Sonnet 5.5 returns longer text written before a tool call as a progress note instead of answer text, so the API can't release text until it knows that no tool call follows. Until then the user sees only the `step` events. M7 has to plan for a wait of about 15–20 s.
  - **First attempt:** `dotenv-03` was answered for $0.02 but couldn't be saved, because the development database lacked migration 0004; the other eight were refused because the Anthropic balance was empty. `require_schema` now compares the database's migration with the code's before any model call.
- **HTTP API, live on `cheap`:** `warden serve` answered a question on httpx with `step`, 52 `token` events and `answer`, and saved it with source `api` ($0.0012). An unknown repository returned 404 and an empty question 422. `/mcp` listed the tools.
- **A12 (MCP from Claude Code):** done. Claude Code started the server from `.mcp.json` and listed the eight tools. From a Claude Code session, `list_repos` listed the three repositories, `search_code` ranked httpx's `Client._send_handling_redirects` among its top hits for a question about request hooks, `callers` listed the 16 callers of python-dotenv's `find_dotenv`, and `get_claims` returned confirmed claims about `load_dotenv`. A `read_lines` of `../.env` returned a tool error. Every result arrived fenced as untrusted data. Cursor wasn't tried; the README shows its setup.
