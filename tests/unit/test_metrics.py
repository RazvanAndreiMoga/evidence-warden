"""m3-verify C7: agreement metrics."""

import math

from evidence_warden.calibration.metrics import (
    agreement,
    bootstrap_kappa,
    confusion,
    kappa,
    precision_recall,
)


def pairs_from(table: dict[tuple[str, str], int]) -> list[tuple[str, str]]:
    return [pair for pair, count in table.items() for _ in range(count)]


# The usual textbook example: 50 items, two raters, yes/no; 20 yes-yes, 5 yes-no, 10 no-yes,
# 15 no-no. Observed agreement 0.7, chance agreement 0.5, kappa 0.4.
TEXTBOOK = pairs_from({("yes", "yes"): 20, ("yes", "no"): 5, ("no", "yes"): 10, ("no", "no"): 15})


def test_kappa_on_the_textbook_example() -> None:
    assert agreement(TEXTBOOK) == 0.7
    assert math.isclose(kappa(TEXTBOOK), 0.4)


def test_kappa_is_one_for_perfect_agreement_and_nan_when_undefined() -> None:
    assert kappa([("confirmed", "confirmed"), ("contradicted", "contradicted")]) == 1.0
    assert math.isnan(kappa([("confirmed", "confirmed")] * 3))
    assert math.isnan(kappa([]))


def test_confusion_has_every_label_as_row_and_column() -> None:
    table = confusion([("confirmed", "plausible"), ("confirmed", "confirmed")])
    assert table["confirmed"] == {
        "confirmed": 1,
        "plausible": 1,
        "unverifiable": 0,
        "contradicted": 0,
    }
    assert table["contradicted"] == dict.fromkeys(table["contradicted"], 0)


def test_the_bootstrap_interval_is_reproducible_and_brackets_kappa() -> None:
    first = bootstrap_kappa(TEXTBOOK, resamples=500, seed=7)
    assert first == bootstrap_kappa(TEXTBOOK, resamples=500, seed=7)
    assert first != bootstrap_kappa(TEXTBOOK, resamples=500, seed=8)
    low, high = first
    assert low < 0.4 < high
    assert low >= -1
    assert high <= 1


def test_precision_and_recall_of_contradicted() -> None:
    pairs = pairs_from(
        {
            ("contradicted", "contradicted"): 3,
            ("contradicted", "confirmed"): 1,
            ("confirmed", "contradicted"): 1,
            ("confirmed", "confirmed"): 10,
        }
    )
    assert precision_recall(pairs) == (0.75, 0.75)
    precision, recall = precision_recall([("confirmed", "confirmed")])
    assert math.isnan(precision)
    assert math.isnan(recall)


# -- the report ----------------------------------------------------------------------------------


def test_the_report_has_kappa_the_confusion_matrix_and_the_altered_catch_rate() -> None:
    from evidence_warden.agents.schemas import Citation
    from evidence_warden.agents.structured import ModelChoice, RunRecord
    from evidence_warden.agents.verifier import Verdict
    from evidence_warden.calibration.dataset import HumanLabel, Item
    from evidence_warden.calibration.run import CalibrationReport, CalibrationRun

    cites = (Citation(path="a.py", start=1, end=2),)
    owner_verifier = [
        ("page", "confirmed", "confirmed"),
        ("page", "confirmed", "plausible"),
        ("page", "contradicted", "confirmed"),
        ("altered", "contradicted", "contradicted"),
        ("altered", "contradicted", "plausible"),
        ("altered", "confirmed", "confirmed"),
    ]
    items = [
        Item(f"cal-{n}", "acme/demo", "c" * 40, "p", origin, f"claim {n}", cites)  # type: ignore[arg-type]
        for n, (origin, _, _) in enumerate(owner_verifier)
    ]
    labels = {
        f"cal-{n}": HumanLabel(f"cal-{n}", owner, "", "now")
        for n, (_, owner, _) in enumerate(owner_verifier)
    }
    run = CalibrationRun(ModelChoice("verifier", "test/model", "low"), "abc")
    run.verdicts = {
        f"cal-{n}": Verdict(f"cal-{n}", verifier, "r")  # type: ignore[arg-type]
        for n, (_, _, verifier) in enumerate(owner_verifier)
    }
    run.records = [
        RunRecord(
            "calibrate",
            None,
            "verifier",
            "test/model",
            "low",
            "abc",
            1,
            1,
            0,
            0,
            0.5,
            1.0,
            "t",
            True,
        )
    ]
    report = CalibrationReport(run, items, labels, stored={"cal-0": "confirmed"})
    assert report.altered_caught() == (1, 2)
    assert report.false_confirmed() == 1
    text = report.markdown()
    assert "| Cohen's kappa |" in text
    assert "| confirmed | 2 | 1 | 0 | 0 | 3 |" in text
    assert "| contradicted | 1 | 1 | 0 | 1 | 3 |" in text
    assert "| Altered claims the verifier caught | 1 of 2 |" in text
    assert "| Owner says contradicted, verifier says confirmed | 1 |" in text
    assert "`verifier` (`test/model`), effort `low`, prompt version `abc`" in text
    assert "$0.5000 in 1 calls" in text
    assert "| Owner and `warden verify` | 1 | 1.00 |" in text
    assert "| This run and `warden verify` | 1 | 1.00 |" in text
    assert "`warden verify` labels 0 of them contradicted" in text


def test_the_report_counts_page_claims_the_full_verification_leaves_out() -> None:
    from evidence_warden.agents.schemas import Citation
    from evidence_warden.agents.structured import ModelChoice
    from evidence_warden.agents.verifier import Verdict
    from evidence_warden.calibration.dataset import HumanLabel, Item
    from evidence_warden.calibration.run import CalibrationReport, CalibrationRun

    cites = (Citation(path="a.py", start=1, end=2),)
    items = [
        Item(f"cal-{n}", "acme/demo", "c" * 40, "p", "page", f"claim {n}", cites) for n in range(3)
    ]
    labels = {f"cal-{n}": HumanLabel(f"cal-{n}", "confirmed", "", "now") for n in range(3)}
    run = CalibrationRun(ModelChoice("verifier", "test/model", "medium"), "abc")
    run.verdicts = {f"cal-{n}": Verdict(f"cal-{n}", "confirmed", "r") for n in range(3)}
    stored = {"cal-0": "confirmed", "cal-1": "contradicted"}
    text = CalibrationReport(run, items, labels, stored=stored).markdown()
    assert "Page claims still stored with a label from `warden verify`: 2." in text
    assert "| Owner and `warden verify` | 2 | 0.50 |" in text
    assert "| This run and `warden verify` | 2 | 0.50 |" in text
    assert (
        "labels 1 of them contradicted, so they are left off the pages; the owner calls 1" in text
    )
