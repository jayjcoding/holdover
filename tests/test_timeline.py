from datetime import UTC, datetime, timedelta

from holdover import timeline

START = datetime(2027, 1, 1, tzinfo=UTC)
END = START + timedelta(minutes=10)


def at(minutes):
    return START + timedelta(minutes=minutes)


def test_every_event_in_range_is_drawn_and_nothing_overflows():
    marks = [(at(0), "arrived"), (at(10), "held"), (at(11), "held")]
    marks += [(at(5), kind) for kind in timeline.KINDS for _ in range(30)]
    drawn = timeline.bars(marks, START, END, columns=10)
    assert [bar.kind for bar in drawn if bar.left == 0.5] == list(timeline.KINDS)
    assert {bar.left for bar in drawn} == {0, 0.5, 0.9}
    assert all(bar.bottom + bar.height <= 1.0001 for bar in drawn)


def test_same_scale_for_two_apps():
    one = timeline.bars([(at(1), "arrived")], START, END, 10, tallest=4)
    four = timeline.bars([(at(1), "arrived")] * 4, START, END, 10, tallest=4)
    assert (one[0].height, four[0].height) == (0.25, 1)


def test_kinds():
    assert timeline.kind_of(at(0), at(0.5), False) == "arrived"
    assert timeline.kind_of(at(0), at(5), False) == "late"
    assert timeline.kind_of(at(0), None, False) == "held"
    assert timeline.kind_of(at(0), None, True) == "gave_up"


def test_empty():
    assert timeline.bars([], START, END, 10) == []
