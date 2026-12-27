from datetime import UTC, datetime, timedelta

from holdover import health
from holdover.health import Health

NOW = datetime(2027, 1, 1, 2, 10, tzinfo=UTC)
SLOTS = 5


def fail(state, *event_ids, at=NOW):
    for event_id in event_ids:
        state = health.failed(state, at, event_id, SLOTS)
    return state


def test_down_after_five_failures_from_three_events():
    assert not fail(Health(), 1, 2, 3, 1).is_down
    assert fail(Health(), 1, 2, 3, 1, 2).is_down


def test_one_or_two_bad_events_never_take_an_app_down():
    assert not fail(Health(), *[1, 2] * 50).is_down


def test_any_answer_starts_the_count_again():
    state = health.answered(fail(Health(), 1, 2, 3, 4), SLOTS)
    assert not fail(state, 1, 2, 3, 4).is_down


def test_down_since_is_the_first_failure_not_the_last():
    state = fail(Health(), 1, 2, 3, 4)
    state = fail(state, 5, at=NOW + timedelta(minutes=2))
    assert state.down_since == NOW


def test_checks_get_further_apart():
    down = fail(Health(), 1, 2, 3, 4, 5)
    assert down.next_check_at == NOW + timedelta(seconds=30)
    for minutes, wait in [(5, 30), (20, 60), (300, 300)]:
        later = NOW + timedelta(minutes=minutes)
        assert health.check_failed(down, later).next_check_at == later + timedelta(seconds=wait)


def test_late_failures_do_not_move_the_next_check():
    down = fail(Health(), 1, 2, 3, 4, 5)
    assert fail(down, 6, at=NOW + timedelta(seconds=20)) == down


def test_a_check_that_fails_after_the_app_came_back_does_not_undo_it():
    back = Health(slots_now=1)
    assert health.check_failed(back, NOW) == back


def test_eases_back_in_and_backs_off_if_it_struggles():
    state, seen = fail(Health(), 1, 2, 3, 4, 5), []
    for _ in range(5):
        state = health.answered(state, SLOTS)
        seen.append(state.slots_now)
    assert seen == [1, 2, 3, 4, None]
    assert fail(Health(slots_now=4), 1).slots_now == 2
    assert fail(Health(slots_now=1), 1).slots_now == 1
    assert fail(Health(), 1).slots_now is None


def test_asked_to_wait_is_not_down_and_is_capped():
    state = health.asked_to_wait(Health(), NOW, timedelta(days=3), SLOTS)
    assert not state.is_down
    assert state.hold_until == NOW + timedelta(hours=1)
    assert state.slots_now == 2
    shorter = health.asked_to_wait(state, NOW, timedelta(seconds=1), SLOTS)
    assert shorter.hold_until == state.hold_until
