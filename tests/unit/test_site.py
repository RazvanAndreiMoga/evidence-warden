"""Spec m7-ui-deploy G1: the site's data files, made without a database."""

import json
from pathlib import Path

import boto3
import pytest
from typer.testing import CliRunner

from evidence_warden.cli import app
from evidence_warden.evals.results import Metric, SuiteResult
from evidence_warden.render import RenderClaim, RenderPage, RenderRepo
from evidence_warden.site.export import (
    MAX_CITED_LINES,
    SiteRepo,
    examples,
    index_json,
    page_json,
    results_json,
    write_site,
)
from evidence_warden.site.load import pooled_url

SHA = "a565c2cc41599c48eabc6b7b7f5b826d43c5a6d7"  # pragma: allowlist secret
MAIN, CLI = "src/dotenv/main.py", "src/dotenv/cli.py"
FILES = {
    MAIN: "".join(f"line {i}\n" for i in range(1, 201)),
    CLI: "first\x0cstill first\nsecond <b>\n",
}


def claim(
    position: int,
    text: str,
    *cites: tuple[str, int, int],
    status: str | None = "confirmed",
    valid: bool = True,
    section: str = "Loading",
    reason: str | None = "The lines say so.",
) -> RenderClaim:
    return RenderClaim(section, position, text, cites, valid, status, "openrouter/x", reason)


def site(*claims: RenderClaim, name: str = "theskumar/python-dotenv", slug: str = "p") -> SiteRepo:
    repo = RenderRepo(name, f"https://github.com/{name}", SHA)
    page = RenderPage(slug, "Loading", "module", 0, "anthropic/writer", claims)
    return SiteRepo(repo, "v1", "2026-12-20", [page], FILES)


def test_only_published_sentences_are_exported_in_order() -> None:
    data = site(
        claim(3, "Last.", (MAIN, 1, 1), section="End"),
        claim(0, "First.", (MAIN, 1, 2), (CLI, 2, 2)),
        claim(1, "Wrong citation.", (MAIN, 999, 1000), valid=False),
        claim(2, "Found false.", (MAIN, 5, 6), status="contradicted"),
        claim(4, "Not checked.", (MAIN, 1, 2), status=None, section="End", reason=None),
    )
    page = page_json(data, data.pages[0])
    assert [s["heading"] for s in page["sections"]] == ["Loading", "End"]
    sentences = [s for section in page["sections"] for s in section["sentences"]]
    assert [(s["id"], s["label"], s["cites"]) for s in sentences] == [
        ("s0", "confirmed", [1, 2]),
        ("s3", "confirmed", [3]),
        ("s4", "unchecked", [1]),
    ]
    assert (page["writer"], page["verifiers"]) == ("anthropic/writer", ["openrouter/x"])
    text = json.dumps(page) + json.dumps(index_json([data]))
    assert "Found false" not in text
    assert "Wrong citation" not in text


def test_links_and_html_are_removed_from_sentences_and_reasons() -> None:
    bad = "See [the docs](https://evil.example/x) <img src=x> or https://evil.example/y.\nNow."
    data = site(claim(0, bad, (MAIN, 1, 1), reason=bad))
    [sentence] = page_json(data, data.pages[0])["sections"][0]["sentences"]
    for text in (sentence["text"], sentence["reason"]):
        assert "evil.example" not in text
        assert "<" not in text
        assert "\n" not in text
        assert text.startswith("See the docs")


def test_cited_lines_are_the_files_own_and_long_ranges_are_cut() -> None:
    data = site(claim(0, "Long.", (MAIN, 11, 90)), claim(1, "Odd file.", (CLI, 1, 2)))
    long, odd = page_json(data, data.pages[0])["cites"]
    assert (long["start"], long["end"], long["omitted"]) == (11, 90, 80 - MAX_CITED_LINES)
    assert long["lines"][0] == "line 11"
    assert len(long["lines"]) == MAX_CITED_LINES
    assert long["url"].endswith(f"/blob/{SHA}/{MAIN}#L11-L90")
    # Only a newline ends a line, as in the index; code is data and stays as it is.
    assert odd["lines"] == ["first\x0cstill first", "second <b>"]


def test_the_index_counts_published_sentences_per_label() -> None:
    data = site(
        claim(0, "a", (MAIN, 1, 1)),
        claim(1, "b", (MAIN, 1, 1), status="plausible"),
        claim(2, "c", (MAIN, 1, 1), status="contradicted"),
    )
    [repo] = index_json([data])["repos"]
    assert repo["labels"] == {"confirmed": 1, "plausible": 1}
    assert (repo["ref"], repo["commit"], repo["indexed"]) == ("v1", SHA, "2026-12-20")
    assert repo["pages"] == [
        {"slug": "p", "title": "Loading", "kind": "module", "labels": repo["labels"]}
    ]


def test_examples_are_short_confirmed_and_alternate_between_repositories() -> None:
    text = "`load_dotenv` returns `True` when at least one variable was set by the call."
    good = claim(5, text, (MAIN, 10, 14))
    first = site(
        claim(0, text, (MAIN, 10, 14), status="plausible"),
        claim(1, text, (MAIN, 10, 14), (MAIN, 20, 24)),
        claim(2, text, (MAIN, 10, 60)),
        claim(3, "`Short`.", (MAIN, 10, 14)),
        good,
    )
    second = site(good, name="encode/httpx")
    found = examples([first, second])
    assert [(e["repo"], e["id"]) for e in found] == [
        ("theskumar/python-dotenv", "s5"),
        ("encode/httpx", "s5"),
    ]
    assert found[0]["cite"]["lines"] == [f"line {i}" for i in range(10, 15)]


def test_results_keep_the_wording_format_and_missed_targets_of_the_readme() -> None:
    metrics = [
        Metric("claims", "confirmed", None, 0.8521, 1204, 0.8322, 0.8721),
        Metric("claims", "confirmed", "encode/httpx", 0.8834, 506, 0.85, 0.91),
        Metric("claims", "contradicted_now", None, 0.05, 1204, 0.05, 0.05),
    ]
    [suite] = results_json({"claims": SuiteResult(metrics, {}, "2026-12-23", "x")})["suites"]
    assert (suite["name"], suite["date"]) == ("claims", "2026-12-23")
    confirmed, contradicted = suite["rows"]
    assert confirmed["label"] == "Sentences confirmed by the verifier"
    assert (confirmed["value"], confirmed["interval"]) == ("85.2%", ["83.2%", "87.2%"])
    assert confirmed["goal"] == {"at_least": True, "value": "70%", "met": True}
    assert confirmed["repos"] == {"encode/httpx": "88.3%"}
    assert contradicted["goal"] == {"at_least": False, "value": "2%", "met": False}
    assert contradicted["interval"] is None


@pytest.mark.parametrize("stale", ["old.json", "gone/repo/page.json"])
def test_a_new_export_replaces_the_old_one(tmp_path: Path, stale: str) -> None:
    (tmp_path / stale).parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / stale).write_text("{}")
    written = write_site([site(claim(0, "a é", (MAIN, 1, 1)))], {}, tmp_path)
    names = {p.relative_to(tmp_path).as_posix() for p in tmp_path.glob("**/*.json")}
    assert names == {"index.json", "results.json", "theskumar/python-dotenv/p.json"}
    assert len(written) == 3
    page = json.loads((tmp_path / "theskumar/python-dotenv/p.json").read_text("utf-8"))
    assert page["sections"][0]["sentences"][0]["text"] == "a é"


# -- the live database's address, and the secrets --------------------------------------------------

NEON = "ep-calm-1.eu-central-1.aws.neon.tech/site?sslmode=require"
OWNER = f"postgresql://owner:o@{NEON}"  # pragma: allowlist secret
SITE_ENV = {
    "SITE_DATABASE_URL": OWNER,
    "SITE_API_PASSWORD": "p@ss/word",  # pragma: allowlist secret
    "ORIGIN_KEY": "fake-origin-key",  # pragma: allowlist secret
    "ANTHROPIC_API_KEY": "fake-anthropic-key",  # pragma: allowlist secret
    "VOYAGE_API_KEY": "fake-voyage-key",  # pragma: allowlist secret
    "ALARM_EMAIL": "owner@example.com",
    "AWS_PROFILE": "evidence-warden",
}


def test_the_api_reaches_neon_through_its_pooler_as_its_own_role() -> None:
    url = pooled_url(OWNER, "p@ss/word")
    host = "ep-calm-1-pooler.eu-central-1.aws.neon.tech/site?sslmode=require"
    assert url == "postgresql://" + "warden_api:p%40ss%2Fword@" + host
    assert pooled_url(url, "p@ss/word") == url
    assert "@127.0.0.1:5432/x" in pooled_url("postgresql://a:b@127.0.0.1:5432/x", "p")


class FakeSsm:
    def __init__(self) -> None:
        self.stored: dict[str, str] = {}

    def put_parameter(self, *, Name: str, Value: str, Type: str, Overwrite: bool) -> None:  # noqa: N803
        assert (Type, Overwrite) == ("SecureString", True)
        self.stored[Name] = Value


@pytest.fixture
def ssm(monkeypatch: pytest.MonkeyPatch) -> FakeSsm:
    fake = FakeSsm()
    monkeypatch.setattr(boto3, "client", lambda service, region_name: fake)
    for name, value in SITE_ENV.items():
        monkeypatch.setenv(name, value)
    return fake


def test_the_secrets_go_to_ssm_and_are_never_printed(ssm: FakeSsm) -> None:
    result = CliRunner().invoke(app, ["site", "secrets"])
    assert result.exit_code == 0, result.output
    assert set(ssm.stored) == {
        f"/evidence-warden/{name}"
        for name in (
            "DATABASE_URL",
            "ANTHROPIC_API_KEY",
            "VOYAGE_API_KEY",
            "ORIGIN_KEY",
            "ALARM_EMAIL",
        )
    }
    # Not the owner's address, which could change the content.
    assert ssm.stored["/evidence-warden/DATABASE_URL"].startswith("postgresql://warden_api:")
    for value in ssm.stored.values():
        assert value not in result.output


@pytest.mark.parametrize(
    ("name", "value"), [("VOYAGE_API_KEY", ""), ("AWS_PROFILE", "default"), ("AWS_PROFILE", "")]
)
def test_an_empty_secret_or_another_account_stops_before_anything_is_stored(
    ssm: FakeSsm, monkeypatch: pytest.MonkeyPatch, name: str, value: str
) -> None:
    monkeypatch.setenv(name, value)
    result = CliRunner().invoke(app, ["site", "secrets"])
    assert result.exit_code == 2
    assert name in result.output
    assert ssm.stored == {}
