"""m3-verify C5 and C6: building the calibration set, and labelling it in the terminal."""

import io
import json
from collections.abc import Iterator
from pathlib import Path

import pytest
from rich.console import Console

from evidence_warden.agents.context import RepoView
from evidence_warden.agents.schemas import AlteredClaim, Citation
from evidence_warden.agents.verifier import Verdict, VerifyClaim
from evidence_warden.calibration.dataset import (
    CalibrationError,
    HumanLabel,
    Item,
    RepoSource,
    append_label,
    build_set,
    read_items,
    read_labels,
    write_items,
)
from evidence_warden.calibration.labeller import Labeller
from evidence_warden.calibration.sets import (
    LabelledSource,
    build_miscited,
    build_natural,
    claim_key,
    natural_markdown,
    natural_result,
    shares,
    used_keys,
)
from evidence_warden.guard.citations import check_claim
from support.demo_repo import COMMIT, TEXTS, demo_view

CORE = "src/demo/core.py"
DEMO = demo_view()
OTHER = RepoView.from_texts("acme/other", "https://github.com/acme/other", COMMIT, TEXTS)


def claims(prefix: str, count: int) -> list[VerifyClaim]:
    """Claims that pass the citation checks: each names `load`, cited at its definition."""
    return [
        VerifyClaim(
            f"{n}",
            f"`load` returns the result of `Loader.run` ({prefix}{n}).",
            (Citation(path=CORE, start=20, end=22),),
            page="core",
        )
        for n in range(1, count + 1)
    ]


def flip(view: RepoView, claim: VerifyClaim) -> AlteredClaim:
    return AlteredClaim(text=claim.text.replace("returns", "discards"), change="returns → discards")


SOURCES = [RepoSource(DEMO, claims("d", 8)), RepoSource(OTHER, claims("o", 8))]


def build(**kwargs: object) -> list[Item]:
    options: dict[str, object] = {"per_repo": 3, "altered": 2, **kwargs}
    return build_set(SOURCES, options.pop("alter", flip), **options)  # type: ignore[arg-type]


# -- C5: the set ---------------------------------------------------------------------------------


def test_the_set_has_page_and_altered_claims_from_each_repository() -> None:
    items = build()
    assert len(items) == 10
    for repo in ("acme/demo", "acme/other"):
        mine = [i for i in items if i.repo == repo]
        assert sorted(i.origin for i in mine) == ["altered", "altered", "page", "page", "page"]
    assert [i.id for i in items] == [f"cal-{n:03d}" for n in range(1, 11)]
    assert {i.commit for i in items} == {COMMIT}


def test_the_set_is_the_same_for_a_seed_and_differs_for_another() -> None:
    assert build(seed=1) == build(seed=1)
    assert [i.text for i in build(seed=1)] != [i.text for i in build(seed=2)]


def test_altered_claims_differ_from_their_sources_pass_the_checks_and_keep_the_change() -> None:
    items = build()
    pages = {(i.repo, i.text) for i in items if i.origin == "page"}
    for item in (i for i in items if i.origin == "altered"):
        assert item.text != item.source_text
        assert "discards" in item.text
        assert item.change == "returns → discards"
        assert (item.repo, item.source_text) not in pages
        assert check_claim(item.text, item.citations, DEMO.files, DEMO.enclosing_names).valid


def test_a_failed_alteration_falls_through_to_the_next_claim() -> None:
    calls: list[str] = []

    def sometimes(view: RepoView, claim: VerifyClaim) -> AlteredClaim:
        calls.append(claim.key)
        if len(calls) == 1:
            return AlteredClaim(text=claim.text, change="nothing")  # same text: rejected
        if len(calls) == 2:
            raise RuntimeError("model failed")
        if len(calls) == 3:
            # `parse_line` is not in the cited lines: fails the grounding check
            return AlteredClaim(text="`parse_line` returns nothing.", change="name")
        return flip(view, claim)

    items = build(alter=sometimes)
    assert sum(i.origin == "altered" for i in items) == 4
    assert len(calls) == 7


def test_too_many_failed_alterations_in_a_row_stop_the_build() -> None:
    def never(view: RepoView, claim: VerifyClaim) -> AlteredClaim:
        return AlteredClaim(text=claim.text, change="nothing")

    with pytest.raises(CalibrationError, match="5 alterations in a row"):
        build(alter=never)


def test_a_repository_with_too_few_claims_is_refused() -> None:
    with pytest.raises(CalibrationError, match="needs 15"):
        build(per_repo=10, altered=5)


def test_items_and_labels_round_trip_through_jsonl(tmp_path: Path) -> None:
    items = build()
    path = tmp_path / "set.jsonl"
    write_items(path, items)
    assert read_items(path) == items
    assert path.read_bytes().count(b"\r") == 0

    labels = tmp_path / "labels.jsonl"
    append_label(labels, "cal-001", "confirmed")
    append_label(labels, "cal-001", "contradicted", "second thoughts")
    append_label(labels, "cal-002", "plausible")
    read = read_labels(labels)
    assert {k: (v.label, v.note) for k, v in read.items()} == {
        "cal-001": ("contradicted", "second thoughts"),
        "cal-002": ("plausible", ""),
    }
    with pytest.raises(CalibrationError, match="unknown label"):
        append_label(labels, "cal-003", "maybe")


def test_saved_verifier_labels_round_trip_and_bad_lines_are_errors(tmp_path: Path) -> None:
    from evidence_warden.agents.structured import ModelChoice
    from evidence_warden.agents.verifier import Verdict
    from evidence_warden.calibration.run import CalibrationRun, read_verdicts, write_verdicts

    run = CalibrationRun(ModelChoice("verifier", "test/model", "medium"), "abc")
    run.verdicts = {
        "cal-2": Verdict("cal-2", "contradicted", "line 3 says otherwise"),
        "cal-1": Verdict("cal-1", "confirmed", "lines 1-2 show it"),
    }
    path = tmp_path / "verifier-medium.jsonl"
    write_verdicts(path, run.verdicts)
    assert read_verdicts(path) == run.verdicts
    path.write_text('{"item": "cal-1", "label": "maybe", "reason": "r"}\n', encoding="utf-8")
    with pytest.raises(CalibrationError, match="unknown label 'maybe'"):
        read_verdicts(path)
    path.write_text('{"item": "cal-1"}\n', encoding="utf-8")
    with pytest.raises(CalibrationError, match="not a saved verifier label"):
        read_verdicts(path)


def test_an_empty_set_file_is_an_error(tmp_path: Path) -> None:
    with pytest.raises(CalibrationError, match="calibration build"):
        read_items(tmp_path / "missing.jsonl")


# -- C6: the labeller ----------------------------------------------------------------------------


def labeller(
    items: list[Item], path: Path, keys: list[str], lines: Iterator[str] | None = None
) -> tuple[Labeller, io.StringIO]:
    out = io.StringIO()
    console = Console(file=out, width=200, color_system=None, highlight=False)
    queue = iter(keys)
    notes = lines or iter([])
    return (
        Labeller(
            items,
            {"acme/demo": DEMO, "acme/other": OTHER},
            path,
            console,
            read_key=lambda: next(queue),
            read_line=lambda prompt: next(notes),
        ),
        out,
    )


def saved(path: Path) -> list[tuple[str, str, str]]:
    return [
        (row["item"], row["label"], row["note"])
        for row in map(json.loads, path.read_text(encoding="utf-8").splitlines())
    ]


def test_labels_are_saved_at_once_with_notes_back_and_skip(tmp_path: Path) -> None:
    items = build()[:4]
    path = tmp_path / "labels.jsonl"
    keys = ["1", "n", "4", "b", "2", "s", "3", "q"]
    tool, _ = labeller(items, path, keys, iter(["looks off"]))
    assert tool.run() == 3
    assert saved(path) == [
        (items[0].id, "confirmed", ""),
        (items[1].id, "contradicted", "looks off"),
        (items[1].id, "plausible", ""),  # back, then relabelled
        (items[3].id, "unverifiable", ""),  # items[2] was skipped
    ]


def test_the_labeller_resumes_at_the_first_unlabelled_item(tmp_path: Path) -> None:
    items = build()[:3]
    path = tmp_path / "labels.jsonl"
    append_label(path, items[0].id, "confirmed")
    tool, out = labeller(items, path, ["q"])
    tool.run()
    shown = out.getvalue()
    assert "[2/3]" in shown
    assert "[1/3]" not in shown
    assert "1 of 3 labelled" in shown


def test_the_labeller_shows_the_code_with_cited_lines_marked(tmp_path: Path) -> None:
    items = build()[:1]
    tool, out = labeller(items, tmp_path / "labels.jsonl", ["q"])
    tool.run()
    shown = out.getvalue()
    assert "> 22|     return Loader(path).run()" in shown
    assert "[n] note  [b] back  [s] skip  [?] definitions  [q] quit" in shown
    assert "  17|         return parse_line(self.path)" in shown  # margin, not cited
    assert (
        f"https://github.com/acme/{items[0].repo.split('/')[1]}/blob/{COMMIT}/{CORE}#L20-L22"
        in shown
    )


def test_the_labeller_never_shows_origin_change_source_or_verifier_labels(tmp_path: Path) -> None:
    items = build()
    path = tmp_path / "labels.jsonl"
    tool, out = labeller(items, path, ["1"] * len(items))
    tool.run()
    shown = out.getvalue()
    for item in (i for i in items if i.origin == "altered"):
        assert item.change not in shown
        assert item.source_text not in shown
    for word in ("altered", "origin", "verifier says"):
        assert word not in shown


def test_the_definitions_are_the_verifiers_own(tmp_path: Path) -> None:
    items = build()[:1]
    tool, out = labeller(items, tmp_path / "labels.jsonl", ["?", "x", "q"])
    tool.run()
    assert "`plausible`: the cited lines show part of the claim" in out.getvalue()


def test_the_gap_mark_falls_back_to_dots_on_a_code_page_terminal(tmp_path: Path) -> None:
    items = build()[:1]
    raw = io.BytesIO()
    stream = io.TextIOWrapper(raw, encoding="cp1252", errors="strict")
    console = Console(file=stream, width=200, color_system=None, highlight=False)
    queue = iter(["q"])
    tool = Labeller(
        items,
        {"acme/demo": DEMO, "acme/other": OTHER},
        tmp_path / "labels.jsonl",
        console,
        read_key=lambda: next(queue),
        read_line=lambda prompt: "",
    )
    tool.run()
    stream.flush()
    shown = raw.getvalue().decode("cp1252")
    assert "  ..." in shown
    assert "⋮" not in shown


# -- m5-evals E3: the natural and the miscited set ------------------------------------------------


def labelled(prefix: str, view: RepoView) -> LabelledSource:
    """Eight claims per label, about two files."""
    out = []
    for label in ("confirmed", "plausible", "contradicted"):
        for n in range(8):
            text, cite = (
                (f"`load` runs `Loader.run` ({prefix} {label} {n}).", (CORE, 20, 22))
                if n % 2
                else (
                    f"`split` splits the line ({prefix} {label} {n}).",
                    ("src/demo/parse.py", 5, 6),
                )
            )
            claim = VerifyClaim(
                f"{label}{n}", text, (Citation(path=cite[0], start=cite[1], end=cite[2]),), "core"
            )
            out.append((claim, Verdict(claim.key, label, f"because {label}")))
    return LabelledSource(view, out)


LABELLED = [labelled("d", DEMO), labelled("o", OTHER)]
COUNTS = {"contradicted": 5, "plausible": 2, "confirmed": 4}


def test_shares_differ_by_at_most_one() -> None:
    assert shares(20, 3) == [7, 7, 6]
    assert shares(15, 3) == [5, 5, 5]


def test_the_natural_set_draws_per_label_and_keeps_the_labels_apart() -> None:
    items, verdicts = build_natural(LABELLED, [], counts=COUNTS)
    assert [i.id for i in items] == [f"nat-{n:03d}" for n in range(1, 12)]
    assert sorted(verdicts) == [i.id for i in items]
    drawn: list[str] = [verdicts[i.id].label for i in items]
    assert {label: drawn.count(label) for label in COUNTS} == COUNTS
    contradicted = [i.repo for i in items if verdicts[i.id].label == "contradicted"]
    assert sorted(contradicted).count("acme/demo") == 3
    # Nothing in the set file gives the verifier's label away.
    for item in items:
        saved = {k: v for k, v in item.as_json().items() if k != "text"}
        assert not any(label in json.dumps(saved) for label in COUNTS)
        assert item.origin == "page"
    assert build_natural(LABELLED, [], counts=COUNTS) == (items, verdicts)


def test_the_natural_set_never_reuses_a_claim_of_the_first_set() -> None:
    claim = LABELLED[0].claims[-1][0]
    altered = Item(
        "cal-001", "acme/demo", COMMIT, "core", "altered", "changed", claim.citations, claim.text
    )
    pages = [
        Item("cal-002", "acme/demo", COMMIT, "core", "page", c.text, c.citations)
        for c, v in LABELLED[0].claims
        if v.label == "contradicted" and c is not claim
    ][:4]
    used = [altered, *pages]
    items, _ = build_natural(LABELLED, used, counts={"contradicted": 6})
    taken = used_keys(used)
    mine = [i for i in items if i.repo == "acme/demo"]
    assert len(mine) == 3
    assert not taken & {claim_key(i.repo, i.text, i.citations) for i in mine}
    with pytest.raises(CalibrationError, match="acme/demo has 3 unused contradicted claims"):
        build_natural(LABELLED, used, counts={"contradicted": 8})


def test_miscited_claims_cite_other_files_that_lack_their_names() -> None:
    items = build_miscited(LABELLED, [], per_repo=3)
    assert len(items) == 6
    assert {i.origin for i in items} == {"miscited"}
    sources = {claim.text: claim.citations for s in LABELLED for claim, _ in s.claims}
    for item in items:
        own = {c.path for c in sources[item.text]}
        assert own.isdisjoint(c.path for c in item.citations)
        result = check_claim(item.text, item.citations, DEMO.files, DEMO.enclosing_names)
        assert [e.check for e in result.errors if e.check != "grounding"] == []
        assert not result.valid
        assert "confirmed" in item.text


def test_too_few_claims_to_miscite_is_an_error() -> None:
    with pytest.raises(CalibrationError, match="acme/demo: only 8 of 9"):
        build_miscited(LABELLED, [], per_repo=9)


def test_the_natural_report_weights_each_label_by_its_share_of_the_pages() -> None:
    verdicts = {
        **{f"n{i}": Verdict(f"n{i}", "contradicted", "") for i in range(4)},
        **{f"c{i}": Verdict(f"c{i}", "confirmed", "") for i in range(2)},
    }
    labels = {
        key: HumanLabel(key, label, "", "2026-12-23T00:00:00+00:00")
        for key, label in {
            "n0": "contradicted",
            "n1": "contradicted",
            "n2": "contradicted",
            "n3": "plausible",
            "c0": "confirmed",
            "c1": "confirmed",
        }.items()
    }
    result = natural_result(verdicts, labels, {"contradicted": 10, "confirmed": 90})
    assert result.precision("contradicted") == (3, 4)
    assert result.accepted() == (1, 4)
    assert result.false_rate() == pytest.approx(0.075)  # 10 x 3/4 of 100
    text = natural_markdown(result, 45)
    assert "Labelled by the owner: 6 of 45." in text
    assert "| contradicted | 10 | 4 | 0 | 1 | 0 | 3 |" in text
    assert "7.5%" in text
