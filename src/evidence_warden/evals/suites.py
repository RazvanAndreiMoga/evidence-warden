"""The eval suites (spec: docs/specs/m5-evals.md, scope 2). Only `ask` calls a chat model."""

from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from evidence_warden.agents.context import RepoView
from evidence_warden.agents.schemas import CORRECTNESS, GROUNDEDNESS, Citation
from evidence_warden.agents.store import DbVerifyStore
from evidence_warden.calibration.dataset import LABELS_PATH, SET_PATH, read_items, read_labels
from evidence_warden.calibration.metrics import Pair, bootstrap_kappa, kappa
from evidence_warden.calibration.run import LABELS_DIR, read_verdicts
from evidence_warden.calibration.sets import NATURAL_LABELS, NATURAL_VERDICTS
from evidence_warden.db.models import Claim, Page
from evidence_warden.evals.asks import AskRow, EvalError
from evidence_warden.evals.judge import Grade, read_grades
from evidence_warden.evals.judge_set import KAPPA_TARGET, read_answer_labels
from evidence_warden.evals.judge_set import LABELS_PATH as ANSWER_LABELS
from evidence_warden.evals.results import Metric, SuiteResult, share
from evidence_warden.evals.stats import percentile
from evidence_warden.golden import GoldenItem
from evidence_warden.guard.citations import check_claim
from evidence_warden.index.search import Hit
from evidence_warden.obs.costs import cost_report, to_eur

TOP_K = 10
REFUSED = ("refused", "ungrounded")
"""What the reader sees as "Not enough evidence"."""


def flags(yes: int, total: int) -> list[float]:
    return [1.0] * yes + [0.0] * (total - yes)


# -- retrieval -----------------------------------------------------------------------------------


@dataclass(frozen=True)
class QuestionScore:
    question_id: str
    repo: str
    file_recall: float
    evidence_recall: float
    any_file: float
    reciprocal_rank: float


def score_hits(item: GoldenItem, hits: Sequence[Hit], k: int = TOP_K) -> QuestionScore:
    """How much of what answers `item` is in the first `k` chunks."""
    top = hits[:k]
    found = {h.path for h in top} & set(item.files)
    ranges = sum(
        any(h.path == e.path and h.start_line <= e.end and e.start <= h.end_line for h in top)
        for e in item.evidence
    )
    first = next((n for n, h in enumerate(top, 1) if h.path in item.files), None)
    return QuestionScore(
        item.id,
        item.repo,
        len(found) / len(item.files),
        ranges / len(item.evidence),
        float(bool(found)),
        1 / first if first else 0.0,
    )


def _by_repo[T](rows: Sequence[T], repo: Callable[[T], str]) -> dict[str, list[T]]:
    grouped: dict[str, list[T]] = {}
    for row in rows:
        grouped.setdefault(repo(row), []).append(row)
    return grouped


def retrieval_metrics(scores: Sequence[QuestionScore]) -> SuiteResult:
    metrics: list[Metric] = []
    grouped = _by_repo(scores, lambda s: s.repo)
    for name in ("file_recall", "evidence_recall", "any_file", "reciprocal_rank"):
        values = {repo: [float(getattr(s, name)) for s in rows] for repo, rows in grouped.items()}
        metrics += share("retrieval", name, values)
    notes = {
        "questions": f"{len(scores)} answerable golden questions, each searched as written; "
        f"the top {TOP_K} chunks count"
    }
    return SuiteResult(metrics, notes)


def retrieval(
    items: Sequence[GoldenItem], search: Callable[[GoldenItem], Sequence[Hit]]
) -> SuiteResult:
    return retrieval_metrics([score_hits(i, search(i)) for i in items if i.answerable])


# -- citations and claims ------------------------------------------------------------------------


def citations(engine: Engine, views: Sequence[RepoView]) -> SuiteResult:
    """The published sentences checked again, and the writer's own first-draft rates."""
    exist: dict[str, list[float]] = {}
    draft_exist: dict[str, list[float]] = {}
    draft_valid: dict[str, list[float]] = {}
    for view in views:
        with Session(engine) as session:
            rows = session.execute(
                select(Claim.text, Claim.citations)
                .join(Page, Claim.page_id == Page.id)
                .where(
                    Page.repo_id == view.repo_id,
                    Claim.citation_valid.is_(True),
                    Claim.status.is_distinct_from("contradicted"),
                )
            ).all()
            stats = session.scalars(select(Page.stats).where(Page.repo_id == view.repo_id)).all()
        exist[view.name] = [
            float(
                check_claim(
                    text, [Citation.model_validate(c) for c in cites], view.files
                ).location_valid
            )
            for text, cites in rows
        ]
        drafted = sum(int(s["claims_drafted"]) for s in stats)
        draft_exist[view.name] = flags(
            sum(int(s["valid_location_at_draft"]) for s in stats), drafted
        )
        draft_valid[view.name] = flags(sum(int(s["valid_at_draft"]) for s in stats), drafted)
    metrics = [
        *share("citations", "published_exist", exist),
        *share("citations", "draft_exist", draft_exist),
        *share("citations", "draft_valid", draft_valid),
    ]
    return SuiteResult(metrics)


def claims(engine: Engine, views: Sequence[RepoView]) -> SuiteResult:
    """The verifier's labels, at the first check and now, over all sentences it checked."""
    store = DbVerifyStore(engine)
    confirmed: dict[str, list[float]] = {}
    first_false: dict[str, list[float]] = {}
    now_false: dict[str, list[float]] = {}
    unverified = 0
    for view in views:
        now: Counter[str] = store.current_labels(view.repo_id)
        first = store.first_labels(view.repo_id)
        unverified += now.pop("unverified", 0)
        total = sum(now.values())
        confirmed[view.name] = flags(now["confirmed"], total)
        now_false[view.name] = flags(now["contradicted"], total)
        first_false[view.name] = flags(first["contradicted"], sum(first.values()))
    metrics = [
        *share("claims", "confirmed", confirmed),
        *share("claims", "contradicted_first", first_false),
        *share("claims", "contradicted_now", now_false),
    ]
    notes = {"not checked yet": f"{unverified} sentences"} if unverified else {}
    return SuiteResult(metrics, notes)


# -- calibration ---------------------------------------------------------------------------------


def _kappa(name: str, pairs: Sequence[Pair]) -> Metric:
    low, high = bootstrap_kappa(pairs)
    return Metric("calibration", name, None, kappa(pairs), len(pairs), low, high)


def calibration(judge_grades: Path, judge_model: str, *, root: Path = Path()) -> SuiteResult:
    """From the saved labels: the owner's, the verifier's and the judge's."""
    labels = read_labels(root / LABELS_PATH)
    verdicts = read_verdicts(root / LABELS_DIR / "verifier-medium.jsonl")
    items = read_items(root / SET_PATH)
    pairs = [
        (labels[i.id].label, verdicts[i.id].label)
        for i in items
        if i.id in labels and i.id in verdicts
    ]
    metrics = [_kappa("verifier_kappa", pairs)]
    notes: dict[str, str] = {}
    pending = []

    natural = read_labels(root / NATURAL_LABELS)
    rejected = [k for k, v in _saved(root / NATURAL_VERDICTS).items() if v == "contradicted"]
    judged = [float(natural[k].label == "contradicted") for k in rejected if k in natural]
    if judged:
        metrics += share("calibration", "verifier_rejections_right", {"": judged})[:1]
    else:
        pending.append("the owner's labels of the writer's own errors")

    miscited = _saved(root / LABELS_DIR / "miscited-verifier-medium.jsonl")
    if miscited:
        values = [float(label != "confirmed") for label in miscited.values()]
        metrics += share("calibration", "miscited_not_confirmed", {"": values})[:1]

    answers = read_answer_labels(root / ANSWER_LABELS)
    grades = read_grades(root / judge_grades, judge_model)
    both = [(answers[k], g) for k, g in sorted(grades.items()) if k in answers]
    if both:
        metrics += [
            _kappa("judge_kappa_correctness", [(a.correctness, g.correctness) for a, g in both]),
            _kappa("judge_kappa_groundedness", [(a.groundedness, g.groundedness) for a, g in both]),
        ]
    else:
        pending.append("the owner's labels of the Ask answers")
    if pending:
        notes["still missing"] = "; ".join(pending)
    return SuiteResult(metrics, notes)


def _saved(path: Path) -> dict[str, str]:
    return {k: v.label for k, v in read_verdicts(path).items()} if path.exists() else {}


def judge_warning(result: SuiteResult | None) -> str | None:
    """What must stand next to every judged number until the judge has earned trust."""
    found = {m.name: m.value for m in result.metrics} if result else {}
    values = [found.get(f"judge_kappa_{n}") for n in ("correctness", "groundedness")]
    known = [v for v in values if v is not None]
    if len(known) < 2:
        return (
            "the judge has not been compared with the owner's labels yet, so the Ask numbers "
            "are provisional."
        )
    if min(known) < KAPPA_TARGET:
        return (
            f"the judge agrees with the owner less than the target of {KAPPA_TARGET} on at least "
            "one label, so read the Ask numbers with care."
        )
    return None


# -- ask -----------------------------------------------------------------------------------------


def ask_metrics(
    items: Sequence[GoldenItem],
    rows: Mapping[str, AskRow],
    grades: Mapping[str, Grade],
    suite: str = "ask",
) -> list[Metric]:
    """`items` must all have a row, and every answered answerable one a grade."""
    missing = [i.id for i in items if i.id not in rows]
    if missing:
        raise EvalError(f"no answer yet for {', '.join(missing)}: run it again")
    answerable = [i for i in items if i.answerable]
    answered = [i for i in answerable if rows[i.id].status not in REFUSED]
    ungraded = [i.id for i in answered if i.id not in grades]
    if ungraded:
        raise EvalError(f"no grade yet for {', '.join(ungraded)}: run it again")
    for grade in grades.values():
        if grade.correctness not in CORRECTNESS or grade.groundedness not in GROUNDEDNESS:
            raise EvalError(f"unknown label for {grade.key}")

    def per_repo(
        some: Sequence[GoldenItem], value: Callable[[GoldenItem], bool]
    ) -> dict[str, list[float]]:
        return {
            repo: [float(value(i)) for i in group]
            for repo, group in _by_repo(some, lambda i: i.repo).items()
        }

    def label(item: GoldenItem) -> str:
        """An answerable question that was refused is neither correct nor wrong."""
        grade = grades.get(item.id)
        return "refused" if rows[item.id].status in REFUSED or not grade else grade.correctness

    kept = {
        repo: [
            flag
            for i in group
            for flag in flags(
                len(rows[i.id].citations), len(rows[i.id].citations) + rows[i.id].dropped
            )
        ]
        for repo, group in _by_repo(items, lambda i: i.repo).items()
    }
    refused = [i for i in items if not i.answerable]
    return [
        *share(suite, "correct", per_repo(answerable, lambda i: label(i) == "correct")),
        *share(suite, "wrong", per_repo(answerable, lambda i: label(i) == "wrong")),
        *share(
            suite,
            "supported",
            per_repo(answered, lambda i: grades[i.id].groundedness == "supported"),
        ),
        *share(
            suite,
            "refused_unanswerable",
            per_repo(refused, lambda i: rows[i.id].status in REFUSED),
        ),
        *share(
            suite,
            "refused_answerable",
            per_repo(answerable, lambda i: rows[i.id].status in REFUSED),
        ),
        *share(suite, "citations_kept", kept),
        *share(
            suite,
            "golden_file_cited",
            per_repo(answered, lambda i: bool({c.path for c in rows[i.id].cites()} & set(i.files))),
        ),
    ]


# -- cost ----------------------------------------------------------------------------------------


def cost(
    engine: Engine, views: Sequence[RepoView], rows: Sequence[AskRow], usd_per_eur: float
) -> SuiteResult:
    """What the pages published now cost, and what a question costs and takes."""
    store = DbVerifyStore(engine)
    metrics: list[Metric] = []
    spent: dict[str, float] = {}
    published: dict[str, int] = {}
    for view in views:
        report = cost_report(engine, view.name)
        usd = report.live_write_usd + report.live_verify_usd + report.live_rewrite_usd
        labels = store.current_labels(view.repo_id)
        spent[view.name] = to_eur(usd, usd_per_eur)
        published[view.name] = sum(labels.values()) - labels["contradicted"]
    total, count = sum(spent.values()), sum(published.values())
    if count:
        metrics.append(Metric("cost", "eur_per_repo", None, total / len(views), len(views)))
        metrics += [Metric("cost", "eur_per_repo", r, v, 1) for r, v in spent.items()]
        metrics.append(Metric("cost", "eur_per_1000", None, 1000 * total / count, count))
        metrics += [
            Metric("cost", "eur_per_1000", r, 1000 * v / published[r], published[r])
            for r, v in spent.items()
            if published[r]
        ]
    grouped = _by_repo(rows, lambda r: r.repo)
    metrics += share(
        "cost",
        "eur_per_question",
        {repo: [to_eur(r.cost_usd, usd_per_eur) for r in group] for repo, group in grouped.items()},
    )
    timings = {
        "answer": lambda r: r.seconds,
        "first_token": lambda r: r.first_token_seconds,
    }
    for prefix, read in timings.items():
        for name, q in (("p50", 0.5), ("p95", 0.95)):
            for repo, group in [(None, list(rows)), *grouped.items()]:
                values = [v for v in map(read, group) if v is not None]
                if values:
                    metrics.append(
                        Metric("cost", f"{prefix}_{name}", repo, percentile(values, q), len(values))
                    )
    notes = {
        "included": "the writing, verifying and rewriting runs behind the sentences published "
        "now; not calibration or replaced attempts",
        "rate": f"{usd_per_eur} USD per EUR",
    }
    return SuiteResult(metrics, notes)
