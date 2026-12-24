"""Spec m7-ui-deploy G3: the limits in Postgres, with their own database `warden_test_limits`."""

from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import psycopg
import pytest
from sqlalchemy import Engine, delete, select
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from evidence_warden.config import Settings
from evidence_warden.db import session as db
from evidence_warden.db.models import ApiRate, ApiSpend
from evidence_warden.guard.limits import RESERVE_USD, Caps, DbLimits, LimitError

pytestmark = pytest.mark.integration

TEST_DB = "warden_test_limits"
NOON = datetime(2026, 12, 24, 12, 0, 30, tzinfo=UTC)
ADDRESS = "203.0.113.7:46532"


@pytest.fixture(scope="module")
def engine() -> Iterator[Engine]:
    admin = Settings().database_url.get_secret_value()
    url = make_url(admin).set(database=TEST_DB).render_as_string(hide_password=False)
    with psycopg.connect(admin, autocommit=True, connect_timeout=5) as conn:
        conn.execute(f"DROP DATABASE IF EXISTS {TEST_DB} WITH (FORCE)")
        conn.execute(f"CREATE DATABASE {TEST_DB}")
    db.upgrade(url)
    engine = db.get_engine(url=url)
    yield engine
    engine.dispose()
    with psycopg.connect(admin, autocommit=True, connect_timeout=5) as conn:
        conn.execute(f"DROP DATABASE IF EXISTS {TEST_DB} WITH (FORCE)")


@pytest.fixture(autouse=True)
def empty(engine: Engine) -> None:
    with Session(engine) as session, session.begin():
        session.execute(delete(ApiSpend))
        session.execute(delete(ApiRate))


class Now:
    def __init__(self, at: datetime = NOON) -> None:
        self.at = at

    def __call__(self) -> datetime:
        return self.at


def limits(
    engine: Engine, day: float = 0.70, month: float = 21.0, now: Now | None = None
) -> DbLimits:
    return DbLimits(engine, Caps(day, month), b"test key", now or Now())


def test_parallel_questions_never_pass_the_cap_together(engine: Engine) -> None:
    guard = limits(engine)

    def one(n: int) -> str | None:
        try:
            return guard.reserve(f"ask-{n}", "acme/demo")
        except LimitError:
            return None

    with ThreadPoolExecutor(8) as pool:
        got = list(pool.map(one, range(60)))
    held = sum(RESERVE_USD[alias] for alias in got if alias)
    assert None in got
    assert {"asker", "cheap"} <= set(got)
    assert held <= 0.70 + 1e-9
    assert held > 0.70 - RESERVE_USD["cheap"]


def test_settling_frees_what_was_not_spent(engine: Engine) -> None:
    guard = limits(engine, day=0.40)
    assert guard.reserve("a", "acme/demo") == "asker"
    assert guard.reserve("b", "acme/demo") == "asker"
    assert guard.next_alias() == "cheap"  # 0.30 of 0.40 is held
    for ask_id in ("a", "b"):
        guard.settle(ask_id, cost_usd=0.01, model="m", status="grounded", seconds=9.5)
    assert guard.next_alias() == "asker"
    with Session(engine) as session:
        row = session.scalars(select(ApiSpend).where(ApiSpend.ask_id == "a")).one()
    assert (row.cost_usd, row.status, row.model, row.day) == (0.01, "grounded", "m", NOON.date())


def test_an_unfinished_question_stays_paid_for(engine: Engine) -> None:
    guard = limits(engine, day=0.16)
    assert guard.reserve("lost", "acme/demo") == "asker"
    with pytest.raises(LimitError, match="tomorrow"):
        guard.reserve("next", "acme/demo")


def test_a_new_day_opens_ask_but_the_month_keeps_counting(engine: Engine) -> None:
    now = Now()
    guard = limits(engine, day=0.16, month=0.29, now=now)
    guard.reserve("today", "acme/demo")
    now.at += timedelta(days=1)
    assert guard.next_alias() == "cheap"  # 0.14 left this month: too little for the better model
    guard.settle("today", cost_usd=0.28, model="m", status="grounded", seconds=1.0)
    with pytest.raises(LimitError) as caught:
        guard.next_alias()
    assert caught.value.reason == "month"
    now.at = datetime(2027, 1, 1, 0, 0, tzinfo=UTC)
    assert guard.next_alias() == "asker"


def test_a_visitor_gets_five_questions_a_minute_and_twenty_a_day(engine: Engine) -> None:
    now = Now()
    guard = limits(engine, now=now)
    for _ in range(5):
        guard.admit("ask", ADDRESS)
    with pytest.raises(LimitError, match="in a minute") as caught:
        guard.admit("ask", ADDRESS)
    assert (caught.value.reason, caught.value.retry_after) == ("rate", 30)
    guard.admit("ask", "203.0.113.8:1")  # somebody else
    guard.admit("mcp", ADDRESS)  # counted apart
    for _ in range(14):  # with the refused one, 20 so far today
        now.at += timedelta(minutes=1)
        guard.admit("ask", ADDRESS)
    now.at += timedelta(minutes=1)
    with pytest.raises(LimitError, match="tomorrow"):
        guard.admit("ask", ADDRESS)


def test_no_address_is_stored_and_old_rows_go(engine: Engine) -> None:
    now = Now()
    guard = limits(engine, now=now)
    guard.admit("ask", ADDRESS)
    with Session(engine) as session:
        rows = session.scalars(select(ApiRate)).all()
        assert len(rows) == 2
        assert all("203.0.113.7" not in f"{r.scope}{r.visitor}" for r in rows)
        old = {r.visitor for r in rows}
    now.at += timedelta(days=2)
    guard.admit("ask", ADDRESS)
    with Session(engine) as session:
        assert not old & set(session.scalars(select(ApiRate.visitor)))
