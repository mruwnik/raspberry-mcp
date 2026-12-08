"""Tests for music/MPD library."""

import pytest

from contextlib import asynccontextmanager

from local_mcp.lib import music
from local_mcp.lib.music import (
    _should_skip,
    format_command,
    lsinfo,
    player_line,
    parse_list_response,
    parse_response,
)


# parse_response tests

@pytest.mark.parametrize("lines,expected", [
    ([], {}),
    (["volume: 100"], {"volume": "100"}),
    (["state: play", "song: 5"], {"state": "play", "song": "5"}),
    (["Artist: Pink Floyd", "Title: Comfortably Numb"], {"Artist": "Pink Floyd", "Title": "Comfortably Numb"}),
    (["file: Music/Artist/Album/01 Track.mp3"], {"file": "Music/Artist/Album/01 Track.mp3"}),
    # Lines without ": " should be ignored
    (["OK", "some garbage"], {}),
    (["key: value", "nocolon"], {"key": "value"}),
])
def test_parse_response(lines, expected):
    assert parse_response(lines) == expected


@pytest.mark.parametrize("lines,expected", [
    # Empty response
    ([], []),
    # Single file
    (
        ["file: Artist/Album/track.mp3", "Title: Track 1", "Time: 180"],
        [{"file": "Artist/Album/track.mp3", "Title": "Track 1", "Time": "180"}],
    ),
    # Single directory
    (
        ["directory: Artist/Album"],
        [{"directory": "Artist/Album"}],
    ),
    # Multiple files
    (
        [
            "file: track1.mp3",
            "Title: Track 1",
            "file: track2.mp3",
            "Title: Track 2",
        ],
        [
            {"file": "track1.mp3", "Title": "Track 1"},
            {"file": "track2.mp3", "Title": "Track 2"},
        ],
    ),
    # Mixed files and directories
    (
        [
            "directory: Artist1",
            "directory: Artist2",
            "file: loose.mp3",
            "Title: Loose Track",
        ],
        [
            {"directory": "Artist1"},
            {"directory": "Artist2"},
            {"file": "loose.mp3", "Title": "Loose Track"},
        ],
    ),
])
def test_parse_list_response(lines, expected):
    assert parse_list_response(lines) == expected


# _should_skip tests

@pytest.mark.parametrize("path,patterns,expected", [
    # No patterns - never skip
    ("Music/Artist/Album/track.mp3", [], False),
    # Simple string match
    ("Music/The Dresden Files/book.mp3", ["Dresden Files"], True),
    ("Music/Artist/Album/track.mp3", ["Dresden Files"], False),
    # Patterns are literal text, never regexes (a caller's regex can hang the server)
    ("Audiobooks/Book 1/chapter.mp3", [r"^Audiobooks"], False),
    ("Music/a+b (live)/song.mp3", ["a+b (live)"], True),
    ("Music/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaa!/song.mp3", ["(a+)+$"], False),
    # Multiple patterns - any match
    ("Music/Dresden/track.mp3", ["Audiobook", "Dresden"], True),
    ("Music/Artist/track.mp3", ["Audiobook", "Dresden"], False),
    # Case sensitivity
    ("Music/AUDIOBOOKS/track.mp3", ["audiobooks"], False),
])
def test_should_skip(path, patterns, expected):
    assert _should_skip(path, patterns) == expected


@pytest.mark.parametrize("path,patterns", [
    ("Music/The Dresden Files/chapter1.mp3", ["The Dresden Files"]),
    ("Audiobooks/Discworld/Guards Guards/01.mp3", ["Audiobooks"]),
    ("Podcasts/Tech/episode.mp3", ["Podcasts", "Interviews"]),
])
def test_should_skip_matches(path, patterns):
    assert _should_skip(path, patterns) is True


@pytest.mark.parametrize("path,patterns", [
    ("Music/Pink Floyd/The Wall/track.mp3", ["Dresden", "Audiobook"]),
    ("Jazz/Miles Davis/album/track.mp3", ["Classical"]),
])
def test_should_skip_no_match(path, patterns):
    assert _should_skip(path, patterns) is False


# get_all_files cache

@pytest.fixture
def walks(monkeypatch):
    """Fake the library walk; return the list of paths that were walked."""
    walked = []

    async def walk(reader, writer, path):
        walked.append(path)
        return [{"file": f"{path}/keep.mp3"}, {"file": f"{path}/Dresden/skip.mp3"}]

    @asynccontextmanager
    async def connection():
        yield None, None

    monkeypatch.setattr(music, "_get_all_files_recursive", walk)
    monkeypatch.setattr(music, "mpd_connection", connection)
    monkeypatch.setattr(music, "_cache", {})
    return walked


async def test_get_all_files_walks_once_per_path_whatever_the_skip(walks):
    unfiltered = await music.get_all_files("A", skip=["nothing"])
    filtered = await music.get_all_files("A", skip=["Dresden"])

    assert [f["file"] for f in unfiltered] == ["A/keep.mp3", "A/Dresden/skip.mp3"]
    assert [f["file"] for f in filtered] == ["A/keep.mp3"]
    assert walks == ["A"]


async def test_get_all_files_cache_is_bounded(walks):
    paths = [str(n) for n in range(music.MAX_CACHED_LISTINGS + 3)]
    for path in paths:
        await music.get_all_files(path)

    assert list(music._cache) == paths[3:]


# Command building

@pytest.mark.parametrize("parts,expected", [
    (["status"], "status"),
    (["lsinfo", "Artist/Album"], 'lsinfo "Artist/Album"'),
    (["sticker", "get", "song", "a b.mp3", "rating"], 'sticker "get" "song" "a b.mp3" "rating"'),
    (["add", 'x" rating 2'], r'add "x\" rating 2"'),
    (["add", "back\\slash"], r'add "back\\slash"'),
])
def test_format_command_quotes_every_argument(parts, expected):
    assert format_command(*parts) == expected


@pytest.mark.parametrize("path,expected", [
    ("", "lsinfo"),
    ("Artist/My Album", 'lsinfo "Artist/My Album"'),
])
def test_lsinfo_lists_the_root_without_an_argument(path, expected):
    assert lsinfo(path) == expected


@pytest.mark.parametrize("arg", ["x\nkill", "x\rkill", "\n"])
def test_format_command_refuses_line_breaks(arg):
    with pytest.raises(ValueError):
        format_command("add", arg)


@pytest.mark.parametrize("parts,expected", [
    (["play"], "play"),
    (["status"], "status"),
    (["setvol", "75"], 'setvol "75"'),
    (["random", "1"], 'random "1"'),
    (["add", "Artist/Album/01 track.mp3"], 'add "Artist/Album/01 track.mp3"'),
    (["load", "Anime picks (top 500)"], 'load "Anime picks (top 500)"'),
])
def test_player_line_builds_allowed_commands(parts, expected):
    assert player_line(parts) == expected


@pytest.mark.parametrize("parts", [
    [],
    ["kill"],
    ["sticker", "set", "song", "a.mp3", "rating", "2"],
    ["rm", "playlist"],
    ["save", "playlist"],
    ["load", "http://192.168.0.1/list.m3u"],
    ["config"],
    ["play\nkill"],
    ["PLAY"],
    ["add", "http://192.168.0.1/admin"],
    ["add", "gopher://127.0.0.1:8083/x"],
    ["add", "file:///etc/passwd"],
    ["add", "a.mp3\nkill"],
])
def test_player_line_refuses_everything_else(parts):
    with pytest.raises(ValueError):
        player_line(parts)
