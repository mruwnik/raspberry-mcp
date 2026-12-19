"""FSRS-6 scheduling as a pure fold over one item's events.

The Language Lens extension runs the same fold (ts-fsrs) offline; tests/srs_vectors.json
pins the two together, so change both or neither.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from fsrs import Card, Rating, Scheduler, State as CardState

# Weak passes: a word seen in an English sentence that gives its meaning away is weak
# evidence, so it moves stability only part way and can't mature an item on its own.
ALPHA = 0.15
WEAK_CAP_DAYS = 30.0
ROLLOVER = timedelta(hours=4)

# One verdict per day, so minute-scale learning steps and fuzz would only desync clients.
SCHEDULER = Scheduler(learning_steps=(), relearning_steps=(), enable_fuzzing=False)

FAIL = {"asked", "misused", "again"}
GRADE = {
    "used": Rating.Good,
    "hard": Rating.Hard,
    "good": Rating.Good,
    "easy": Rating.Easy,
    "known": Rating.Easy,
}
WEAK = {"recognized"}
FLAGS = {"retire": True, "restore": False}
EVENTS = ("seen", *sorted(FAIL), *GRADE, *WEAK, *FLAGS)

CONFIG = {
    "algorithm": "FSRS-6",
    "weights": list(SCHEDULER.parameters),
    "desired_retention": SCHEDULER.desired_retention,
    "maximum_interval": SCHEDULER.maximum_interval,
    "learning_steps": [],
    "relearning_steps": [],
    "fuzz": False,
    "weak_alpha": ALPHA,
    "weak_cap_days": WEAK_CAP_DAYS,
    "day_rollover_hours": ROLLOVER.total_seconds() / 3600,
}


@dataclass(frozen=True)
class Event:
    event: str
    ts: datetime


@dataclass(frozen=True)
class State:
    stability: float | None = None
    difficulty: float | None = None
    last_review: datetime | None = None
    due: datetime | None = None
    reps: int = 0
    lapses: int = 0
    confirmed: bool = False
    retired: bool = False

    @property
    def capped(self) -> bool:
        return not self.confirmed and (self.stability or 0) >= WEAK_CAP_DAYS


def new_card() -> Card:
    # Without an explicit id, Card() sleeps 1ms to make a unique timestamp id.
    return Card(card_id=0)


def local_day(ts: datetime) -> str:
    """The learner's day, in the event's own offset."""
    return (ts - ROLLOVER).date().isoformat()


def review(card: Card, rating: Rating, at: datetime) -> Card:
    return SCHEDULER.review_card(card, rating, at.astimezone(timezone.utc))[0]


def reviewed_card(stability: float, difficulty: float, at: datetime) -> Card:
    return Card(
        card_id=0,
        state=CardState.Review,
        stability=stability,
        difficulty=difficulty,
        last_review=at.astimezone(timezone.utc),
        due=at.astimezone(timezone.utc) + timedelta(days=SCHEDULER._next_interval(stability=stability)),
    )


def as_card(state: State) -> Card:
    return Card(
        card_id=0,
        state=CardState.Review,
        stability=state.stability,
        difficulty=state.difficulty,
        last_review=state.last_review,
        due=state.due,
    )


def weak_pass(card: Card | None, confirmed: bool, at: datetime) -> Card:
    if card is None:
        start, good = review(new_card(), Rating.Again, at), review(new_card(), Rating.Good, at)
    else:
        start, good = card, review(card, Rating.Good, at)
    stability = start.stability + ALPHA * (good.stability - start.stability)
    if not confirmed:
        stability = min(stability, WEAK_CAP_DAYS)
    difficulty = good.difficulty if card is None else card.difficulty
    return reviewed_card(stability, difficulty, at)


def lookup(at: datetime) -> Card:
    """A first-ever fail is learning what the word means, not forgetting it."""
    again, good = review(new_card(), Rating.Again, at), review(new_card(), Rating.Good, at)
    return reviewed_card(again.stability, good.difficulty, at)


def fold(events: Iterable[Event]) -> State:
    # Stable: same-instant events keep arrival order (one chat turn shares a timestamp).
    ordered = sorted(events, key=lambda e: e.ts)
    retired = False
    by_day: dict[str, list[Event]] = {}
    for e in ordered:
        if e.event in FLAGS:
            retired = FLAGS[e.event]
        else:
            by_day.setdefault(local_day(e.ts), []).append(e)

    card: Card | None = None
    reps = lapses = 0
    confirmed = False
    for day_events in by_day.values():
        fails = [e for e in day_events if e.event in FAIL]
        grades = [e for e in day_events if e.event in GRADE]
        weak = [e for e in day_events if e.event in WEAK]
        if fails:
            at = fails[0].ts
            if card is None:
                card = lookup(at)
            else:
                card = review(card, Rating.Again, at)
                lapses += 1
            confirmed = False
        elif grades:
            card = review(card or new_card(), GRADE[grades[0].event], grades[0].ts)
            confirmed = True
            reps += 1
        elif weak:
            card = weak_pass(card, confirmed, weak[0].ts)
            reps += 1

    if card is None:
        return State(retired=retired)
    return State(
        stability=card.stability,
        difficulty=card.difficulty,
        last_review=card.last_review,
        due=card.due,
        reps=reps,
        lapses=lapses,
        confirmed=confirmed,
        retired=retired,
    )


def retrievability(state: State, now: datetime) -> float | None:
    if state.stability is None:
        return None
    return SCHEDULER.get_card_retrievability(as_card(state), now.astimezone(timezone.utc))


def state_dict(state: State) -> dict:
    return {
        "stability": state.stability,
        "difficulty": state.difficulty,
        "last_review": state.last_review and state.last_review.isoformat(),
        "due": state.due and state.due.isoformat(),
        "reps": state.reps,
        "lapses": state.lapses,
        "confirmed": state.confirmed,
        "retired": state.retired,
        "capped": state.capped,
    }
