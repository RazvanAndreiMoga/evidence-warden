# Developer commands. `make` with no target lists them.
# Windows: GNU make 4.4 (winget install ezwinports.make) runs these recipes unchanged.

ENV_FILE ?= .env
SERVICES ?=
COMPOSE := docker compose -f infra/docker-compose.yml --env-file $(ENV_FILE)

.DEFAULT_GOAL := help
.PHONY: help install fmt lint typecheck test check up down logs test-integration smoke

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

test-integration: ## Tests that need `make up`
	uv run pytest -m integration

smoke: ## One real `cheap` call through LiteLLM, confirmed in Langfuse
	uv run warden doctor --live
