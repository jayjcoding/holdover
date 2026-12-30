from collections import Counter
from datetime import UTC, datetime, timedelta

from holdover import timeline

NOON = datetime(2027, 1, 1, 12, tzinfo=UTC)


def minutes(n):
    return timedelta(minutes=n)


def test_every_event_is_drawn_and_nothing_overflows():
    counts = Counter({(0, "arrived"): 1, (9, "held"): 2})
    counts.update({(5, kind): 30 for kind in timeline.KINDS})
    drawn = timeline.bars(counts, columns=10, tallest=120)
    assert [bar.kind for bar in drawn if bar.left == 0.5] == list(timeline.KINDS)
    assert {bar.left for bar in drawn} == {0, 0.5, 0.9}
    assert all(bar.bottom + bar.height <= 1.0001 for bar in drawn)


def test_same_scale_for_two_apps():
    one = timeline.bars(Counter({(1, "arrived"): 1}), 10, tallest=4)
    four = timeline.bars(Counter({(1, "arrived"): 4}), 10, tallest=4)
    assert (one[0].height, four[0].height) == (0.25, 1)
    assert timeline.bars(Counter(), 10, 4) == []


def test_window():
    def around(down, back=None):
        start, end = timeline.window(
            NOON, NOON - minutes(down), None if back is None else NOON - minutes(back)
        )
        return (NOON - start) / minutes(1), (NOON - end) / minutes(1)

    assert timeline.window(NOON) == (NOON - minutes(60), NOON)
    assert around(2) == (4, 0)  # still down: up to now
    assert around(400, 380) == (420, 360)  # 20 minutes last night
    assert around(400, 100) == (420, 80)  # a long one does not push everything else out
    assert around(5, 1) == (9, 0)  # never into the future
    assert around(0) == (1, 0)  # only just noticed
