"""`warden site` (spec: docs/specs/m7-ui-deploy.md, scopes 1 and 5)."""

import os
from pathlib import Path
from typing import Annotated

import psycopg
import typer

from evidence_warden.api.live import SECRETS
from evidence_warden.config import get_settings
from evidence_warden.db.session import SchemaMissingError, get_engine, require_schema
from evidence_warden.evals.asks import EvalError
from evidence_warden.evals.results import read_results
from evidence_warden.site.export import DEFAULT_OUT, load_site_repos, write_site
from evidence_warden.site.load import API_ROLE, LoadError, load_site, pooled_url

ROLE_VARIABLE = "SITE_API_PASSWORD"
AWS_PROFILE = "evidence-warden"
AWS_REGION = "eu-central-1"
SSM_PREFIX = "/evidence-warden/"

site_app = typer.Typer(
    help="The public site: its data files and its database (spec: docs/specs/m7-ui-deploy.md).",
    no_args_is_help=True,
)


@site_app.command("export")
def site_export(
    out: Annotated[Path, typer.Option("--out", help="Folder of the web page's data")] = DEFAULT_OUT,
    repo: Annotated[
        list[str] | None, typer.Option("--repo", help="owner/name (default: all with pages)")
    ] = None,
) -> None:
    """Write the published pages, their cited lines and the results as JSON for the web page."""
    try:
        engine = get_engine(get_settings())
        require_schema(engine)
        sites = load_site_repos(engine, repo)
        results = read_results()
    except (SchemaMissingError, EvalError) as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(2) from None
    if not sites:
        typer.echo("Error: no repository has pages", err=True)
        raise typer.Exit(2)
    written = write_site(sites, results, out)
    size = sum(path.stat().st_size for path in written) / 1e6
    typer.echo(f"Wrote {len(written)} files ({size:.1f} MB) to {out.as_posix()}/")


@site_app.command("load")
def site_load(
    to: Annotated[
        str, typer.Option("--to", help="Environment variable that holds the target's URL")
    ],
) -> None:
    """Replace the content of the site's database with this one's. No questions, runs or caches."""
    target = os.environ.get(to, "")
    if not target.startswith(("postgresql://", "postgres://")):
        typer.echo(f"Error: {to} doesn't hold a postgresql:// URL", err=True)
        raise typer.Exit(2)
    source = get_settings().database_url.get_secret_value()
    try:
        report = load_site(source, target, os.environ.get(ROLE_VARIABLE) or None)
    except (LoadError, SchemaMissingError) as exc:
        hint = f" ({ROLE_VARIABLE})" if "password" in str(exc) else ""
        typer.echo(f"Error: {exc}{hint}", err=True)
        raise typer.Exit(2) from None
    except psycopg.OperationalError as exc:
        # The message names the host and the user, never the password.
        typer.echo(f"Error: {str(exc).strip()}", err=True)
        raise typer.Exit(2) from None
    for table, rows in report.rows.items():
        typer.echo(f"{table:<8} {rows:>7,}")
    typer.echo(f"Role {API_ROLE}: {'created' if report.role_created else 'rights refreshed'}")


@site_app.command("secrets")
def site_secrets() -> None:
    """Put the live site's secrets, from this environment, into SSM (docs/deploy.md)."""
    values = {name: os.environ.get(name, "") for name in (*SECRETS, "ALARM_EMAIL")}
    owner_url, password = os.environ.get("SITE_DATABASE_URL", ""), os.environ.get(ROLE_VARIABLE, "")
    values["DATABASE_URL"] = pooled_url(owner_url, password) if owner_url and password else ""
    missing = [name for name, value in values.items() if not value]
    if missing:
        typer.echo(f"Error: empty: {', '.join(missing)} (see infra/site.env.example)", err=True)
        raise typer.Exit(2)
    # This machine may know other AWS accounts, and none of them is this project's.
    if os.environ.get("AWS_PROFILE") != AWS_PROFILE:
        typer.echo(f"Error: set AWS_PROFILE={AWS_PROFILE}", err=True)
        raise typer.Exit(2)
    import boto3

    ssm = boto3.client("ssm", region_name=AWS_REGION)
    for name, value in values.items():
        ssm.put_parameter(Name=SSM_PREFIX + name, Value=value, Type="SecureString", Overwrite=True)
        typer.echo(f"{SSM_PREFIX}{name}")
