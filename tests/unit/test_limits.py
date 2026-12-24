"""Spec m7-ui-deploy G2: the rules of the spending cap and what a visitor is."""

from datetime import UTC, date, datetime

import pytest

from evidence_warden.guard.limits import (
    MAX_COST_USD,
    RATES,
    RESERVE_USD,
    Caps,
    LimitError,
    choose_alias,
    network_of,
    visitor_hash,
)

CAPS = Caps(day_usd=0.70, month_usd=21.0)
NOON = datetime(2026, 12, 24, 12, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("day", "month", "alias"),
    [
        (0.0, 0.0, "asker"),
        (0.349, 5.0, "asker"),
        (0.35, 5.0, "cheap"),
        (0.68, 5.0, "cheap"),
        (0.0, 20.9, "cheap"),  # no room for the better model's reservation this month
    ],
)
def test_the_better_model_answers_until_half_of_the_day_is_spent(
    day: float, month: float, alias: str
) -> None:
    assert choose_alias(day, month, CAPS, NOON) == alias


def test_ask_closes_for_the_day_and_opens_at_midnight_utc() -> None:
    with pytest.raises(LimitError, match="tomorrow") as caught:
        choose_alias(0.69, 5.0, CAPS, NOON)
    assert (caught.value.reason, caught.value.retry_after) == ("day", 12 * 3600)


def test_ask_closes_for_the_month_whatever_the_day_has_left() -> None:
    with pytest.raises(LimitError, match="first of next month") as caught:
        choose_alias(0.0, 20.99, CAPS, NOON)
    assert caught.value.reason == "month"
    assert caught.value.retry_after == int(
        (datetime(2027, 1, 1, tzinfo=UTC) - NOON).total_seconds()
    )


def test_a_small_cap_never_reserves_more_than_it_has() -> None:
    """The live test of the cap sets the day to a few cents (G12)."""
    small = Caps(day_usd=0.05, month_usd=21.0)
    assert choose_alias(0.0, 0.0, small, NOON) == "cheap"
    with pytest.raises(LimitError):
        choose_alias(0.04, 0.04, small, NOON)


def test_a_cap_of_zero_closes_ask() -> None:
    """The off switch of docs/deploy.md."""
    with pytest.raises(LimitError):
        choose_alias(0.0, 0.0, Caps(day_usd=0.0, month_usd=21.0), NOON)


def test_a_question_must_stop_before_its_reservation_is_used_up() -> None:
    assert RESERVE_USD.keys() == MAX_COST_USD.keys()
    assert all(MAX_COST_USD[alias] < RESERVE_USD[alias] for alias in RESERVE_USD)
    assert all(seconds <= 86_400 for windows in RATES.values() for seconds, _ in windows)


@pytest.mark.parametrize(
    ("viewer", "network"),
    [
        ("203.0.113.7:46532", "203.0.113.7"),
        ("203.0.113.7", "203.0.113.7"),
        ("2001:db8:1:2:aaaa:bbbb:cccc:dddd:46532", "2001:db8:1:2::/64"),
        ("[2001:db8:1:2::5]:443", "2001:db8:1:2::/64"),
        ("::ffff:203.0.113.7:80", "203.0.113.7"),
        ("", "unknown"),
        (None, "unknown"),
        ("not an address", "unknown"),
    ],
)
def test_a_visitor_is_an_ipv4_address_or_an_ipv6_network(viewer: str | None, network: str) -> None:
    assert network_of(viewer) == network


def test_the_hash_hides_the_address_and_changes_with_the_day_and_the_key() -> None:
    today, tomorrow = date(2026, 12, 24), date(2026, 12, 25)
    one = visitor_hash("203.0.113.7:1", b"key", today)
    assert one == visitor_hash("203.0.113.7:2", b"key", today)
    assert len(one) == 32
    assert "203" not in one or "203.0.113.7" not in one
    others = {
        visitor_hash("203.0.113.8:1", b"key", today),
        visitor_hash("203.0.113.7:1", b"key", tomorrow),
        visitor_hash("203.0.113.7:1", b"other", today),
    }
    assert len(others | {one}) == 4
