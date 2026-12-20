"""Spec A4 / AGENTS.md rule 6: no provider model names in application code."""

import re
from pathlib import Path

# Provider prefixes LiteLLM uses, and model family names. `litellm_proxy/` is how the gateway
# reaches the proxy, so it is allowed.
PATTERN = re.compile(
    r"\b(?:anthropic|openai|openrouter|voyage|bedrock|vertex_ai|gemini|azure)/"
    r"|\b(?:claude|gpt|qwen|voyage|gemini|llama|mistral)-[\w.]",
    re.IGNORECASE,
)


def test_src_names_no_provider_models(repo_root: Path) -> None:
    offenders = [
        f"{path.relative_to(repo_root)}:{number}: {line.strip()}"
        for path in sorted((repo_root / "src").rglob("*.py"))
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1)
        if PATTERN.search(line)
    ]
    assert not offenders, "use a model alias instead:\n" + "\n".join(offenders)


def test_pattern_catches_what_it_should() -> None:
    assert PATTERN.search('model="anthropic/x"')
    assert PATTERN.search("use gpt-6.2-sol here")
    assert not PATTERN.search('model=f"litellm_proxy/{alias}"')
