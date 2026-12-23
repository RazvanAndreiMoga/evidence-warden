"""Make a true claim false in one detail, for the calibration set (spec: m3-verify, scope 9)."""

from dataclasses import dataclass, field

from evidence_warden import llm
from evidence_warden.agents.context import RepoView
from evidence_warden.agents.messages import data_messages
from evidence_warden.agents.prompts import Prompt, load_prompt
from evidence_warden.agents.schemas import AlteredClaim
from evidence_warden.agents.structured import CompleteFn, ModelChoice, RunSink, call_structured
from evidence_warden.agents.verifier import VerifyClaim, batch_excerpt, claim_ranges

ALTER_MAX_TOKENS = 4_000


@dataclass
class Alterer:
    """Shows the model the same code the verifier would see for the claim."""

    choice: ModelChoice
    sink: RunSink
    complete: CompleteFn = llm.complete
    prompt: Prompt = field(default_factory=lambda: load_prompt("alterer"))

    def __call__(self, view: RepoView, claim: VerifyClaim) -> AlteredClaim:
        cites = ", ".join(f"{c.path}:{c.start}-{c.end}" for c in claim.citations)
        messages = data_messages(
            self.prompt.section("system"),
            batch_excerpt(view, claim_ranges(view, claim)),
            source=f"{view.name}@{view.commit[:12]}",
            task=self.prompt.render("task", text=claim.text, cites=cites),
            cache=False,
        )
        return call_structured(
            AlteredClaim,
            messages,
            choice=self.choice,
            kind="alter",
            prompt_version=self.prompt.version,
            page_slug=claim.page or None,
            sink=self.sink,
            max_tokens=ALTER_MAX_TOKENS,
            complete=self.complete,
        )
