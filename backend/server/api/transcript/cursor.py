"""Where a transcript stream's client is in the thread's events, and what to
send it.

The replay runs every event through the projection, but the client gets only
what comes after its position:

- Stored changes (``turn`` and ``item``) and ``custom`` events carry a position
  as their SSE id: the relayed event they came from and their index among its
  positioned records.
- Deltas have no id. They're sent from the first event past the position, and
  clients trim what they have by offset.
- On passing the position, the current records of turns in progress are sent
  once, text and tool call args so far included, which also covers a
  checkpoint the page read before its run's stream caught up.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from server.api.config import RESUMABLE_STREAM_TTL_SECONDS
from server.api.transcript.codec import Position, encode_position
from server.api.transcript.guard import Reset

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Mapping

    from server.api.grpc.ops.threads import StreamBounds
    from server.api.transcript.events import Event
    from server.api.transcript.projection import Emitted, Projection

# Past this much to catch up on, rereading the page is cheaper than the replay.
MAX_BACKLOG_EVENTS = 1_000
MAX_BACKLOG_BYTES = 8 * 1024 * 1024
# Core compares stream ids as signed 64-bit integers.
MAX_SEQ = 2**63 - 1

SSE = tuple[bytes, Any, bytes | None]


def key(stream_id: str) -> tuple[int, int]:
    ms, _, seq = stream_id.partition("-")
    return int(ms), int(seq or 0)


def _before(stream_id: str) -> str:
    """The last id before ``stream_id``, for a replay that includes it."""
    ms, seq = key(stream_id)
    if seq:
        return f"{ms}-{seq - 1}"
    # Core replays an id at millisecond 0 from the start.
    return f"{ms - 1}-{MAX_SEQ}" if ms else "0-0"


def _at_or_before(stream_id: str | None, mark: str | None) -> bool:
    return stream_id is not None and mark is not None and key(stream_id) <= key(mark)


def _may_have_missed_trimmed(read_at: int | None) -> bool:
    """Whether events since a read with no events may be trimmed. The buffer
    trims events older than its TTL; half the TTL absorbs skew between this
    server's clock and the buffer's."""
    if read_at is None:
        return True
    return time.time() * 1000 - read_at > RESUMABLE_STREAM_TTL_SECONDS * 500


def expired(position: Position, bounds: StreamBounds) -> bool:
    """Whether the buffer can't serve a position: older than its oldest event,
    or past its newest."""
    oldest, latest = bounds.oldest, bounds.latest
    if position.stream_id is None:
        if latest is None:
            return False
        return oldest is None or _may_have_missed_trimmed(position.read_at)
    if oldest is None:
        return position.stream_id != latest
    if latest is not None and key(position.stream_id) > key(latest):
        return True
    return key(position.stream_id) < key(oldest)


def _repeats(emitted: list[Emitted]) -> Iterator[SSE]:
    for name, payload, _ in emitted:
        yield (name.encode(), payload, None)


@dataclass
class Cursor:
    projection: Projection
    position: Position | None
    # The seed's position: its stream id and head.
    seeded_until: str | None
    head: str | None
    # The newest event when the client connected.
    latest: str | None
    # Whether the replay has passed the client's position.
    crossed: bool = False
    # Finished turns whose records were sent again.
    refreshed: set[str] = field(default_factory=set)
    backlog_events: int = 0
    backlog_bytes: int = 0

    def __post_init__(self) -> None:
        self.crossed = self.position is None or self.position.stream_id is None

    @property
    def _since(self) -> str | None:
        return self.position.stream_id if self.position is not None else None

    @property
    def _since_index(self) -> int:
        return self.position.index if self.position is not None else -1

    def replay_from(
        self,
        in_progress: Iterable[str],
        run_offsets: Mapping[str, str],
    ) -> str:
        """The id the replay starts after: the earliest of the seed's position,
        the first event of each run the seed has in progress, and the client's
        position.

        Each event it skips is one the client has and that comes before every
        run in progress, so the replay would pass over it without a record. A
        run in progress without an offset has no event at or before the seed's.
        """
        if self.seeded_until is None or (
            self.position is not None and self.position.stream_id is None
        ):
            return "-"
        starts = [self.seeded_until]
        starts.extend(_before(run_offsets[r]) for r in in_progress if r in run_offsets)
        if self._since is not None:
            starts.append(_before(self._since))
        return min(starts, key=key)

    def seen(self, event: Event) -> bool:
        """Whether the client has the event. Without a position, the client
        starts from the seed."""
        mark = self._since if self.position is not None else self.seeded_until
        return _at_or_before(event.stream_id, mark)

    def in_seed(self, event: Event) -> bool:
        return _at_or_before(event.stream_id, self.seeded_until)

    def open(self) -> Iterator[SSE]:
        """Turns in progress, for a client that starts from the seed."""
        if self.crossed:
            yield from _repeats(self.projection.active_records())

    def cross(self, event: Event) -> Iterator[SSE]:
        """On the first event past the client's position, turns in progress."""
        since = self._since
        if self.crossed or not (
            event.stream_id is None or (since is not None and key(event.stream_id) > key(since))
        ):
            return
        self.crossed = True
        yield from _repeats(self.projection.active_records())

    def refresh(self, event: Event, finished_turn: str | None) -> Iterator[SSE]:
        """A finished turn's records, once, when the client may lack them."""
        if (
            self.crossed
            and not self.seen(event)
            and finished_turn is not None
            and finished_turn not in self.refreshed
        ):
            # The seed holds this run's end, which the client may not have yet.
            self.refreshed.add(finished_turn)
            yield from _repeats(self.projection.turn_records(finished_turn))

    def stopped_in(self, event: Event) -> bool:
        """Whether the client stopped partway through an event's records."""
        return event.stream_id == self._since and self._since_index >= 0

    def has_all(self, event: Event) -> bool:
        """Whether the client has all of an event's records."""
        return self.seen(event) and not self.stopped_in(event)

    def resume_end(self, finished_turn: str) -> Iterator[SSE]:
        """A finished turn's records, for a client that stopped partway
        through its run's end."""
        self.refreshed.add(finished_turn)
        yield from _repeats(self.projection.turn_records(finished_turn))

    def send(self, event: Event, emitted: list[Emitted]) -> Iterator[SSE]:
        """What the client lacks of an event's records, with positions for the
        positioned ones. Raises ``Reset`` past the backlog limits."""
        stream_id = event.stream_id
        catching_up = (
            self.crossed
            and stream_id is not None
            and self.latest is not None
            and key(stream_id) <= key(self.latest)
        )
        index = 0
        for name, payload, positioned in emitted:
            sse_id = None
            if positioned and stream_id is not None:
                sse_id = encode_position(
                    Position(self.projection.thread_id, stream_id, index, self.head),
                )
                index += 1
            at_position = (
                not self.crossed
                and stream_id == self._since
                and positioned
                and self._since_index >= 0
                and index - 1 > self._since_index
            )
            if not (self.crossed or at_position):
                continue
            if catching_up:
                self.backlog_events += 1
                self.backlog_bytes += event.size
                if (
                    self.backlog_events > MAX_BACKLOG_EVENTS
                    or self.backlog_bytes > MAX_BACKLOG_BYTES
                ):
                    raise Reset("backlog")
            yield (name.encode(), payload, sse_id.encode() if sse_id else None)
