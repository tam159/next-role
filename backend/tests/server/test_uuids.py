"""The server's uuid7 helper against the installed `uuid-utils` signature.

`uuid-utils` 1.x renamed the timestamp keywords; no call site passes one today,
so only this test notices when the helper and the library disagree.
"""

from __future__ import annotations

from server.api.utils.uuids import uuid7


def test_uuid7_encodes_the_given_nanosecond_timestamp():
    generated = uuid7(1_798_200_000_123_456_789)

    assert generated.version == 7
    assert generated.int >> 80 == 1_798_200_000_123


def test_uuid7_defaults_to_the_current_time():
    first, second = uuid7(), uuid7()

    assert first.version == 7
    assert first < second
