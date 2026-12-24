# Spec: M7 UI + deploy

- **Milestone:** M7
- **Status:** built and tested locally; the live checks (G11 to G14) wait for the owner's AWS account
- **Decisions:** [ADR-0002](../adr/0002-hosting-and-db.md) (Neon, Lambda + CloudFront, LiteLLM in-process), with the changes of 2026-12-24 listed there
- **Builds on:** [M3 Verify](m3-verify.md) (labels), [M4 Ask + MCP](m4-ask-mcp.md) (agent, API, MCP server), [M5 Evals](m5-evals.md) (published numbers)

## Goal

Anybody can open one address and read the documentation of the three demo repositories, see the code behind each sentence, ask a question, and connect a coding agent. It costs the owner a known maximum.

**Done when:** the live URL works on a phone and a laptop; the spending cap and the budget alarm are tested.

## Scope

### 1. The site data (`warden site export`)

- The pages don't change between two loads of the database, so the site gets them as **static JSON files** next to the web page. Reading works, and works fast, while the API and the database sleep or when Ask is closed.
- `warden site export [--out ui/public/data]` writes, from the database:
  - `index.json`: the repositories (name, URL, commit, date), their pages in order, the number of published sentences per label, and the example sentences of the home page;
  - `<owner>/<name>/<slug>.json`: a page with its sections, sentences, labels, the verifier's reasons, citations, and the cited lines of code;
  - `results.json`: the published measurements, from `evals/reports/results.json`, in the wording of the README table.
- **Only published sentences** are exported: valid citations, and never a contradicted one.
- **Model-written text loses links and HTML** (`guard/markup.py`), as in the Markdown pages. That includes the verifier's reasons.
- **Cited lines:** each distinct range once per page, at most 60 lines. They come from the redacted text in the database, never from GitHub.
- The files are build output and are not committed.

### 2. The web page (`ui/`, React + Vite + TypeScript)

- **Home:** what the product does, one real sentence with the code that proves it, the three repositories with their numbers, and the measured results.
- **Documentation page:** the pages of a repository, and each sentence with a mark for its label and its citations. Selecting a sentence shows its **evidence**: the cited lines with their numbers, the label, the verifier's reason, and links to the lines on GitHub at the pinned commit.
- **Ask:** a question about the chosen repository.
  - Sonnet 5.5 is silent for 10–20 s and then answers in one burst (m4-ask-mcp, Result), so the page shows each step as it happens: what was searched, which lines were read.
  - The checked answer replaces the streamed text, with its status, its citations as links, the model, the time and the cost.
  - It says when Ask is closed, and why.
- **How we verify:** the method, the labels, the results with their intervals, what is not covered, and the AI and privacy notes.
- **AI label** on every page and answer (EU AI Act, Article 50): which model wrote it, which one checked it, and that no person reviewed it.
- **Phone and laptop:** the evidence is a panel beside the text on a wide screen and a sheet from below on a narrow one. Everything works with the keyboard, labels never depend on colour alone, light and dark follow the system.
- **Model text is never HTML.** React escapes it, answers go through a Markdown renderer that has HTML turned off, and only links to `https://github.com/` are rendered.

### 3. Limits (`guard/limits.py`, migration `0006`)

- **Spending cap:** at most `DAY_CAP_USD` a day and `MONTH_CAP_USD` a month (UTC). Defaults: $0.70 and $21, about €20 a month.
  - Before a question, a **reservation** for its highest plausible cost is written under a lock; the real cost replaces it afterwards. Reservations count as spent, so parallel questions can't pass the cap together, and a question that never finishes keeps its reservation.
  - Past half of the day's cap, `cheap` answers instead of `asker`.
  - A question that has cost `MAX_COST_USD` must answer with its next model call.
  - **How hard the cap is:** it can be passed by what the questions in flight cost beyond their reservations. A monthly limit on the provider key, set by the owner, is the backstop.
- **Per visitor:** 5 questions a minute and 20 a day; 60 MCP requests a minute and 1,000 a day.
  - A visitor is a keyed hash of the address and the day (IPv6: of the /64 network). The key is secret, the rows are deleted after a day, and the address itself is never stored.
- **If the database can't be reached, Ask is closed.** No question runs unmetered.
- **Refusals** say why and when to come back: status 429 with `Retry-After`, before any model call.

### 4. The live API (`api/live.py`)

- The app of M4 plus: the limits, the site's own entry point, and `GET /api/status`.
- **`/api/status`** says whether Ask is open and which model answers next. The page calls it on load. It also **warms the API up**: the first call after a quiet period waits for the container and the database to start, so that wait happens while the visitor reads.
- **LiteLLM in-process** (`MODEL_MODE=sdk`): `llm.py` builds a `litellm.Router` from the same `infra/litellm/config.yaml`, with the aliases `asker`, `cheap` and `embed` only. Same rules, same prices, same fallback.
- **What is stored about a question:** when, which repository, model, cost, seconds and status. **Not** the question, the answer or the address. Tracing is off, and access logs, which would hold the question in the URL, are off too.
- **Only CloudFront may call it.** Every request must carry a secret header that CloudFront adds; without it the answer is 403 before any work. The visitor's address comes from CloudFront's own header, which a visitor can't set.
- **The database role can't change content:** `warden_api` reads the content tables and writes only the two limit tables.
- **Secrets** are read from SSM Parameter Store at start.

### 5. Deployment

- **`infra/Dockerfile`:** the API as a container for Lambda (arm64) with the Lambda Web Adapter.
- **`infra/template.yaml`** (SAM): the function with a streaming function URL, the private S3 bucket, the CloudFront distribution (page, `/api/*`, `/mcp`), security headers, 14-day logs, and the AWS budget with e-mail alarms. CloudFormation runs the SAM transform itself, so nobody needs the SAM CLI.
- **`infra/bootstrap.yaml`:** what the owner creates once: the image registry, the API's role, GitHub's OIDC provider and the deploy role. The deploy role can't write IAM; it may only hand the API's role to the function.
- **`infra/deploy.sh`:** image, stack, page data (exported with the read-only role), page, upload, and five checks of the live site. Outside GitHub it refuses every AWS profile but `evidence-warden`.
- **`warden site load --to <env var>`:** copies the content tables to the live database in one transaction, creates or updates the `warden_api` role, and copies nothing else (no questions, runs, or caches).
- **`warden site secrets`:** writes the live site's secrets from the environment to SSM, and never prints them.
- **`.github/workflows/deploy.yml`:** started by hand. It signs in to AWS with GitHub's OIDC token (no stored AWS key) and runs `deploy.sh` on an arm64 runner.
- **CI** gets two jobs: the web page (types, lint, tests, build) and the image (build, then `infra/check_image.sh`: start against Postgres without root and with a read-only disk, `/api/status`, and the refusal without the key).
- **The owner's steps** are in [docs/deploy.md](../deploy.md).

**Out of scope:** a custom domain, accounts, drift checks, a semantic cache, languages other than Python.

## Inputs and outputs

### API

| Request | Answer |
|---|---|
| `GET /api/status` | `{ask: "open"\|"closed", model, reason, repos: [name]}` |
| `GET /api/ask?repo=…&q=…` | the events of M4; 429 with `Retry-After` when a limit is reached; 503 when the database can't be reached |
| `POST /mcp` | the MCP server of M4; 429 past the limit |

### Tables (migration `0006`)

- **`api_spend`**, one row per question: `ask_id`, `day`, `repo`, `alias`, `model`, `reserved_usd`, `cost_usd` (null until settled), `status`, `seconds`, `created_at`.
- **`api_rate`:** `scope`, `visitor` (hash), `window_start`, `count`.

### Settings of the live API

`MODEL_MODE`, `LITELLM_CONFIG`, `SSM_PREFIX`, `ORIGIN_KEY`, `DAY_CAP_USD`, `MONTH_CAP_USD`. Under `SSM_PREFIX`, SSM holds `DATABASE_URL`, `ANTHROPIC_API_KEY`, `VOYAGE_API_KEY` and `ORIGIN_KEY`.

## Edge cases

- **Two questions at the same moment, with room for one:** one runs, the other is refused.
- **Lambda stops in the middle of a question:** its reservation stays and counts as spent.
- **The visitor leaves during an answer:** no further model call; the reservation stays.
- **A model call fails:** the visitor gets a short message without internal details, and the calls that were billed are settled.
- **A visitor sends their own `CloudFront-Viewer-Address` or origin header:** CloudFront overwrites both.
- **A request reaches the function URL directly:** 403.
- **The database is asleep:** the first request waits for it; the page shows that it is waking up.
- **A key is replaced, and the new image is identical to the old one:** the function still starts again, because every deployment has a new `Release`.
- **A new load while somebody asks:** the load is one transaction, so a question sees the old content or the new one.
- **The page data is older than the database:** both come from the same deploy; the commit is in both and shown on the page.
- **A citation of more than 60 lines:** the first 60 are shown, with the number left out.
- **A sentence with several citations:** all are shown, in order.
- **An unknown address:** the page says so and links home.

## Acceptance tests

| # | Criterion | Test |
|---|---|---|
| G1 | Export: published sentences only, links and HTML removed from text and reasons, ranges clipped, index and counts right, results copied | `tests/unit/test_site.py` |
| G2 | Limits, pure rules: `asker` below half of the day's cap, then `cheap`, then closed; month cap; address to visitor (port, IPv6 /64, the day changes the hash) | `tests/unit/test_limits.py` |
| G3 | Limits in Postgres: parallel reservations never pass the cap; settling frees the rest; an unfinished question keeps its reservation; windows count and expire | `tests/integration/test_limits_db.py` |
| G4 | The agent answers with its next call once `max_cost_usd` is reached, and is unchanged without it | `tests/unit/test_ask.py` |
| G5 | Live API with a fake agent: 403 without the origin key; 429 with `Retry-After` before any model call; settles after answer and error; hides error details; stores no question; MCP is limited; status | `tests/unit/test_live_api.py` |
| G6 | In-process gateway: aliases of the live site only, the same models and prices as the config, the answering model's name, fallback | `tests/unit/test_llm.py` |
| G7 | Load: content equal in both databases, nothing private copied, a second load replaces the first, `warden_api` can't write content | `tests/integration/test_site_db.py` |
| G8 | The page: labels, evidence, steps, answer, closed state, no HTML or foreign links from model text | `ui/src/**/*.test.tsx` |
| G9 | The templates are valid (cfn-lint); the function URL, the bucket, the key and the roles are closed as described; every address that isn't a file opens the page | `tests/unit/test_template.py`, `ui/src/routes.test.ts` |
| G10 | The image starts, serves `/api/status` and refuses a request without the key | CI job `image` |
| G11 | **Live:** page and Ask on a phone and a laptop; first load and cold start measured; MCP from a real client | manual |
| G12 | **Cap tested live:** with the day's cap set to a few cents, Ask changes to `cheap`, then closes, and opens again | manual |
| G13 | **Alarm tested:** a budget alarm e-mail arrives | manual |
| G14 | **Nothing private is kept:** after live questions, neither the database nor the logs hold their text or an address | manual |
