"""Music/MPD control - core implementation using direct MPD protocol."""

import asyncio
import random
import time
from contextlib import asynccontextmanager
from typing import AsyncIterator

from local_mcp.settings import (
    CACHE_TIMEOUT,
    MPD_HOST,
    MPD_PORT,
    MPD_SKIP_PATTERNS,
)


class MPDError(Exception):
    """MPD protocol error."""

    pass


@asynccontextmanager
async def mpd_connection() -> AsyncIterator[
    tuple[asyncio.StreamReader, asyncio.StreamWriter]
]:
    """Context manager for MPD connection."""
    reader, writer = await asyncio.open_connection(MPD_HOST, MPD_PORT)
    try:
        # Read greeting (OK MPD x.x.x)
        greeting = await reader.readline()
        if not greeting.startswith(b"OK MPD"):
            raise MPDError(
                f"Unexpected greeting: {greeting.decode('utf-8', errors='replace')}"
            )
        yield reader, writer
    finally:
        writer.close()
        await writer.wait_closed()


# What mpd_player_command may send. MPD has no per-client permissions here, so
# anything else (kill, sticker, rm, save, ...) is one bearer token away.
PLAYER_COMMANDS = frozenset(
    {
        "play", "pause", "stop", "next", "previous", "seekcur",
        "clear", "add", "load", "shuffle",
        "setvol", "volume", "random", "repeat", "single", "consume",
        "status",
    }
)  # fmt: skip


def _quote(arg: str) -> str:
    """Quote an argument for the MPD protocol, which is line-terminated."""
    if "\n" in arg or "\r" in arg:
        raise ValueError(f"Line break in MPD argument: {arg!r}")
    return '"' + arg.replace("\\", "\\\\").replace('"', '\\"') + '"'


def format_command(verb: str, *args: str) -> str:
    return " ".join([verb, *map(_quote, args)])


def lsinfo(path: str) -> str:
    return format_command("lsinfo", *([path] if path else []))


def player_line(parts: list[str]) -> str:
    """Build the protocol line for a caller-supplied player command."""
    if not parts or parts[0] not in PLAYER_COMMANDS:
        raise ValueError(f"MPD command not allowed: {parts[:1]}")
    # MPD would fetch http, gopher, nfs, ... URLs for us.
    if any("://" in arg for arg in parts[1:]):
        raise ValueError(f"Only library paths can be played: {parts[1:]}")
    return format_command(*parts)


async def mpd_command(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter, cmd: str
) -> list[str]:
    """Send a format_command line and read response lines until OK or ACK."""
    writer.write(f"{cmd}\n".encode())
    await writer.drain()

    lines = []
    while True:
        line = await reader.readline()
        if not line:
            raise MPDError("Connection closed")
        line = line.decode("utf-8", errors="replace").rstrip("\n")
        if line == "OK":
            break
        if line.startswith("ACK"):
            raise MPDError(line)
        lines.append(line)
    return lines


def parse_response(lines: list[str]) -> dict:
    """Parse key: value lines into dict."""
    result = {}
    for line in lines:
        if ": " in line:
            key, value = line.split(": ", 1)
            result[key] = value
    return result


def parse_list_response(lines: list[str]) -> list[dict]:
    """Parse multi-item response (like lsinfo) into list of dicts."""
    items = []
    current: dict = {}
    for line in lines:
        if ": " in line:
            key, value = line.split(": ", 1)
            # New item starts with file/directory/playlist
            if key in ("file", "directory", "playlist") and current:
                items.append(current)
                current = {}
            current[key] = value
    if current:
        items.append(current)
    return items


async def player_command(commands: list[list[str]]) -> dict:
    """Execute MPD player commands."""
    command_lines = [player_line(parts) for parts in commands]
    async with mpd_connection() as (reader, writer):
        result = {}
        for line in command_lines:
            result.update(parse_response(await mpd_command(reader, writer, line)))

        # Always return current status
        status_lines = await mpd_command(reader, writer, "status")
        result.update(parse_response(status_lines))

        # Get current song info if playing (with its rating, if any)
        if result.get("state") in ("play", "pause"):
            song = parse_response(await mpd_command(reader, writer, "currentsong"))
            uri = song.get("file")
            if uri:
                stars = await song_rating(reader, writer, uri)
                if stars is not None:
                    song["rating"] = stars
            result["current_song"] = song

        return result


async def browse_directory(paths: list[str]) -> dict:
    """Browse MPD music directory using lsinfo."""
    async with mpd_connection() as (reader, writer):
        result = {}
        for path in paths or [""]:
            lines = await mpd_command(reader, writer, lsinfo(path))
            items = parse_list_response(lines)
            ratings = await ratings_map(reader, writer, path)

            files = []
            directories = []
            for item in items:
                if "file" in item:
                    entry = {
                        "file": item["file"],
                        "title": item.get("Title", item["file"].split("/")[-1]),
                        "duration": item.get("Time", ""),
                    }
                    stars = ratings.get(item["file"])
                    if stars is not None:
                        entry["rating"] = stars
                    files.append(entry)
                elif "directory" in item:
                    directories.append(
                        {
                            "folder": item["directory"],
                            "title": item["directory"].split("/")[-1],
                        }
                    )

            result[path] = {"files": files, "directories": directories}
        return result


async def play_tracks(
    tracks: list[str], clear_first: bool = True, start_playing: bool = True
) -> dict:
    """Add tracks to playlist and optionally start playback."""
    commands = []
    if clear_first:
        commands.append(["clear"])
    for track in tracks:
        commands.append(["add", track])
    if start_playing:
        commands.append(["play"])
    return await player_command(commands)


# Recursive file listings by path, oldest first. Each one can be the whole
# library, so only a few are kept.
MAX_CACHED_LISTINGS = 8
_cache: dict[str, tuple[list[dict], float]] = {}


def _should_skip(path: str, patterns: list[str]) -> bool:
    """Check if path contains any skip pattern (literal text, not a regex)."""
    return any(p in path for p in patterns)


async def _get_all_files_recursive(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    path: str,
) -> list[dict]:
    """Recursively get all files under a path."""
    lines = await mpd_command(reader, writer, lsinfo(path))
    items = parse_list_response(lines)

    files = []
    for item in items:
        if "file" in item:
            files.append(
                {
                    "file": item["file"],
                    "title": item.get("Title", item["file"].split("/")[-1]),
                    "duration": item.get("Time", ""),
                }
            )
        elif "directory" in item:
            files.extend(
                await _get_all_files_recursive(reader, writer, item["directory"])
            )

    return files


async def cached_listing(path: str) -> list[dict]:
    cached = _cache.get(path)
    if cached and time.time() - cached[1] < CACHE_TIMEOUT:
        return cached[0]

    async with mpd_connection() as (reader, writer):
        files = await _get_all_files_recursive(reader, writer, path)

    _cache.pop(path, None)
    while len(_cache) >= MAX_CACHED_LISTINGS:
        del _cache[next(iter(_cache))]
    _cache[path] = (files, time.time())
    return files


async def get_all_files(path: str = "", skip: list[str] | None = None) -> list[dict]:
    """Get all files under a path, minus those matching skip or the defaults."""
    patterns = (skip or []) + MPD_SKIP_PATTERNS
    return [
        f for f in await cached_listing(path) if not _should_skip(f["file"], patterns)
    ]


async def play_random_tracks(
    path: str = "",
    count: int = 10,
    clear_first: bool = True,
    start_playing: bool = True,
    skip: list[str] | None = None,
) -> dict:
    """Play random tracks from a directory."""
    all_files = await get_all_files(path, skip)
    if not all_files:
        return {"error": "No files found", "path": path}

    selected = random.sample(all_files, min(count, len(all_files)))
    tracks = sorted([f["file"] for f in selected])
    return await play_tracks(tracks, clear_first, start_playing)


async def get_status() -> dict:
    """Get current MPD player status."""
    return await player_command([["status"]])


def sticker_rating_to_stars(value: str) -> int:
    """Convert a 0-10 MPD rating sticker to 0-5 stars."""
    return round(int(value) / 2)


async def song_rating(reader, writer, uri: str):
    """Return a song's rating as 0-5 stars, or None if unrated."""
    try:
        lines = await mpd_command(reader, writer, format_command("sticker", "get", "song", uri, "rating"))
    except MPDError:
        return None
    sticker = parse_response(lines).get("sticker", "")
    if sticker.startswith("rating="):
        return sticker_rating_to_stars(sticker.split("=", 1)[1])
    return None


async def ratings_map(reader, writer, base: str) -> dict:
    """Map uri -> 0-5 stars for every rated song under base, in one MPD call."""
    try:
        lines = await mpd_command(reader, writer, format_command("sticker", "find", "song", base, "rating"))
    except MPDError:
        return {}
    ratings: dict = {}
    uri = None
    for line in lines:
        if line.startswith("file: "):
            uri = line[6:]
        elif line.startswith("sticker: rating=") and uri:
            ratings[uri] = sticker_rating_to_stars(line.split("rating=", 1)[1])
            uri = None
    return ratings


async def rate(stars: int, uri: str = "") -> dict:
    """Set a track's rating sticker (0-5 stars -> 0-10 MPD `rating` sticker).

    The server runs as a user that cannot write the music files, so this only
    sets the MPD sticker; the durable file tag (FMPS_RATING/POPM) is written by
    the hourly reaper on the host, which also bins anything left at 1 star.
    """
    if not 0 <= stars <= 5:
        return {"error": "stars must be between 0 and 5"}
    async with mpd_connection() as (reader, writer):
        if not uri:
            current = parse_response(await mpd_command(reader, writer, "currentsong"))
            uri = current.get("file", "")
        if not uri:
            return {"error": "nothing is playing and no uri given"}
        if stars == 0:
            try:
                await mpd_command(reader, writer, format_command("sticker", "delete", "song", uri, "rating"))
            except MPDError:
                pass  # no existing rating sticker to clear
        else:
            value = stars * 2
            await mpd_command(
                reader,
                writer,
                format_command("sticker", "set", "song", uri, "rating", str(value)),
            )
        return {
            "uri": uri,
            "stars": stars,
            "rating_sticker": stars * 2,
            "note": "sticker set; durable file tag + 1-star reaping handled by the hourly host reaper",
        }
