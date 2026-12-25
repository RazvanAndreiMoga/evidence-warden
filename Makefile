# Developer commands. `make` with no target lists them.
# Windows: GNU make 4.4 (winget install ezwinports.make) runs these recipes unchanged.

ENV_FILE ?= .env
SERVICES ?=
COMPOSE := docker compose -f infra/docker-compose.yml --env-file $(ENV_FILE)

.DEFAULT_GOAL := help
.PHONY: help install fmt lint typecheck test check up down logs test-integration smoke migrate \
	demo index-demo search-smoke eval eval-gate ui ui-check

help: ## List the targets
	@uv run python -c "import re; [print(f'  {m[0]:<18} {m[1]}') for m in re.findall(r'^([a-z-]+):.*?## (.*)$$', open('Makefile', encoding='utf-8').read(), re.M)]"

install: ## Install dependencies and the git hooks
	uv sync --locked
	uv run pre-commit install

fmt: ## Format and auto-fix lint
	uv run ruff format .
	uv run ruff check --fix .

lint: ## Check formatting and lint
	uv run ruff format --check .
	uv run ruff check .

typecheck: ## mypy, strict
	uv run mypy

test: ## Unit tests (no network, no Docker)
	uv run pytest

check: lint typecheck test ## Everything CI checks on each commit

up: ## Start the local services (SERVICES=postgres for just one)
	$(COMPOSE) up -d --wait $(SERVICES)

down: ## Stop the local services (data is kept in a volume)
	$(COMPOSE) down

logs: ## Follow the service logs
	$(COMPOSE) logs -f $(SERVICES)

test-integration: ## Tests that need `make up` (live model tests excluded)
	uv run pytest -m "integration and not live"

smoke: ## One real `cheap` call through LiteLLM, confirmed in Langfuse
	uv run warden doctor --live

migrate: ## Create or update the database tables
	uv run warden migrate

demo: ## python-dotenv from code to checked pages, on the cheap model (about 12 cents, needs two keys)
	uv run warden migrate
	uv run warden index theskumar/python-dotenv
	uv run warden write python-dotenv --alias cheap --concurrency 6
	uv run warden verify python-dotenv --alias cheap

index-demo: ## Index the three demo repositories at their pinned commits (evals/repos.toml)
	uv run warden index theskumar/python-dotenv
	uv run warden index encode/httpx
	uv run warden index fastapi/fastapi

search-smoke: ## M1 done-when: each smoke query finds its file in the top 5 (live, free)
	uv run pytest -m live tests/live/test_search_smoke.py -v -s

eval: ## Run the free eval suites and update the results table (needs the written pages)
	uv run warden eval run

eval-gate: ## The CI gate: replay the recorded pipeline and compare it with the thresholds (free)
	uv run warden eval gate

ui: ## The web page on http://localhost:5173, with this database's pages (Ask needs `warden serve`)
	uv run warden site export
	npm --prefix ui install --no-fund --no-audit
	npm --prefix ui run dev

ui-check: ## Everything CI checks on the web page (needs Node 24)
	npm --prefix ui ci --no-fund --no-audit
	npm --prefix ui run lint
	npm --prefix ui test
	npm --prefix ui run build
