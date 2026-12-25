"""Recorded embeddings and model responses for the CI gate (spec: m5-evals, scope 6).

An embedding is stored with one signed byte per dimension: search ranks by cosine distance, so
only the direction counts. A response is found by its case, its role and its number within them,
not by a hash of the request: when a tool changes, the recorded answer meets the new tool output
and scores worse, which is what the gate should see.
"""

import json
import struct
import threading
import zipfile
from collections import Counter
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from evidence_warden import llm
from evidence_warden.agents.prompts import load_prompt
from evidence_warden.agents.structured import read_usage
from evidence_warden.evals.asks import EvalError, read_jsonl, write_jsonl
from evidence_warden.index.embed import CachedEmbedder
from evidence_warden.llm import Embeddings, InputType

if TYPE_CHECKING:
    import litellm

GATE_DIR = Path("evals/gate")
EMBEDDINGS = "embeddings.zip"
RESPONSES = "responses.jsonl"
RECORDED = "recorded.json"
RENEW = "run `uv run warden eval record` (about $0.02) and commit evals/gate/"
PROMPTS = ("writer", "verifier", "rewriter", "asker", "tools")
"""The prompts whose responses are recorded."""

_MAX = 127
_ZIP_DATE = (2026, 1, 1, 0, 0, 0)
"""A fixed date, so the same embeddings give the same file."""


class StaleRecordingError(EvalError):
    """The code no longer matches the recordings; the message says how to renew them."""


# -- embeddings ----------------------------------------------------------------------------------


def quantise(vector: Sequence[float]) -> bytes:
    scale = _MAX / (max(abs(v) for v in vector) or 1.0)
    return struct.pack(f"{len(vector)}b", *(round(v * scale) for v in vector))


def dequantise(data: bytes) -> list[float]:
    return [v / _MAX for v in struct.unpack(f"{len(data)}b", data)]


@dataclass
class EmbeddingArchive:
    """An embedding store in one file. A `strict` one refuses to be asked for anything new."""

    model: str
    vectors: dict[str, bytes] = field(default_factory=dict)
    strict: bool = False

    def get_many(self, keys: Sequence[str]) -> Mapping[str, list[float]]:
        missing = [k for k in keys if k not in self.vectors]
        if missing and self.strict:
            raise StaleRecordingError(
                f"{len(missing)} of {len(keys)} chunks or queries have no recorded embedding, so "
                f"the way repositories are cut into chunks (or a query) changed: {RENEW}"
            )
        return {k: dequantise(self.vectors[k]) for k in keys if k in self.vectors}

    def put_many(self, rows: Sequence[tuple[str, str, InputType, list[float]]]) -> None:
        for key, _model, _input_type, vector in rows:
            self.vectors[key] = quantise(vector)

    def save(self, path: Path) -> None:
        keys = sorted(self.vectors)
        parts = {
            "model.txt": self.model.encode(),
            "keys.bin": b"".join(bytes.fromhex(k) for k in keys),
            "vectors.bin": b"".join(self.vectors[k] for k in keys),
        }
        path.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(path, "w") as archive:
            for name, data in parts.items():
                info = zipfile.ZipInfo(name, _ZIP_DATE)
                info.compress_type = zipfile.ZIP_DEFLATED
                archive.writestr(info, data)

    @classmethod
    def load(cls, path: Path) -> "EmbeddingArchive":
        if not path.exists():
            raise StaleRecordingError(f"{path} does not exist: {RENEW}")
        with zipfile.ZipFile(path) as archive:
            model = archive.read("model.txt").decode()
            keys = archive.read("keys.bin")
            vectors = archive.read("vectors.bin")
        names = [keys[i : i + 32].hex() for i in range(0, len(keys), 32)]
        size = len(vectors) // len(names) if names else 0
        return cls(
            model, {k: vectors[i * size : (i + 1) * size] for i, k in enumerate(names)}, strict=True
        )

    def embedder(self, source: CachedEmbedder | None = None) -> CachedEmbedder:
        """Embeddings from this archive; `source` supplies the missing ones while recording.

        The recording run gets them rounded as well, so it ranks exactly as the replay will.
        """

        def embed(texts: Sequence[str], input_type: InputType) -> Embeddings:
            if source is None:
                raise StaleRecordingError(f"no recorded embedding for {len(texts)} texts: {RENEW}")
            found = source.embed(texts, input_type)
            return Embeddings([dequantise(quantise(v)) for v in found], 0)

        return CachedEmbedder(embed, self.model, self)


# -- responses -----------------------------------------------------------------------------------


@dataclass(frozen=True)
class Response:
    case: str
    role: str
    """The name of the output schema, or `ask` for the Ask agent."""
    call: int
    model: str
    message: dict[str, Any]
    finish: str
    tokens_in: int
    tokens_out: int
    cost_usd: float

    def build(self) -> "litellm.ModelResponse":
        import litellm

        response = litellm.ModelResponse(
            choices=[{"index": 0, "finish_reason": self.finish, "message": self.message}],
            usage={"prompt_tokens": self.tokens_in, "completion_tokens": self.tokens_out},
        )
        response._hidden_params["response_cost"] = self.cost_usd
        return response


Key = tuple[str, str, int]


@dataclass
class Tape:
    """The responses of all cases; `live` records new ones instead of replaying."""

    responses: dict[Key, Response] = field(default_factory=dict)
    live: bool = False
    kept: frozenset[str] = frozenset()
    """Cases that a live tape replays too: it records only the others."""

    def case(self, name: str) -> "Case":
        return Case(self, name)

    def save(self, path: Path) -> None:
        write_jsonl(path, (asdict(self.responses[k]) for k in sorted(self.responses)))

    @classmethod
    def load(cls, path: Path) -> "Tape":
        rows = [Response(**row) for row in read_jsonl(path)]
        if not rows:
            raise StaleRecordingError(f"{path} has no recorded responses: {RENEW}")
        return cls({(r.case, r.role, r.call): r for r in rows})


class Case:
    """The model as one case sees it: `complete` for structured calls, `stream` and `collect`
    for the Ask agent. A case makes its calls one after the other."""

    def __init__(self, tape: Tape, name: str) -> None:
        self.tape = tape
        self.live = tape.live and name not in tape.kept
        self.name = name
        self.calls: Counter[str] = Counter()
        self.lock = threading.Lock()

    def _key(self, role: str) -> Key:
        with self.lock:
            self.calls[role] += 1
            return self.name, role, self.calls[role]

    def _replay(self, role: str) -> Response:
        key = self._key(role)
        found = self.tape.responses.get(key)
        if found is None:
            raise StaleRecordingError(
                f"{self.name}: {role} call {key[2]} has no recorded response: {RENEW}"
            )
        return found

    def _record(self, role: str, response: Any, model: str) -> None:
        case, _, call = key = self._key(role)
        usage = read_usage(response)
        choice = response.choices[0]
        message = choice.message.model_dump(exclude_none=True)
        # Thinking blocks are signed, large and never read again.
        for extra in ("thinking_blocks", "reasoning_content", "provider_specific_fields"):
            message.pop(extra, None)
        # The provider's ids look like secrets to the commit hook; any unique ones will do.
        for number, tool_call in enumerate(message.get("tool_calls") or [], 1):
            tool_call["id"] = f"call_{call}_{number}"
        self.tape.responses[key] = Response(
            case,
            role,
            call,
            model,
            message,
            str(choice.finish_reason or "stop"),
            usage.tokens_in,
            usage.tokens_out,
            round(usage.cost_usd, 6),
        )

    def complete(self, alias: str, messages: Sequence[Mapping[str, Any]], **params: Any) -> Any:
        role = str(params["response_format"]["json_schema"]["name"])
        if not self.live:
            return self._replay(role).build()
        response = llm.complete(alias, messages, **params)
        self._record(role, response, alias)
        return response

    def stream(
        self, alias: str, messages: Sequence[Mapping[str, Any]], **params: Any
    ) -> Iterator[Any]:
        if self.live:
            return llm.stream(alias, messages, **params)
        found = self._replay("ask")
        delta = SimpleNamespace(content=found.message.get("content"))
        return iter([SimpleNamespace(choices=[SimpleNamespace(delta=delta)], recorded=found)])

    def collect(
        self, chunks: Sequence[Any], messages: Sequence[Mapping[str, Any]]
    ) -> llm.Collected:
        if self.live:
            collected = llm.collect(chunks, messages)
            self._record("ask", collected.response, collected.model or "")
            return collected
        found: Response = chunks[-1].recorded
        return llm.Collected(found.build(), found.model or None, 0)


# -- what the recordings were made with ------------------------------------------------------------


def prompt_versions() -> dict[str, str]:
    return {name: load_prompt(name).version for name in PROMPTS}


def save_recorded(path: Path, date: str, models: Mapping[str, str]) -> None:
    data = {"date": date, "models": dict(models), "prompts": prompt_versions()}
    path.write_bytes((json.dumps(data, indent=2) + "\n").encode("utf-8"))


def check_recorded(
    path: Path, current: Callable[[], Mapping[str, str]] = prompt_versions
) -> dict[str, str]:
    """The recorded models by alias. Raises StaleRecordingError when a prompt changed after the
    responses were recorded."""
    if not path.exists():
        raise StaleRecordingError(f"{path} does not exist: {RENEW}")
    data = json.loads(path.read_text(encoding="utf-8"))
    recorded = data["prompts"]
    changed = sorted(n for n, version in current().items() if recorded.get(n) != version)
    if changed:
        raise StaleRecordingError(
            f"the prompt{'s' if len(changed) > 1 else ''} {', '.join(changed)} changed after the "
            f"responses were recorded: {RENEW}"
        )
    return dict(data["models"])
