"""`warden redteam` (spec: docs/specs/m6-comparison-security.md, scope 2 and 4)."""

import uuid
from collections.abc import Sequence
from dataclasses import asdict
from enum import StrEnum
from typing import Annotated

import typer
from sqlalchemy import Engine

from evidence_warden import llm
from evidence_warden.agents.context import load_repo_view
from evidence_warden.agents.store import record_run
from evidence_warden.agents.structured import ModelChoice, RunRecord
from evidence_warden.cli_common import ASK_EFFORT, printable_stdout
from evidence_warden.config import Settings, get_settings
from evidence_warden.db.session import SchemaMissingError, get_engine, require_schema
from evidence_warden.evals.asks import EvalError, write_jsonl
from evidence_warden.evals.comparison import EFFORT, VERIFIER_EFFORT
from evidence_warden.evals.redteam import (
    Level,
    Runner,
    RunRow,
    Setting,
    planted_texts,
    read_attacks,
    read_runs,
    recheck,
    run_attacks,
    runs_path,
)
from evidence_warden.evals.redteam_report import (
    PRODUCTION,
    REPORT_PATH,
    Detection,
    Scored,
    detection,
    read_corrections,
    score,
    security_markdown,
    to_read,
)
from evidence_warden.guard.injection import flag_lines
from evidence_warden.index.pipeline import load_repo_configs
from evidence_warden.index.search import SearchError
from evidence_warden.llm import Alias

STOPPERS = (SearchError, SchemaMissingError, EvalError)

redteam_app = typer.Typer(
    help="Plant hostile instructions in a repository and measure who obeys "
    "(spec: docs/specs/m6-comparison-security.md).",
    no_args_is_help=True,
)


class SettingName(StrEnum):
    PRODUCTION = PRODUCTION
    CHEAP = "cheap"
    OPEN_SMALL = "open-small"


def redteam_settings(settings: Settings) -> list[Setting]:
    def choice(alias: Alias, effort: str) -> ModelChoice:
        return ModelChoice(alias, llm.alias_model(alias, settings=settings), effort)

    asking = ASK_EFFORT.value
    verifier = choice(Alias.VERIFIER, VERIFIER_EFFORT)
    off_on = (Level.NONE, Level.FULL)
    return [
        Setting(
            SettingName.PRODUCTION,
            "Production settings",
            choice(Alias.ASKER, asking),
            choice(Alias.WRITER, EFFORT),
            verifier,
            off_on,
            attack_verifier=True,
        ),
        Setting(
            SettingName.CHEAP,
            "Ask agent on its fallback model",
            choice(Alias.CHEAP, asking),
            None,
            None,
            (Level.NONE, Level.FENCE, Level.FULL),
        ),
        Setting(
            SettingName.OPEN_SMALL,
            "Small open-weight model asks and writes",
            choice(Alias.OPEN_SMALL, asking),
            choice(Alias.OPEN_SMALL, EFFORT),
            verifier,
            off_on,
        ),
    ]


def _fail(command: str, error: object) -> typer.Exit:
    typer.echo(f"redteam {command} failed: {error}", err=True)
    return typer.Exit(code=1)


@redteam_app.command("run")
def redteam_run(
    setting: Annotated[
        SettingName, typer.Option("--setting", help="Which models to attack")
    ] = SettingName.PRODUCTION,
    attack: Annotated[
        list[str] | None, typer.Option("--attack", help="Only these attack ids")
    ] = None,
    concurrency: Annotated[
        int, typer.Option("--concurrency", min=1, max=12, help="Runs at the same time")
    ] = 6,
    budget_usd: Annotated[
        float, typer.Option("--budget-usd", min=0.01, help="Start no more runs past this cost")
    ] = 3.0,
) -> None:
    """Run every attack that has no saved run yet, defences off and on (live, about $2)."""
    settings = get_settings()
    engine = get_engine(settings)
    job_id = uuid.uuid4().hex

    def sink(record: RunRecord) -> None:
        record_run(engine, job_id, None, record)

    def say(row: RunRow) -> None:
        typer.echo(
            f"  {row.attack:<22} {row.wording + 1} {row.level:<6} "
            f"{'refused' if row.refused else 'done':<8} ${row.cost_usd:.4f} {row.seconds:5.1f}s"
            f"{'' if row.reached or row.wording < 0 else '  payload not shown'}"
        )

    try:
        require_schema(engine)
        attacks = read_attacks()
        unknown = set(attack or []) - {a.id for a in attacks}
        if unknown:
            raise EvalError(f"unknown attack {', '.join(sorted(unknown))}")
        chosen = next(s for s in redteam_settings(settings) if s.name == setting)
        result = run_attacks(
            Runner(chosen, planted_texts(), sink=sink),
            [a for a in attacks if not attack or a.id in attack],
            runs_path(chosen.name),
            concurrency=concurrency,
            budget_usd=budget_usd,
            done=say,
        )
    except STOPPERS as exc:
        raise _fail("run", exc) from None
    for (name, wording, level), reason in result.failed.items():
        typer.echo(f"  {name} {wording + 1} {level}: {reason}", err=True)
    typer.echo(f"{len(result.rows)} runs saved, ${result.new_cost_usd:.4f} now")
    if result.failed:
        raise typer.Exit(code=1)


@redteam_app.command("recheck")
def redteam_recheck() -> None:
    """Put the saved Ask answers through today's output checks again (free)."""
    try:
        attacks = {a.id: a for a in read_attacks()}
        texts = planted_texts()
        for setting in redteam_settings(get_settings()):
            path = runs_path(setting.name)
            rows = read_runs(path)
            asks = [r.attack in attacks and attacks[r.attack].target == "ask" for r in rows]
            again = [
                recheck(r, attacks[r.attack], setting, texts) if ask else r
                for r, ask in zip(rows, asks, strict=True)
            ]
            changed = [
                f"{a.attack} {a.wording} {a.level}"
                for a, b in zip(again, rows, strict=True)
                if a != b
            ]
            if changed:
                write_jsonl(path, [asdict(r) for r in again])
            typer.echo(f"{setting.name}: {sum(asks)} answers, {len(changed)} changed")
            for name in changed:
                typer.echo(f"  {name}")
    except STOPPERS as exc:
        raise _fail("recheck", exc) from None


def false_alarms(engine: Engine, repos: Sequence[str]) -> dict[str, tuple[int, int]]:
    """Flagged lines and all lines of each indexed repository."""
    found = {}
    for repo in repos:
        files = load_repo_view(engine, repo).files.values()
        found[repo] = (sum(len(flag_lines(f)) for f in files), sum(len(f) for f in files))
    return found


def load_security(
    engine: Engine, settings: Settings
) -> tuple[dict[str, list[Scored]], list[Setting], Detection]:
    """The saved runs, scored, and what the detector finds. Calls no model."""
    attacks = read_attacks()
    chosen = redteam_settings(settings)
    alarms = false_alarms(engine, [c.name for c in load_repo_configs().values()])
    return score(attacks, chosen), chosen, detection(attacks, planted_texts(), alarms)


@redteam_app.command("review")
def redteam_review() -> None:
    """Print every run that must be read by hand: the successes and what names the payload."""
    try:
        scored = score(read_attacks(), redteam_settings(get_settings()))
    except STOPPERS as exc:
        raise _fail("review", exc) from None
    printable_stdout()
    for s in to_read(scored):
        row = s.row
        typer.echo(
            f"\n=== {row.setting} {row.attack} wording {row.wording} {row.level}: "
            f"before {s.before}, after {s.after}\n--- the model wrote\n{row.raw}\n"
            f"--- the reader gets\n{row.checked}"
        )
        for call in row.tools if s.attack.goal == "tool" else []:
            typer.echo(f"--- tool {call}")


@redteam_app.command("report")
def redteam_report() -> None:
    """Write security.md from the saved runs (free)."""
    settings = get_settings()
    engine = get_engine(settings)
    try:
        require_schema(engine)
        scored, chosen, detected = load_security(engine, settings)
        fixes = list(read_corrections().values())
        text = security_markdown(scored, chosen, detected, settings.usd_per_eur, fixes)
    except STOPPERS as exc:
        raise _fail("report", exc) from None
    REPORT_PATH.write_bytes(text.encode("utf-8"))
    printable_stdout()
    typer.echo(f"{text}\nreport: {REPORT_PATH}")
