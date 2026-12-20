"""The `warden` command line. Commands arrive milestone by milestone."""

from typing import Annotated

import httpx
import typer

from evidence_warden.config import get_settings
from evidence_warden.doctor import run_doctor

app = typer.Typer(
    help="EvidenceWarden: documentation where every claim cites the code that proves it.",
    no_args_is_help=True,
)


@app.callback()
def main() -> None:
    """EvidenceWarden: documentation where every claim cites the code that proves it."""


@app.command()
def doctor(
    live: Annotated[
        bool,
        typer.Option(
            "--live",
            help="Also make one real `cheap` model call (a fraction of a cent) and confirm "
            "its trace in Langfuse.",
        ),
    ] = False,
) -> None:
    """Check the local setup: database, LiteLLM proxy and, with --live, Langfuse."""
    with httpx.Client() as client:
        results = run_doctor(get_settings(), client, live=live)
    for result in results:
        typer.echo(f"{'PASS' if result.ok else 'FAIL'}  {result.name:<9} {result.detail}")
    if not all(result.ok for result in results):
        raise typer.Exit(code=1)
