"""Spaced-repetition tools for learning things in conversation."""

from fastmcp import FastMCP

from local_mcp.lib import learn

mcp = FastMCP(name="learn")


@mcp.tool()
def learn_log(deck: str, entries: list[learn.Entry], source: str = "chat") -> dict:
    """
    Record what happened to items, and/or set their fields. Send one batched call per turn.

    Unknown items are created, so this also imports words. An entry with no event only edits.
    When adding a Japanese word, also add each of its kanji that isn't an item yet, in the
    same call: {item: "観#kanji", kind: "kanji", reading: "カン / み(る)", gloss: "view; outlook",
    level: <JLPT 5..1, 0 if unlisted>, note: "in: 価値観"}.

    Args:
        deck: language code, e.g. "ja"
        entries: list of {item, event?, reading?, gloss?, note?, keys?, kind?, level?, ts?, id?}
            - item: the word itself; homographs and grammar take a tag: "方#ほう", "は#particle".
              A bare item that only exists tagged is rejected with the candidates.
            - event: "asked" (didn't know it) | "used" (used it correctly) | "misused" |
                     "seen" (came up, no reaction; no effect) | "recognized" (weak pass) |
                     "known" (already knows it well) | "again" | "hard" | "good" | "easy" |
                     "retire" (stop scheduling) | "restore"
            - keys: English words the item translates, for matching on pages
            - kind: "word" | "grammar"; level: grammar level
            - ts: ISO time it happened, if not now
        source: who is logging; "chat" overwrites fields, "lens" only fills empty ones

    Returns {"items": [...], "rejected": [{item, error, ...}]}.
    """
    return learn.log(deck, entries, source=source)


@mcp.tool()
def learn_items(
    deck: str | None = None,
    view: learn.View = "due",
    item: str | None = None,
    limit: int = 20,
    source: str = "chat",
) -> dict:
    """
    Look up items. Work due items back into conversation.

    Args:
        deck: omit to list decks with item, due and new (never reviewed) counts
        view: "due" (capped items needing explicit confirmation first, then least likely to
              be remembered, then new), "recent" (items touched in the source's latest
              session), or "all"
        item: return just this item with its recent events
        source: whose session "recent" shows

    Returns {"items": [...]}, {"item": {...}}, {"decks": [...]}, or for recent
    {"session": n, "items": [...]}.
    """
    try:
        return learn.items(deck, view=view, item=item, limit=limit, source=source)
    except ValueError as e:
        return {"error": str(e)}
