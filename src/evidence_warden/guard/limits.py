"""The live site's spending cap and per-visitor limits (spec: docs/specs/m7-ui-deploy.md, scope 3).

Before a question, its highest plausible cost is reserved under a lock; the real cost replaces the
reservation afterwards. Reservations count as spent, so questions that run at the same time can't
pass the cap together, and one that never finishes stays paid for.

A visitor is a keyed hash of the address and the day. The address itself is never stored.
"""

import hashlib
import hmac
import ipaddress
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

from sqlalchemy import Engine, delete, func, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from evidence_warden.db.models import ApiRate, ApiSpend

BEST = "asker"
THRIFTY = "cheap"
BEST_SHARE = 0.5
"""Up to this share of the day's cap the better model answers."""

RESERVE_USD = {BEST: 0.15, THRIFTY: 0.02}
"""What a question holds while it runs. The most a question cost in M5 and M6 was $0.067."""
MAX_COST_USD = {BEST: 0.10, THRIFTY: 0.015}
"""A question that has cost this much must answer with its next model call."""

RATES: dict[str, tuple[tuple[int, int], ...]] = {
    "ask": ((60, 5), (86_400, 20)),
    "mcp": ((60, 60), (86_400, 1_000)),
}
"""Scope → (window in seconds, requests allowed in it)."""

_ROUNDING = 1e-9
"""Sums of floats: 0.68 + 0.02 is a little more than 0.70."""

_LOCK = 7_201
"""Advisory lock: one reservation is decided at a time."""


class LimitError(Exception):
    """A limit is reached; nothing was called. `message` is written for the visitor."""

    def __init__(self, reason: str, message: str, retry_after: int) -> None:
        super().__init__(message)
        self.reason = reason
        """rate, day or month."""
        self.message = message
        self.retry_after = max(1, retry_after)


@dataclass(frozen=True)
class Caps:
    day_usd: float
    month_usd: float


def _midnight(day: date) -> datetime:
    return datetime(day.year, day.month, day.day, tzinfo=UTC)


def _next_month(now: datetime) -> datetime:
    return _midnight((now.date().replace(day=1) + timedelta(days=32)).replace(day=1))


def choose_alias(day_spent: float, month_spent: float, caps: Caps, now: datetime) -> str:
    """The model that answers the next question; raises LimitError when no money is left."""
    alias = BEST if day_spent < caps.day_usd * BEST_SHARE else THRIFTY
    if (
        alias == BEST
        and min(caps.day_usd - day_spent, caps.month_usd - month_spent) < (RESERVE_USD[BEST])
    ):
        alias = THRIFTY
    if month_spent + RESERVE_USD[alias] > caps.month_usd + _ROUNDING:
        raise LimitError(
            "month",
            "This month's budget for answers is used up. The documentation stays open, and "
            "questions come back on the first of next month.",
            int((_next_month(now) - now).total_seconds()),
        )
    if day_spent + RESERVE_USD[alias] > caps.day_usd + _ROUNDING:
        raise LimitError(
            "day",
            "Today's budget for answers is used up. The documentation stays open, and questions "
            "come back tomorrow (00:00 UTC).",
            int((_midnight(now.date() + timedelta(days=1)) - now).total_seconds()),
        )
    return alias


def network_of(viewer: str | None) -> str:
    """The network behind CloudFront's `ip:port`: an IPv4 address, or the /64 of an IPv6 one,
    because one IPv6 visitor has billions of addresses. Everything unreadable shares one entry."""
    raw = (viewer or "").strip()
    for candidate in (raw.rpartition(":")[0].strip("[]"), raw.strip("[]")):
        try:
            address = ipaddress.ip_address(candidate)
        except ValueError:
            continue
        if isinstance(address, ipaddress.IPv6Address):
            if address.ipv4_mapped:
                return str(address.ipv4_mapped)
            return str(ipaddress.ip_network((address, 64), strict=False))
        return str(address)
    return "unknown"


def visitor_hash(viewer: str | None, key: bytes, day: date) -> str:
    message = f"{day.isoformat()}|{network_of(viewer)}".encode()
    return hmac.new(key, message, hashlib.sha256).hexdigest()[:32]


def _utc_now() -> datetime:
    return datetime.now(UTC)


class DbLimits:
    """The limits in Postgres, shared by every running copy of the API."""

    def __init__(
        self, engine: Engine, caps: Caps, key: bytes, now: Callable[[], datetime] = _utc_now
    ) -> None:
        if not key:
            raise ValueError("the visitor hash needs a secret key")
        self.engine = engine
        self.caps = caps
        self.key = key
        self.now = now

    # -- visitors ---------------------------------------------------------------------------------

    def admit(self, scope: str, viewer: str | None) -> None:
        """Count one request of this visitor; raises LimitError past a limit."""
        now = self.now()
        visitor = visitor_hash(viewer, self.key, now.date())
        with Session(self.engine) as session, session.begin():
            session.execute(
                delete(ApiRate).where(ApiRate.window_start < now - timedelta(days=1, minutes=1))
            )
            counts = []
            for seconds, allowed in RATES[scope]:
                start = datetime.fromtimestamp(now.timestamp() // seconds * seconds, UTC)
                row = insert(ApiRate).values(
                    scope=f"{scope}/{seconds}", visitor=visitor, window_start=start, count=1
                )
                count = session.scalar(
                    row.on_conflict_do_update(
                        index_elements=["scope", "visitor", "window_start"],
                        set_={"count": ApiRate.count + 1},
                    ).returning(ApiRate.count)
                )
                counts.append((int(count or 0), allowed, start + timedelta(seconds=seconds)))
        for count, allowed, end in reversed(counts):
            if count > allowed:
                wait = int((end - now).total_seconds())
                when = "in a minute" if wait <= 60 else "tomorrow (00:00 UTC)"
                raise LimitError(
                    "rate", f"That's more requests than one visitor gets. Try again {when}.", wait
                )

    # -- money ------------------------------------------------------------------------------------

    def _spent(self, session: Session, now: datetime) -> tuple[float, float]:
        cost = func.coalesce(ApiSpend.cost_usd, ApiSpend.reserved_usd)
        today = now.date()
        day, month = session.execute(
            select(
                func.coalesce(func.sum(cost).filter(ApiSpend.day == today), 0.0),
                func.coalesce(func.sum(cost), 0.0),
            ).where(ApiSpend.day >= today.replace(day=1), ApiSpend.day <= today)
        ).one()
        return float(day), float(month)

    def next_alias(self) -> str:
        """The model that would answer now; raises LimitError when Ask is closed."""
        now = self.now()
        with Session(self.engine) as session:
            return choose_alias(*self._spent(session, now), self.caps, now)

    def reserve(self, ask_id: str, repo: str) -> str:
        """Hold money for one question and name the model that answers it, or raise LimitError."""
        now = self.now()
        with Session(self.engine) as session, session.begin():
            session.execute(text(f"SELECT pg_advisory_xact_lock({_LOCK})"))
            alias = choose_alias(*self._spent(session, now), self.caps, now)
            session.add(
                ApiSpend(
                    ask_id=ask_id,
                    day=now.date(),
                    repo=repo,
                    alias=alias,
                    reserved_usd=RESERVE_USD[alias],
                    status="open",
                )
            )
        return alias

    def settle(
        self, ask_id: str, *, cost_usd: float, model: str | None, status: str, seconds: float
    ) -> None:
        """Replace the reservation by what the question really cost."""
        with Session(self.engine) as session, session.begin():
            session.execute(
                update(ApiSpend)
                .where(ApiSpend.ask_id == ask_id)
                .values(cost_usd=cost_usd, model=model, status=status, seconds=seconds)
            )
