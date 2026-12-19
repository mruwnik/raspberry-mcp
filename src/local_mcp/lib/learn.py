"""Spaced-repetition store shared by chat, the flashcard page and the Language Lens extension.

Items are scheduled by FSRS (see srs.py): an item's state is a fold over its events, refolded
whenever one arrives, so late or offline events land where they belong.
"""

import json
import shutil
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Literal

from typing_extensions import NotRequired, TypedDict

from local_mcp.lib import srs
from local_mcp.settings import LEARN_DB_PATH

DB_PATH = LEARN_DB_PATH
SCHEMA_VERSION = 2

FIELDS = ("reading", "gloss", "note", "keys", "kind", "level")
# Machine-generated entries mustn't clobber what a person or Claude curated.
AUTOMATIC_SOURCES = {"lens"}
SESSION_GAP = timedelta(minutes=30)
NEW_PER_DAY = 5
# Introductions pause while this many young items are in active rotation.
YOUNG_LIMIT = 40
YOUNG_STABILITY = 7.0
YOUNG_WINDOW = timedelta(days=7)
ITEM_EVENTS = 20
# Old deck names, so a conversation still saying "japanese" doesn't start a second deck.
DECK_ALIASES = {"japanese": "ja"}

View = Literal["due", "recent", "all"]

SCHEMA = """
CREATE TABLE items (
    deck TEXT NOT NULL,
    item TEXT NOT NULL,
    kind TEXT,
    level INTEGER,
    reading TEXT,
    gloss TEXT,
    note TEXT,
    keys TEXT NOT NULL DEFAULT '[]',
    stability REAL,
    difficulty REAL,
    last_review TEXT,
    due TEXT,
    reps INTEGER NOT NULL DEFAULT 0,
    lapses INTEGER NOT NULL DEFAULT 0,
    confirmed INTEGER NOT NULL DEFAULT 0,
    retired INTEGER NOT NULL DEFAULT 0,
    created_day TEXT NOT NULL,
    introduced INTEGER NOT NULL DEFAULT 1,
    seq INTEGER NOT NULL,
    PRIMARY KEY (deck, item)
);
CREATE INDEX items_seq ON items (deck, seq);
CREATE TABLE events (
    id TEXT PRIMARY KEY,
    deck TEXT NOT NULL,
    item TEXT NOT NULL,
    event TEXT NOT NULL,
    ts TEXT NOT NULL,
    ts_utc TEXT NOT NULL,
    source TEXT NOT NULL,
    device TEXT,
    session INTEGER NOT NULL,
    received TEXT NOT NULL,
    seq INTEGER NOT NULL
);
CREATE INDEX events_item ON events (deck, item, ts_utc);
CREATE INDEX events_source ON events (source, seq);
CREATE TABLE counter (seq INTEGER NOT NULL);
INSERT INTO counter VALUES (0);
"""


class Entry(TypedDict):
    item: str
    event: NotRequired[str]
    reading: NotRequired[str]
    gloss: NotRequired[str]
    note: NotRequired[str]
    keys: NotRequired[list[str]]
    kind: NotRequired[str]
    level: NotRequired[int]
    ts: NotRequired[str]
    id: NotRequired[str]


class Rejected(Exception):
    def __init__(self, error: str, **details):
        super().__init__(error)
        self.details = {"error": error, **details}


def utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="microseconds")


def server_now() -> datetime:
    return datetime.now().astimezone()


# --- schema ---


@contextmanager
def connect():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    # Autocommit mode so write transactions can be BEGIN IMMEDIATE
    conn = sqlite3.connect(DB_PATH, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        ensure_schema(conn)
        yield conn
    finally:
        conn.close()


def ensure_schema(conn: sqlite3.Connection) -> None:
    if conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION:
        return
    if is_v1(conn):
        shutil.copy2(DB_PATH, DB_PATH.with_name(f"{DB_PATH.name}.v1-{server_now():%Y%m%d%H%M%S}"))
    conn.execute("BEGIN IMMEDIATE")
    try:
        # Another process may have migrated while we waited for the lock
        if conn.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
            if is_v1(conn):
                migrate_v1(conn)
            else:
                create_schema(conn)
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")


def create_schema(conn: sqlite3.Connection) -> None:
    # executescript would commit the open transaction
    for statement in SCHEMA.split(";"):
        if statement.strip():
            conn.execute(statement)


def is_v1(conn: sqlite3.Connection) -> bool:
    return "ease" in {r["name"] for r in conn.execute("PRAGMA table_info(items)")}


def migrate_v1(conn: sqlite3.Connection) -> None:
    """Rebuild v1 (SM-2) data in the v2 schema, scheduling by replaying its events."""
    conn.execute("DROP INDEX IF EXISTS events_item")
    conn.execute("DROP INDEX IF EXISTS events_session")
    conn.execute("DROP INDEX IF EXISTS events_source")
    conn.execute("ALTER TABLE items RENAME TO items_v1")
    conn.execute("ALTER TABLE events RENAME TO events_v1")
    create_schema(conn)

    now = server_now()
    first_ts = {
        (r["deck"], r["front"]): r["ts"]
        for r in conn.execute("SELECT deck, front, MIN(ts) AS ts FROM events_v1 GROUP BY deck, front")
    }
    for row in conn.execute("SELECT * FROM items_v1").fetchall():
        first = first_ts.get((row["deck"], row["front"]))
        created = datetime.fromisoformat(first).astimezone() if first else now
        conn.execute(
            """INSERT INTO items (deck, item, reading, gloss, note, kind, created_day, seq)
               VALUES (?, ?, ?, ?, ?, 'word', ?, ?)""",
            (
                DECK_ALIASES.get(row["deck"], row["deck"]), row["front"], row["reading"],
                row["back"], row["note"], srs.local_day(created), next_seq(conn),
            ),
        )
    for row in conn.execute("SELECT * FROM events_v1 ORDER BY id").fetchall():
        ts = datetime.fromisoformat(row["ts"]).astimezone()
        insert_event(
            conn, DECK_ALIASES.get(row["deck"], row["deck"]), row["front"], row["event"], ts,
            str(uuid.uuid4()), "chat", None, row["session"], ts,
        )
    for row in conn.execute("SELECT deck, front FROM items_v1 WHERE retired").fetchall():
        deck = DECK_ALIASES.get(row["deck"], row["deck"])
        insert_event(conn, deck, row["front"], "retire", now, str(uuid.uuid4()), "chat", None, 0, now)
    for row in conn.execute("SELECT deck, item FROM items").fetchall():
        refold(conn, row["deck"], row["item"])
    conn.execute("DROP TABLE items_v1")
    conn.execute("DROP TABLE events_v1")


@contextmanager
def write_transaction():
    with connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        conn.execute("COMMIT")


def next_seq(conn: sqlite3.Connection) -> int:
    return conn.execute("UPDATE counter SET seq = seq + 1 RETURNING seq").fetchone()[0]


# --- writes ---


def fetch(conn: sqlite3.Connection, deck: str, item: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM items WHERE deck = ? AND item = ?", (deck, item)).fetchone()


def tagged(conn: sqlite3.Connection, deck: str, front: str) -> list[str]:
    rows = conn.execute(
        "SELECT item FROM items WHERE deck = ? AND substr(item, 1, ?) = ? ORDER BY item",
        (deck, len(front) + 1, front + "#"),
    )
    return [r["item"] for r in rows]


def parse_ts(raw: str | None, now: datetime) -> datetime:
    if not raw:
        return now
    try:
        ts = datetime.fromisoformat(raw)
    except ValueError:
        raise Rejected(f"bad ts {raw!r}")
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=now.tzinfo)
    return min(ts, now.astimezone(ts.tzinfo)) if ts > now else ts


def session_for(conn: sqlite3.Connection, source: str, now: datetime) -> int:
    last = conn.execute(
        "SELECT session, received FROM events WHERE source = ? ORDER BY seq DESC LIMIT 1", (source,)
    ).fetchone()
    if not last:
        return 1
    if now - datetime.fromisoformat(last["received"]) > SESSION_GAP:
        return last["session"] + 1
    return last["session"]


def insert_event(conn, deck, item, event, ts, event_id, source, device, session, received) -> bool:
    cursor = conn.execute(
        """INSERT OR IGNORE INTO events
           (id, deck, item, event, ts, ts_utc, source, device, session, received, seq)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (event_id, deck, item, event, ts.isoformat(), utc(ts), source, device, session,
         utc(received), next_seq(conn)),
    )
    return cursor.rowcount == 1


def refold(conn: sqlite3.Connection, deck: str, item: str) -> None:
    rows = conn.execute(
        "SELECT event, ts FROM events WHERE deck = ? AND item = ? ORDER BY seq", (deck, item)
    ).fetchall()
    state = srs.fold(srs.Event(r["event"], datetime.fromisoformat(r["ts"])) for r in rows)
    conn.execute(
        """UPDATE items SET stability = ?, difficulty = ?, last_review = ?, due = ?, reps = ?,
           lapses = ?, confirmed = ?, retired = ?, seq = ? WHERE deck = ? AND item = ?""",
        (
            state.stability, state.difficulty,
            state.last_review and utc(state.last_review), state.due and utc(state.due),
            state.reps, state.lapses, state.confirmed, state.retired, next_seq(conn), deck, item,
        ),
    )


def introduced_on(conn: sqlite3.Connection, deck: str, day: str) -> int:
    return conn.execute(
        "SELECT COUNT(*) FROM items WHERE deck = ? AND created_day = ? AND introduced",
        (deck, day),
    ).fetchone()[0]


def merged_fields(row: sqlite3.Row | None, entry: Entry, automatic: bool) -> dict:
    given = {k: entry[k] for k in FIELDS if entry.get(k) is not None}
    if "keys" in given and not (
        isinstance(given["keys"], list) and all(isinstance(k, str) for k in given["keys"])
    ):
        raise Rejected("keys must be a list of strings")
    if row is None or not automatic:
        return given
    if given.get("reading") and row["reading"] and given["reading"] != row["reading"]:
        raise Rejected("conflict", field="reading", server=row["reading"])
    fields = {k: v for k, v in given.items() if k != "keys" and v != "" and not row[k]}
    if "keys" in given:
        current = json.loads(row["keys"])
        added = [k for k in given["keys"] if k not in current]
        if added:
            fields["keys"] = current + added
    return fields


def apply(conn, deck: str, entry: Entry, source: str, device: str | None, now: datetime,
          session: int) -> tuple[str, bool]:
    """Apply one entry; returns the item id and whether it needs a refold. Raises Rejected."""
    item = entry.get("item")
    if not item or not isinstance(item, str):
        raise Rejected("entry needs an item")
    event = entry.get("event")
    if event is not None and event not in srs.EVENTS:
        raise Rejected(f"unknown event {event!r}; expected one of {list(srs.EVENTS)}")
    ts = parse_ts(entry.get("ts"), now)
    automatic = source in AUTOMATIC_SOURCES

    row = fetch(conn, deck, item)
    if row is None and (candidates := tagged(conn, deck, item)):
        raise Rejected("ambiguous", candidates=candidates)
    fields = merged_fields(row, entry, automatic)
    if row is None:
        day = srs.local_day(ts)
        introduced = event != "known"
        if automatic and introduced and introduced_on(conn, deck, day) >= NEW_PER_DAY:
            raise Rejected("budget")
        conn.execute(
            "INSERT INTO items (deck, item, created_day, introduced, seq) VALUES (?, ?, ?, ?, ?)",
            (deck, item, day, introduced, next_seq(conn)),
        )
    if fields:
        if "keys" in fields:
            fields["keys"] = json.dumps(fields["keys"], ensure_ascii=False)
        conn.execute(
            f"UPDATE items SET {', '.join(f'{k} = ?' for k in fields)}, seq = ? "
            "WHERE deck = ? AND item = ?",
            [*fields.values(), next_seq(conn), deck, item],
        )
    inserted = bool(event) and insert_event(
        conn, deck, item, event, ts, entry.get("id") or str(uuid.uuid4()),
        source, device, session, now,
    )
    return item, inserted


def apply_all(conn, deck, entries, source, device, now, require_id=False):
    applied, rejected, stale = [], [], set()
    for entry in entries:
        entry_source = entry.get("source", source) if require_id else source
        try:
            if require_id and not (entry.get("id") and entry.get("ts")):
                raise Rejected("sync events need id and ts")
            if not isinstance(entry_source, str):
                raise Rejected("source must be a string")
            session = session_for(conn, entry_source, now)
            item, inserted = apply(conn, deck, entry, entry_source, device, now, session)
            applied.append(item)
            if inserted:
                stale.add(item)
        except Rejected as e:
            ids = {"id": entry["id"]} if isinstance(entry, dict) and entry.get("id") else {}
            item = {"item": entry.get("item")} if isinstance(entry, dict) else {}
            rejected.append({**ids, **item, **e.details})
    for item in stale:
        refold(conn, deck, item)
    return applied, rejected


def log(deck: str, entries: list[Entry], source: str = "chat", device: str | None = None,
        now: datetime | None = None) -> dict:
    """Record events and set fields, creating unknown items."""
    now = now or server_now()
    deck = DECK_ALIASES.get(deck, deck)
    with write_transaction() as conn:
        applied, rejected = apply_all(conn, deck, entries, source, device, now)
        items = [to_dict(fetch(conn, deck, i), now) for i in dict.fromkeys(applied)]
    return {"items": items, "rejected": rejected}


def sync(deck: str, device: str | None, cursor: int, events: list[dict],
         now: datetime | None = None) -> dict:
    """Apply a client's queued events; return every item in the deck changed since `cursor`."""
    now = now or server_now()
    deck = DECK_ALIASES.get(deck, deck)
    with write_transaction() as conn:
        _, rejected = apply_all(conn, deck, events, "lens", device, now, require_id=True)
        rows = conn.execute(
            "SELECT * FROM items WHERE deck = ? AND seq > ? ORDER BY seq", (deck, cursor)
        ).fetchall()
        new_cursor = conn.execute("SELECT seq FROM counter").fetchone()[0]
        return {
            "items": [{**to_dict(r, now, precise=True), "seq": r["seq"]} for r in rows],
            "cursor": new_cursor,
            "rejected": rejected,
            "config": config(conn, deck, now),
        }


def config(conn: sqlite3.Connection, deck: str, now: datetime) -> dict:
    new_today = introduced_on(conn, deck, srs.local_day(now))
    young = conn.execute(
        """SELECT COUNT(*) FROM items i WHERE deck = ? AND NOT retired AND stability < ?
           AND EXISTS (SELECT 1 FROM events e WHERE e.deck = i.deck AND e.item = i.item
                       AND e.ts_utc >= ?)""",
        (deck, YOUNG_STABILITY, utc(now - YOUNG_WINDOW)),
    ).fetchone()[0]
    return {
        "fsrs": srs.CONFIG,
        "new_per_day": NEW_PER_DAY,
        "new_today": new_today,
        "new_allowed": 0 if young > YOUNG_LIMIT else max(0, NEW_PER_DAY - new_today),
        "young": young,
    }


# --- reads ---


def state_of(row: sqlite3.Row) -> srs.State:
    parse = lambda v: v and datetime.fromisoformat(v)  # noqa: E731
    return srs.State(
        stability=row["stability"], difficulty=row["difficulty"],
        last_review=parse(row["last_review"]), due=parse(row["due"]),
        reps=row["reps"], lapses=row["lapses"],
        confirmed=bool(row["confirmed"]), retired=bool(row["retired"]),
    )


def to_dict(row: sqlite3.Row, now: datetime, precise: bool = False) -> dict:
    """Rounded for chat context; precise for clients that adopt the state as their own."""
    state = state_of(row)
    r = srs.retrievability(state, now)
    rounded = lambda v: v if v is None or precise else round(v, 2)  # noqa: E731
    return {
        "item": row["item"],
        "kind": row["kind"],
        "level": row["level"],
        "reading": row["reading"],
        "gloss": row["gloss"],
        "note": row["note"],
        "keys": json.loads(row["keys"]),
        "retired": state.retired,
        "confirmed": state.confirmed,
        "capped": state.capped,
        "reps": state.reps,
        "lapses": state.lapses,
        "stability": rounded(state.stability),
        "difficulty": rounded(state.difficulty),
        "retrievability": rounded(r),
        "last_review": state.last_review and state.last_review.isoformat(),
        "due": state.due and state.due.isoformat(),
    }


def items(deck: str | None = None, view: View = "due", item: str | None = None,
          limit: int = 20, source: str = "chat", now: datetime | None = None) -> dict:
    now = now or server_now()
    deck = deck and DECK_ALIASES.get(deck, deck)
    with connect() as conn:
        if deck is None:
            return {"decks": deck_list(conn, now)}
        if item is not None:
            return {"item": item_with_events(conn, deck, item, now)}
        if view == "due":
            return {"items": due(conn, deck, limit, now)}
        if view == "recent":
            return recent(conn, deck, source, now)
        if view == "all":
            rows = conn.execute(
                "SELECT * FROM items WHERE deck = ? ORDER BY item LIMIT ?", (deck, limit)
            ).fetchall()
            return {"items": [to_dict(r, now) for r in rows]}
    raise ValueError(f"Unknown view {view!r}; expected due, recent or all")


def deck_list(conn: sqlite3.Connection, now: datetime) -> list[dict]:
    rows = conn.execute(
        """SELECT deck, COUNT(*) AS items,
                  SUM(NOT retired AND due <= ?) AS due,
                  SUM(NOT retired AND due IS NULL) AS new
           FROM items GROUP BY deck ORDER BY deck""",
        (utc(now),),
    )
    return [dict(r) for r in rows]


def item_with_events(conn, deck: str, item: str, now: datetime) -> dict | None:
    row = fetch(conn, deck, item)
    if row is None:
        return None
    events = conn.execute(
        """SELECT * FROM (SELECT event, ts, source, ts_utc, seq FROM events
                          WHERE deck = ? AND item = ? ORDER BY ts_utc DESC, seq DESC LIMIT ?)
           ORDER BY ts_utc, seq""",
        (deck, item, ITEM_EVENTS),
    ).fetchall()
    return {
        **to_dict(row, now),
        "events": [{"event": e["event"], "ts": e["ts"], "source": e["source"]} for e in events],
    }


def due(conn: sqlite3.Connection, deck: str, limit: int, now: datetime) -> list[dict]:
    """Capped items first (they need explicit confirmation), then least likely remembered, then new."""
    rows = conn.execute(
        "SELECT * FROM items WHERE deck = ? AND NOT retired AND (due IS NULL OR due <= ?)",
        (deck, utc(now)),
    ).fetchall()
    found = [to_dict(r, now) for r in rows]
    found.sort(key=lambda i: (
        not i["capped"], i["retrievability"] is None, i["retrievability"] or 0, i["item"],
    ))
    return found[:limit]


def recent(conn: sqlite3.Connection, deck: str, source: str, now: datetime) -> dict:
    """Items touched in the source's latest session, in first-touched order."""
    session = conn.execute(
        "SELECT MAX(session) FROM events WHERE deck = ? AND source = ?", (deck, source)
    ).fetchone()[0]
    rows = conn.execute(
        """SELECT i.*, GROUP_CONCAT(e.event) AS session_events
           FROM events e JOIN items i USING (deck, item)
           WHERE e.deck = ? AND e.source = ? AND e.session = ?
           GROUP BY i.deck, i.item ORDER BY MIN(e.seq)""",
        (deck, source, session),
    ).fetchall()
    return {
        "session": session,
        "items": [
            {**to_dict(r, now), "session_events": r["session_events"].split(",")} for r in rows
        ],
    }
