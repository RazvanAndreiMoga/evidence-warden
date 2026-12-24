# ADR-0002: Hosting, database and the LiteLLM mode in production

- **Status:** accepted
- **Date:** 2026-12-20
- **Decider:** Răzvan-Andrei Moga

## Context

The plan's key simplification is **batch offline, serve online**. The expensive pipeline (index → write → verify) runs on a laptop or in GitHub Actions. The live site only reads pages and claims, and answers Ask questions.

The plan leaves three choices to this ADR:

1. How the API runs on AWS: Lambda with response streaming, or the EC2 fallback.
2. Which managed Postgres with pgvector to use.
3. Whether production uses the LiteLLM proxy or the SDK in-process.

The constraints are hard:
- an AWS budget alarm at about €10 a month
- a model spending cap of about €20 a month
- a live URL that works on a phone, for strangers who arrive weeks apart

One cost fact drives most of this. A Lambda inside a VPC can reach the internet (model APIs, Langfuse) only through a NAT gateway. In eu-central-1 that costs about $35–40 a month before traffic, which alone is four times the AWS budget.

## Decision

### 1. Database: Neon (free plan), Postgres 16 + pgvector

- **Where:** one Neon project in `aws-eu-central-1` (Frankfurt), Postgres 16, pgvector 0.8.7. The local Compose image pins the same pgvector version.
- **Free plan limits:** 1 GB of storage per project and 100 CU-hours of compute a month. It scales to zero after 5 minutes idle, and wakes up in well under a second.
- **Size estimate, to be measured in M1:** the three demo repositories should come to roughly 10–20k chunks. At 1024 dimensions × 4 bytes, plus text and an HNSW index, that is about 150–300 MB. If M1 measures more than 600 MB, revisit this ADR.
- **Network:** the Lambda connects over the public internet, with TLS required (`sslmode=require`), through Neon's pooled endpoint (`-pooler` host), which suits many short Lambda connections. The Lambda stays **outside a VPC**, so no NAT gateway is needed.
- **Two database roles:**
  - The **loader** role owns the schema. It is used only offline, from the laptop or GitHub Actions.
  - The **api** role can `SELECT` the content tables, and write only to the small spend and rate-limit tables.

  The live site can't change pages or claims even if it is compromised. This backs up the "excessive agency" defense (OWASP Top 10 for LLM applications): every tool is read-only.
- **Secrets:** the connection string and model keys live in SSM Parameter Store as `SecureString` (standard tier, no charge) and are read at cold start. Nothing secret goes into the SAM template or the image.

### 2. Compute: Lambda container + Lambda Web Adapter, with a 1-day timebox

- **API:** FastAPI in a Lambda container image (arm64) with the Lambda Web Adapter (`AWS_LWA_INVOKE_MODE=response_stream`). It sits behind a Lambda Function URL with `InvokeMode: RESPONSE_STREAM`, deployed with SAM in `eu-central-1`.
- **UI:** a static build on S3, served by CloudFront. CloudFront also fronts the Function URL, with Origin Access Control, so there is one domain and no CORS.
- **Concurrency:** Lambda reserved concurrency is capped low (start at 3). It is a free, crude limit on parallel spend, on top of the app-level limits.
- **Timebox:** if streaming through Function URL + CloudFront isn't working end to end after **one working day** in M7, switch to the fallback. The fallback is one `t4g.small` EC2 instance running the API with Docker Compose, still using Neon, so data loading doesn't change.

Expected AWS cost at demo traffic: about €0–2 a month. Lambda, CloudFront and SSM stay within their free allowances, plus cents for S3 and for the ECR image storage.

### 3. LiteLLM: proxy in development, SDK in-process in production

- **Development and batch runs:** the LiteLLM **proxy** in Docker Compose. It is one place for keys, aliases, retries and Langfuse tracing. The app talks to it as `litellm_proxy/<alias>` (`evidence_warden.llm`).
- **Production:** the LiteLLM **SDK** in the Lambda process. `litellm.Router` is built from the same `infra/litellm/config.yaml` model list, so aliases and prices can't drift between environments. A unit test already loads that file into a `Router` (M0 spec A3).

  No proxy runs in AWS: it would need its own always-on compute and its own database for budgets.
- **Spending cap in production:** this is the app's job, not LiteLLM's.
  - Before each Ask call, the API checks the day's and the month's spend in the spend table.
  - It records each call's cost, computed from the alias prices, in the same table.
  - It refuses with a friendly message when the cap is reached.
  - Per-IP rate limits and maximum tokens apply on top.
  - The AWS budget alarm is the last line, for the infrastructure side.

## Changes in M7 (2026-12-24)

Found while designing the deployment ([m7-ui-deploy](../specs/m7-ui-deploy.md)). The three decisions stay; these details change:

- **CloudFront reaches the API with a secret header, not with Origin Access Control.** Behind OAC, a `POST` to a function URL needs the hash of the body from the client, and MCP clients, which only send `POST`, don't add it. The function URL is therefore public, CloudFront adds a secret header, and the app answers 403 without it. The cost: a stranger who finds the function URL can make it answer 403, which still counts as a (very short) invocation. The account's concurrency limit bounds that.
- **The documentation is served as static files.** They are exported at deploy time. Reading needs neither Lambda nor Neon, which answers the worry about free compute hours below.
- **No SnapStart.** It supports container images since September 2026, but the snapshot's memory is billed for as long as the version exists, visitors or not. Importing everything takes about 12 s on one CPU, half of it LiteLLM. Instead, the page calls `/api/status` as soon as it opens, so the wait passes while the visitor reads. `AWS_LWA_ASYNC_INIT` lets the start continue past Lambda's 10 s limit for that phase.
- **No Lambda Web Functions.** AWS's new HTTP functions run Node.js only.
- **Reserved concurrency starts unset.** A new AWS account allows few parallel copies in total, and AWS refuses to reserve from them. The spending cap doesn't depend on it.
- **The public site keeps no question text** and sends no traces to Langfuse.

## Consequences

- The database is not an AWS service. The README and the CV say "AWS (Lambda, CloudFront, S3) + Neon Postgres", which is accurate.
- Free-plan compute is finite (100 CU-hours a month). If an unexpected burst uses it up, the site goes down until the month resets. The fixes are Neon's pay-as-you-go plan (about $0.11 per CU-hour) or caching page reads at CloudFront. Pages and claims are static between loads, so they cache well.
- Cold starts stack: Lambda container plus Neon wake-up. Ask streams its first token after both. M7 measures time to first token and reports it.
- **M7 notes:**
  - A browser `EventSource` sends only `GET`, which also avoids the signed-payload header that CloudFront OAC needs for `POST` to a Function URL. Design the Ask endpoint as `GET` with query parameters.
  - Load data by running the offline load step against Neon with the loader role. Fall back to `pg_dump`/`pg_restore` of the content tables if direct loading is slow.

## Alternatives considered

| Option | Why not |
|---|---|
| Amazon RDS for PostgreSQL (`db.t4g.micro`) | About €15–20 a month unless the account still has free tier, plus a NAT gateway or a publicly reachable database. It breaks the €10 alarm. |
| Aurora Serverless v2 (scales to zero) | Storage-only cost when idle, but about 15 s to resume on the first request, and the same VPC/NAT problem unless every query goes through the RDS Data API |
| Supabase free plan | Pauses projects after a week without activity, which is fatal for a portfolio demo that strangers open weeks apart |
| Postgres on the EC2 instance from day one | Simplest to run (about €10–15 a month), but gives up the Lambda streaming design the plan prefers. It remains the timeboxed fallback for compute only. |
| ECS Fargate behind a load balancer | The load balancer alone costs more than the whole AWS budget |
| LiteLLM proxy in production | One more always-on service, which needs its own database to enforce budgets |
