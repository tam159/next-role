"""Unit tests for run-queue ticket scores (`server.core_server.queue`).

One ticket per thread lives in a Redis sorted set; the score encodes priority
and due time so a range scan per priority band yields due threads in order.
"""

from server.core_server.queue import BAND, FUTURE, LEAST_URGENT, MOST_URGENT, ticket_score

NOW = 1_800_000_000_000


def test_due_tickets_order_by_priority_then_fifo() -> None:
    urgent_late = ticket_score(-5, NOW - 1, NOW)
    normal_early = ticket_score(0, NOW - 10_000, NOW)
    normal_late = ticket_score(0, NOW - 1, NOW)
    lazy_early = ticket_score(5, NOW - 60_000, NOW)
    assert urgent_late < normal_early < normal_late < lazy_early


def test_due_ticket_stays_inside_its_priority_band() -> None:
    for level in range(MOST_URGENT, LEAST_URGENT + 1):
        score = ticket_score(level, NOW, NOW)
        assert level * BAND <= score < (level + 1) * BAND


def test_future_ticket_sorts_after_every_due_ticket() -> None:
    least_urgent_due = ticket_score(LEAST_URGENT, NOW, NOW)
    most_urgent_future = ticket_score(MOST_URGENT, NOW + 1, NOW)
    assert most_urgent_future > least_urgent_due
    assert most_urgent_future >= FUTURE


def test_future_ticket_round_trips_level_and_due_time() -> None:
    due = NOW + 5_000
    offset = ticket_score(3, due, NOW) - FUTURE
    assert offset % 64 - 32 == 3
    assert offset // 64 == due


def test_priority_is_clamped_to_the_supported_range() -> None:
    assert ticket_score(-99, NOW, NOW) == ticket_score(MOST_URGENT, NOW, NOW)
    assert ticket_score(99, NOW, NOW) == ticket_score(LEAST_URGENT, NOW, NOW)


def test_missing_priority_means_the_default_level() -> None:
    # A thread has no priority until a priority setting is written for it.
    no_priority: int = None  # type: ignore # noqa: PGH003
    assert ticket_score(no_priority, NOW, NOW) == ticket_score(0, NOW, NOW)
