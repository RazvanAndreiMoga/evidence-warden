"""Spec A2 and A3: the model alias config has the agreed shape and works in the LiteLLM SDK."""

from pathlib import Path
from typing import Any

import litellm
import pytest
import yaml

from evidence_warden.evals.comparison import WRITERS
from evidence_warden.evals.judge_set import CANDIDATES, SAME_FAMILY
from evidence_warden.llm import CHAT_ALIASES, FORBIDDEN_PARAMS, Alias

PROVIDERS = {"anthropic", "openrouter", "voyage"}
NO_FALLBACK = {
    Alias.WRITER,
    Alias.VERIFIER,
    Alias.JUDGE,
    Alias.JUDGE_ALT,
    Alias.JUDGE_REF,
    Alias.OPEN,
    Alias.OPEN_SMALL,
}


@pytest.fixture(scope="module")
def config() -> dict[str, Any]:
    path = Path(__file__).resolve().parents[2] / "infra" / "litellm" / "config.yaml"
    loaded: dict[str, Any] = yaml.safe_load(path.read_text(encoding="utf-8"))
    return loaded


@pytest.fixture(scope="module")
def deployments(config: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {entry["model_name"]: entry for entry in config["model_list"]}


def test_each_alias_defined_exactly_once(config: dict[str, Any]) -> None:
    names = [entry["model_name"] for entry in config["model_list"]]
    assert sorted(names) == sorted(Alias)


def test_models_name_a_known_provider(deployments: dict[str, dict[str, Any]]) -> None:
    for alias, entry in deployments.items():
        provider, _, model = entry["litellm_params"]["model"].partition("/")
        assert provider in PROVIDERS, f"{alias}: unexpected provider {provider!r}"
        assert provider in litellm.provider_list, f"{alias}: LiteLLM doesn't know {provider!r}"
        assert model, f"{alias}: no model after the provider prefix"


def test_keys_come_only_from_the_environment(deployments: dict[str, dict[str, Any]]) -> None:
    for alias, entry in deployments.items():
        assert entry["litellm_params"]["api_key"].startswith("os.environ/"), alias


def test_no_sampling_parameters(deployments: dict[str, dict[str, Any]]) -> None:
    for alias, entry in deployments.items():
        assert not FORBIDDEN_PARAMS & entry["litellm_params"].keys(), alias


def test_only_the_ask_alias_falls_back(config: dict[str, Any]) -> None:
    fallbacks = config["router_settings"]["fallbacks"]
    sources = {source for rule in fallbacks for source in rule}
    targets = {target for rule in fallbacks for chain in rule.values() for target in chain}
    assert sources == {Alias.ASKER}
    assert not (sources | targets) & NO_FALLBACK


def test_the_judge_never_goes_to_the_provider_that_ignores_the_schema(
    deployments: dict[str, dict[str, Any]],
) -> None:
    params = deployments[Alias.JUDGE]["litellm_params"]
    assert params["extra_body"]["provider"] == {"require_parameters": True, "ignore": ["alibaba"]}


@pytest.mark.parametrize("alias", [Alias.OPEN, Alias.OPEN_SMALL])
def test_the_open_writers_are_pinned_to_one_host(
    deployments: dict[str, dict[str, Any]], alias: str
) -> None:
    """m6 F10: another host may serve the same weights at another precision."""
    provider = deployments[alias]["litellm_params"]["extra_body"]["provider"]
    assert len(provider["only"]) == 1
    assert provider["allow_fallbacks"] is False
    assert provider["require_parameters"] is True


def _family(entry: dict[str, Any]) -> str:
    """The model's maker: `anthropic/claude-...` -> anthropic, `openrouter/qwen/...` -> qwen."""
    parts = entry["litellm_params"]["model"].split("/")
    return str(parts[1] if parts[0] == "openrouter" else parts[0])


def test_evaluators_never_grade_their_own_family(deployments: dict[str, dict[str, Any]]) -> None:
    """ADR-0001: judges favour their own model family, so each evaluator comes from another."""
    family = {alias: _family(entry) for alias, entry in deployments.items()}
    # The verifier grades the claims of the writers compared in M6.
    assert family[Alias.VERIFIER] not in {family[alias] for alias in WRITERS}
    # The judge grades the Ask agent's answers, which come from `cheap` when `asker` falls back.
    for judge in (Alias.JUDGE, Alias.JUDGE_ALT):
        assert family[judge] not in {family[Alias.ASKER], family[Alias.CHEAP]}


def test_only_the_reference_judge_shares_the_ask_agents_family(
    deployments: dict[str, dict[str, Any]],
) -> None:
    """m5-evals E4: `SAME_FAMILY` is what keeps the reference out of the choice."""
    family = {alias: _family(entry) for alias, entry in deployments.items()}
    same = {judge for judge in CANDIDATES if family[judge] == family[Alias.ASKER]}
    assert same == SAME_FAMILY


def test_embed_is_an_embedding_model(deployments: dict[str, dict[str, Any]]) -> None:
    assert deployments[Alias.EMBED]["model_info"]["mode"] == "embedding"


def test_proxy_traces_to_langfuse_and_requires_a_key(config: dict[str, Any]) -> None:
    assert "langfuse_otel" in config["litellm_settings"]["callbacks"]
    assert config["general_settings"]["master_key"] == "os.environ/LITELLM_MASTER_KEY"


@pytest.fixture
def router(config: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> litellm.Router:
    for name in ("ANTHROPIC_API_KEY", "OPENROUTER_API_KEY", "VOYAGE_API_KEY"):
        monkeypatch.setenv(name, "sk-dummy")
    return litellm.Router(model_list=config["model_list"], **config["router_settings"])


@pytest.mark.parametrize("alias", sorted(CHAT_ALIASES))
def test_router_prices_every_chat_alias(router: litellm.Router, alias: str) -> None:
    response = router.completion(
        model=alias, messages=[{"role": "user", "content": "ping"}], mock_response="pong"
    )
    cost = response._hidden_params["response_cost"]
    assert isinstance(cost, float)
    assert cost > 0


def test_router_prices_the_embed_alias(router: litellm.Router) -> None:
    response = router.embedding(model=Alias.EMBED, input=["def f(): ..."], mock_response=[0.0])
    cost = response._hidden_params["response_cost"]
    assert isinstance(cost, float)
    assert cost > 0
