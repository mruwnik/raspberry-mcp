"""The FSRS fold. tests/srs_vectors.json is the contract the extension's fold also runs.

Vector events are in arrival order; same-instant events must keep it.
"""

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from local_mcp.lib import srs
from local_mcp.lib.srs import Event, fold

T0 = datetime(2026, 11, 5, 12, 0, tzinfo=timezone.utc)
VECTORS = Path(__file__).with_name("srs_vectors.json")
S_AGAIN, S_GOOD, S_EASY = 0.212, 2.3065, 8.2956
D_GOOD = 2.1181


def days(*events_by_day):
    """Events on consecutive days: days(["good"], ["recognized", "asked"])."""
    return [
        Event(event, T0 + timedelta(days=d, minutes=m))
        for d, names in enumerate(events_by_day)
        for m, event in enumerate(names)
    ]


def test_good_on_new_item():
    state = fold(days(["good"]))
    assert state.stability == pytest.approx(S_GOOD)
    assert state.difficulty == pytest.approx(D_GOOD, abs=1e-3)
    assert state.due == T0 + timedelta(days=2)
    assert (state.reps, state.lapses, state.confirmed) == (1, 0, True)


@pytest.mark.parametrize("event", ["asked", "misused", "again"])
def test_first_fail_is_a_lookup(event):
    state = fold(days([event]))
    assert state.stability == pytest.approx(S_AGAIN)
    assert state.difficulty == pytest.approx(D_GOOD, abs=1e-3)
    assert (state.lapses, state.confirmed) == (0, False)


def test_fail_after_a_seen_only_day_is_still_a_lookup():
    assert fold(days(["seen"], ["asked"])).lapses == 0


def test_first_weak_pass_blends_from_again_towards_good():
    state = fold(days(["recognized"]))
    assert state.stability == pytest.approx(S_AGAIN + srs.ALPHA * (S_GOOD - S_AGAIN))
    assert state.difficulty == pytest.approx(D_GOOD, abs=1e-3)
    assert (state.reps, state.confirmed) == (1, False)


def test_any_fail_makes_the_day_again():
    passed = fold(days(["good"], ["recognized", "good", "asked"]))
    assert (passed.lapses, passed.confirmed) == (1, False)
    assert passed.due - passed.last_review == timedelta(days=1)


def test_first_explicit_grade_decides_the_day():
    assert fold(days(["hard", "easy"])) == fold(days(["hard"]))


@pytest.mark.parametrize("event, stability", [("used", S_GOOD), ("known", S_EASY)])
def test_used_is_good_and_known_is_easy(event, stability):
    assert fold(days([event])).stability == pytest.approx(stability)


def test_weak_pass_moves_part_way_to_good():
    base = fold(days(["good"], [], []))
    good = fold(days(["good"], [], ["good"]))
    weak = fold(days(["good"], [], ["recognized"]))
    assert weak.stability == pytest.approx(
        base.stability + srs.ALPHA * (good.stability - base.stability)
    )
    assert weak.difficulty == base.difficulty
    assert weak.confirmed


def test_weak_passes_alone_are_capped():
    state = fold(days(*[["recognized"]] * 120))
    assert state.stability == pytest.approx(srs.WEAK_CAP_DAYS)
    assert state.capped


def test_explicit_pass_lifts_the_cap():
    state = fold(days(*[["recognized"]] * 120, ["good"], *[["recognized"]] * 30))
    assert not state.capped
    assert state.stability > srs.WEAK_CAP_DAYS


def test_seen_alone_schedules_nothing():
    assert fold(days(["seen"], ["seen"])).stability is None


@pytest.mark.parametrize("names, retired", [
    (["retire"], True), (["retire", "restore"], False), (["restore", "retire"], True),
])
def test_retire_flag_last_wins(names, retired):
    state = fold(days(["good", *names]))
    assert state.retired is retired
    assert state.stability == pytest.approx(S_GOOD)


def test_day_rolls_over_at_4am_in_the_events_own_offset():
    tokyo = timezone(timedelta(hours=9))
    late = datetime(2026, 1, 1, 23, 0, tzinfo=tokyo)
    events = [Event("good", late), Event("asked", late + timedelta(hours=4, minutes=30))]
    assert srs.local_day(late) == srs.local_day(late + timedelta(hours=4, minutes=59))
    assert srs.local_day(late) != srs.local_day(late + timedelta(hours=5))
    assert fold(events).lapses == 0


def test_event_order_is_ts_then_arrival():
    events = days(["good"], ["asked"])
    assert fold(reversed(events)) == fold(events)
    same = [Event("retire", T0), Event("restore", T0)]
    assert not fold(same).retired
    assert fold(reversed(same)).retired


def test_retrievability_falls_over_time():
    state = fold(days(["good"]))
    assert srs.retrievability(state, state.last_review) == pytest.approx(1)
    assert srs.retrievability(state, state.due) == pytest.approx(0.9, abs=0.02)
    assert srs.retrievability(fold([]), T0) is None


@pytest.mark.parametrize("case", json.loads(VECTORS.read_text()), ids=lambda c: c["name"])
def test_shared_vectors(case):
    events = [Event(e["event"], datetime.fromisoformat(e["ts"])) for e in case["events"]]
    assert srs.state_dict(fold(events)) == pytest.approx(case["expect"])
