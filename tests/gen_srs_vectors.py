"""Regenerate tests/srs_vectors.json: python tests/gen_srs_vectors.py > tests/srs_vectors.json"""
import json, sys
from datetime import datetime, timedelta, timezone
from local_mcp.lib.srs import Event, fold, state_dict

T0 = datetime(2026, 11, 5, 12, 0, tzinfo=timezone(timedelta(hours=1)))
def seq(*days, gap=1, start=T0):
    return [(name, start + timedelta(days=d * gap, minutes=m)) for d, names in enumerate(days) for m, name in enumerate(names)]

def at(offset_h, *pairs):
    tz = timezone(timedelta(hours=offset_h))
    return [(n, datetime.fromisoformat(t).replace(tzinfo=tz)) for n, t in pairs]

cases = {
    "good_on_new": seq(["good"]),
    "used_on_new": seq(["used"]),
    "known_on_new": seq(["known"]),
    "hard_then_easy_same_day": seq(["hard", "easy"]),
    "first_hover_is_lookup": seq(["asked"]),
    "recognized_then_hover_same_first_day_is_lookup": seq(["recognized", "asked"]),
    "seen_then_hover_next_day_is_lookup": seq(["seen"], ["asked"]),
    "first_recognized_blends": seq(["recognized"]),
    "weak_after_good": seq(["good"], [], ["recognized"]),
    "lapse_after_good": seq(["good"], [], ["recognized", "good", "asked"]),
    "relearn_after_lapse": seq(["good"], ["again"], ["good"], [], [], ["good"]),
    "weak_only_reaches_cap": seq(*[["recognized"]] * 120),
    "explicit_lifts_cap": seq(*[["recognized"]] * 120, ["good"], *[["recognized"]] * 30),
    "lapse_reimposes_cap": seq(*[["good"]] * 8, ["asked"], *[["recognized"]] * 120, gap=3),
    "overdue_good": seq(["good"], ["good"], gap=40),
    "seen_only": seq(["seen"], ["seen"]),
    "retire_restore_retire": seq(["good", "retire", "restore", "retire"]),
    "flags_only": seq(["retire"]),
    "same_instant_keeps_arrival_order": [("good", T0), ("retire", T0), ("restore", T0), ("asked", T0)],
    "rollover_4am_own_offset": at(9, ("good", "2026-01-01T23:00:00"), ("asked", "2026-01-02T03:59:00"), ("asked", "2026-01-02T04:00:00")),
    "mixed_offsets": at(9, ("good", "2026-01-01T10:00:00")) + at(-5, ("recognized", "2026-01-03T22:00:00")) + at(1, ("hard", "2026-01-10T07:00:00")),
    "good_after_9_hours_across_rollover": at(1, ("good", "2026-01-01T23:00:00"), ("good", "2026-01-02T08:00:00")),
    "recognized_after_9_hours_across_rollover": at(1, ("good", "2026-01-01T23:00:00"), ("recognized", "2026-01-02T08:00:00")),
    "again_after_9_hours_across_rollover": at(1, ("good", "2026-01-01T23:00:00"), ("again", "2026-01-02T08:00:00")),
    "elapsed_days_floor_36_hours": at(1, ("good", "2026-01-01T10:00:00"), ("good", "2026-01-02T22:00:00")),
    "card_grades": seq(["again"], ["hard"], ["good"], ["easy"], [], [], ["easy"]),
}
out = []
for name, pairs in cases.items():
    events = [{"event": n, "ts": t.isoformat()} for n, t in pairs]
    state = fold(Event(e["event"], datetime.fromisoformat(e["ts"])) for e in events)
    out.append({"name": name, "events": events, "expect": state_dict(state)})
json.dump(out, sys.stdout, ensure_ascii=False, indent=1)
