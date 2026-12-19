"""Tests for the spaced-repetition store."""

import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from local_mcp.lib import learn, srs

T0 = datetime(2026, 11, 5, 12, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def learn_db(temp_dir, monkeypatch):
    # Env too: other tests purge local_mcp from sys.modules, so the tool may import a fresh copy
    monkeypatch.setenv("LEARN_DB", str(temp_dir / "learn.db"))
    monkeypatch.setattr(learn, "DB_PATH", temp_dir / "learn.db")
    return temp_dir / "learn.db"


def log(*entries, source="chat", now=T0):
    return learn.log("ja", list(entries), source=source, now=now)


def log_one(event=None, item="食べる", now=T0, source="chat", **fields):
    result = log({"item": item, **({"event": event} if event else {}), **fields}, source=source, now=now)
    assert not result["rejected"], result["rejected"]
    return result["items"][0]


def get(item="食べる"):
    return learn.items("ja", item=item, now=T0)["item"]


def test_log_creates_item_with_fields_and_schedules_it():
    item = log_one("good", reading="たべる", gloss="eat", keys=["eat"], kind="word")
    assert item["reading"] == "たべる"
    assert item["keys"] == ["eat"]
    assert item["stability"] == pytest.approx(2.31, abs=0.01)
    assert item["due"] == (T0 + timedelta(days=2)).isoformat()


def test_entry_without_event_only_edits_fields():
    log_one("good")
    item = log_one(gloss="to eat", note="ichidan")
    assert (item["gloss"], item["note"], item["reps"]) == ("to eat", "ichidan", 1)
    assert len(get()["events"]) == 1


def test_explicit_sources_overwrite_fields():
    log_one(gloss="eat", keys=["eat"])
    assert log_one(gloss="to eat", keys=["consume"])["keys"] == ["consume"]
    assert get()["gloss"] == "to eat"


def test_automatic_source_only_fills_empty_fields_and_unions_keys():
    log_one(gloss="eat", keys=["eat"])
    item = log_one("seen", source="lens", gloss="consume", note="from lens", keys=["eats", "eat"])
    assert (item["gloss"], item["note"]) == ("eat", "from lens")
    assert item["keys"] == ["eat", "eats"]


def test_automatic_reading_conflict_is_rejected_unapplied():
    log_one(item="方", reading="かた")
    result = log({"item": "方", "event": "asked", "reading": "ほう", "id": "e1"}, source="lens")
    assert result["rejected"] == [
        {"id": "e1", "item": "方", "error": "conflict", "field": "reading", "server": "かた"}
    ]
    assert get("方")["events"] == []


def test_bare_front_is_ambiguous_once_tagged_items_exist():
    log_one(item="方#かた")
    log_one(item="方#ほう")
    result = log({"item": "方", "event": "good"})
    assert result["rejected"][0]["error"] == "ambiguous"
    assert result["rejected"][0]["candidates"] == ["方#かた", "方#ほう"]
    assert log_one("good", item="方#ほう")["reps"] == 1


def test_event_ids_are_idempotent():
    log_one("good", id="e1")
    log_one("good", id="e1", now=T0 + timedelta(days=3))
    assert len(get()["events"]) == 1


def test_late_event_refolds_the_item():
    log_one("good", ts=(T0 + timedelta(days=2)).isoformat(), now=T0 + timedelta(days=3))
    item = log_one("asked", ts=T0.isoformat(), now=T0 + timedelta(days=3))
    expected = srs.fold([srs.Event("asked", T0), srs.Event("good", T0 + timedelta(days=2))])
    assert item["stability"] == pytest.approx(round(expected.stability, 2))
    assert item["lapses"] == expected.lapses


def test_future_ts_is_clamped_to_now():
    log_one("good", ts=(T0 + timedelta(days=5)).isoformat())
    assert get()["events"][0]["ts"] == T0.isoformat()


def test_ts_keeps_its_offset_for_the_day():
    tokyo = datetime(2026, 11, 5, 2, 0, tzinfo=timezone(timedelta(hours=9)))
    log_one("good", ts=tokyo.isoformat(), now=T0)
    assert get()["events"][0]["ts"] == tokyo.isoformat()


def test_unknown_event_is_rejected_others_applied():
    result = log({"item": "a", "event": "seen"}, {"item": "b", "event": "guessed"})
    assert [i["item"] for i in result["items"]] == ["a"]
    assert result["rejected"][0]["error"].startswith("unknown event")
    assert get("b") is None


def test_retire_and_restore_are_events():
    log_one("good")
    assert log_one("retire")["retired"]
    assert not log_one("restore")["retired"]


def test_due_view_puts_capped_first_then_lowest_retrievability_then_new():
    later = T0 + timedelta(days=200)
    log_one("good", item="strong", ts=T0.isoformat(), now=later)
    log_one("good", item="strong", ts=(T0 + timedelta(days=3)).isoformat(), now=later)
    log_one("good", item="weak", ts=T0.isoformat(), now=later)
    for d in range(120):
        log_one("recognized", item="capped", ts=(T0 + timedelta(days=d)).isoformat(), now=later)
    log_one(item="new", gloss="never reviewed")
    log_one("good", item="future", ts=(later - timedelta(hours=1)).isoformat(), now=later)
    log_one("good", item="retired")
    log_one("retire", item="retired")

    due = learn.items("ja", view="due", now=later)["items"]
    assert [i["item"] for i in due] == ["capped", "weak", "strong", "new"]
    assert due[0]["capped"]


def test_due_view_respects_limit():
    for n in range(3):
        log_one("good", item=str(n))
    assert len(learn.items("ja", limit=2, now=T0 + timedelta(days=30))["items"]) == 2


@pytest.mark.parametrize("gap, same_session", [
    (timedelta(minutes=29), True),
    (timedelta(minutes=31), False),
])
def test_recent_sessions_split_on_idle_gap(gap, same_session):
    log_one("seen", item="a")
    log_one("seen", item="b", now=T0 + gap)
    items = learn.items("ja", view="recent", now=T0 + gap)["items"]
    assert [i["item"] for i in items] == (["a", "b"] if same_session else ["b"])


def test_recent_sessions_are_per_source():
    log_one("seen", item="chat-word")
    log_one("seen", item="lens-word", source="lens", now=T0 + timedelta(hours=2))
    assert [i["item"] for i in learn.items("ja", view="recent")["items"]] == ["chat-word"]
    lens = learn.items("ja", view="recent", source="lens")["items"]
    assert [i["item"] for i in lens] == ["lens-word"]


def test_item_view_includes_recent_events_and_source():
    log_one("asked")
    log_one("good", source="cards", now=T0 + timedelta(days=1))
    events = get()["events"]
    assert [(e["event"], e["source"]) for e in events] == [("asked", "chat"), ("good", "cards")]


def test_all_view_and_deck_listing():
    log_one("good", item="a")
    learn.log("es", [{"item": "comer", "event": "good"}], now=T0)
    assert [i["item"] for i in learn.items("ja", view="all")["items"]] == ["a"]
    assert learn.items(now=T0)["decks"] == [
        {"deck": "es", "items": 1, "due": 0, "new": 0},
        {"deck": "ja", "items": 1, "due": 0, "new": 0},
    ]


def test_lens_introductions_are_capped_per_day():
    for n in range(learn.NEW_PER_DAY):
        log_one("seen", item=f"w{n}", source="lens")
    log_one("known", item="placement", source="lens")
    result = log({"item": "w-extra", "event": "seen", "id": "x"}, source="lens")
    assert result["rejected"] == [{"id": "x", "item": "w-extra", "error": "budget"}]
    assert log_one("seen", item="chat-extra")["item"] == "chat-extra"
    next_day = (T0 + timedelta(days=1)).isoformat()
    assert log_one("seen", item="w-extra", source="lens", ts=next_day, now=T0 + timedelta(days=1))


def test_sync_returns_items_changed_since_cursor():
    first = learn.sync("ja", "laptop", 0, [{"item": "a", "event": "good", "id": "1", "ts": T0.isoformat()}], now=T0)
    assert [i["item"] for i in first["items"]] == ["a"]
    log_one("good", item="b")
    second = learn.sync("ja", "laptop", first["cursor"], [], now=T0)
    assert [i["item"] for i in second["items"]] == ["b"]
    assert second["cursor"] > first["cursor"]
    assert learn.sync("ja", "laptop", second["cursor"], [], now=T0)["items"] == []


def test_sync_returns_unrounded_state():
    first = learn.sync("ja", "laptop", 0, [{"item": "a", "event": "recognized", "id": "1", "ts": T0.isoformat()}], now=T0)
    assert first["items"][0]["stability"] == srs.fold([srs.Event("recognized", T0)]).stability


def test_old_deck_name_is_an_alias():
    learn.log("japanese", [{"item": "a", "event": "good"}], now=T0)
    assert learn.items("japanese", item="a", now=T0)["item"]["item"] == "a"
    assert learn.items(now=T0)["decks"] == [{"deck": "ja", "items": 1, "due": 0, "new": 0}]


def test_batch_with_several_events_per_item_folds_them_all():
    item = log({"item": "a", "event": "good", "ts": T0.isoformat()},
               {"item": "a", "event": "asked", "ts": (T0 + timedelta(days=2)).isoformat()},
               now=T0 + timedelta(days=3))["items"][0]
    assert (item["reps"], item["lapses"]) == (1, 1)


def test_sync_events_default_to_lens_and_record_device():
    learn.sync("ja", "laptop", 0, [{"item": "a", "event": "seen", "id": "1", "ts": T0.isoformat()}], now=T0)
    assert get("a")["events"][0]["source"] == "lens"
    with learn.connect() as conn:
        assert conn.execute("SELECT device FROM events").fetchone()[0] == "laptop"


def test_sync_requires_event_id_and_ts():
    result = learn.sync("ja", "laptop", 0, [{"item": "a", "event": "seen"}], now=T0)
    assert result["rejected"][0]["error"] == "sync events need id and ts"


def test_sync_config_reports_budget():
    log_one("seen", item="a", source="lens")
    config = learn.sync("ja", "laptop", 0, [], now=T0)["config"]
    assert config["fsrs"] == srs.CONFIG
    assert (config["new_per_day"], config["new_today"], config["new_allowed"]) == (5, 1, 4)


def test_young_backlog_pauses_introductions():
    for n in range(learn.YOUNG_LIMIT + 1):
        log_one("asked", item=f"w{n}", ts=(T0 - timedelta(days=2)).isoformat())
    assert learn.sync("ja", "laptop", 0, [], now=T0)["config"]["new_allowed"] == 0


V1_SCHEMA = """
CREATE TABLE items (deck TEXT NOT NULL, front TEXT NOT NULL, reading TEXT, back TEXT, note TEXT,
    ease REAL NOT NULL, interval_days REAL NOT NULL, reps INTEGER NOT NULL, lapses INTEGER NOT NULL,
    due TEXT NOT NULL, retired INTEGER NOT NULL DEFAULT 0, last_seen TEXT, PRIMARY KEY (deck, front));
CREATE TABLE events (id INTEGER PRIMARY KEY, deck TEXT NOT NULL, front TEXT NOT NULL,
    event TEXT NOT NULL, ts TEXT NOT NULL, session INTEGER NOT NULL);
"""


def test_v1_database_is_migrated_and_replayed(learn_db):
    conn = sqlite3.connect(learn_db)
    conn.executescript(V1_SCHEMA)
    for front, back, retired in [("食べる", "eat", 0), ("飲む", "drink", 1), ("見る", None, 0)]:
        conn.execute(
            "INSERT INTO items VALUES ('japanese', ?, 'r', ?, NULL, 2.5, 1, 1, 0, '2026-11-06', ?, NULL)",
            (front, back, retired),
        )
    ts = T0.isoformat()
    conn.executemany(
        "INSERT INTO events (deck, front, event, ts, session) VALUES ('japanese', ?, ?, ?, 1)",
        [("食べる", "used", ts), ("食べる", "asked", ts), ("飲む", "used", ts), ("見る", "seen", ts)],
    )
    conn.commit()
    conn.close()

    eat, drink, see = get("食べる"), get("飲む"), get("見る")

    assert (eat["gloss"], eat["reading"]) == ("eat", "r")
    assert [e["event"] for e in eat["events"]] == ["used", "asked"]
    assert eat["stability"] == pytest.approx(0.21, abs=0.01)
    assert drink["retired"] and drink["reps"] == 1
    assert see["stability"] is None
    assert learn.items(now=T0)["decks"] == [{"deck": "ja", "items": 3, "due": 0, "new": 1}]
    assert list(learn_db.parent.glob("learn.db.v1-*"))


def test_learn_log_tool_returns_items(learn_db, monkeypatch):
    from local_mcp.tools import learn as tools

    # Other tests re-import local_mcp, so the tool's learn module may not be ours
    monkeypatch.setattr(tools.learn, "DB_PATH", learn_db)
    result = tools.learn_log(deck="ja", entries=[{"item": "食べる", "event": "asked"}])
    assert [i["item"] for i in result["items"]] == ["食べる"]
