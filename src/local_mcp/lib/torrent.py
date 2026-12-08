"""Torrent file handling and nyaa.si fetching."""

import logging
import re
import time
from pathlib import Path
from typing import TypedDict
from urllib.parse import quote_plus

import httpx
from bs4 import BeautifulSoup

from local_mcp.settings import (
    ANIME_BASE_PATH as BASE_PATH,
    ANIME_WATCH_DIR as WATCH_DIR,
)

logger = logging.getLogger(__name__)

NYAA_BASE_URL = "https://nyaa.si"
NYAA_DOWNLOAD_URL = re.compile(re.escape(NYAA_BASE_URL) + r"/download/(?P<id>[0-9]+)\.torrent")
MAX_TORRENT_BYTES = 5 * 1024 * 1024
DOWNLOAD_DEADLINE = 60  # seconds, for the whole download

# Regex for torrent titles (no .mkv, handles language tags like (JA))
TORRENT_NAME_REGEX = re.compile(
    r"\[(?P<group>.*?)\]\s*(?P<title>.*?)\s*-\s*(?P<episode>\d+)\s*"
    r"(\((?:JA|EN|Multi)\))?\s*(END)?\s*(\[v\d+\])?\s*"
    r"[\[\(](?P<quality>\d+p[^\]]*?)[\]\)]"
)


class TorrentInfo(TypedDict):
    """Parsed torrent info from nyaa.si."""

    group: str
    title: str
    episode: float
    quality: str
    torrent: str  # may be empty string if not found
    magnet: str  # may be empty string if not found


# --- Bencode parsing ---


def _bdecode(data: bytes, idx: int = 0) -> tuple:
    """Decode bencode data, return (value, next_index)."""
    c = chr(data[idx])
    if c == "i":  # integer: i<num>e
        end = data.index(b"e", idx)
        return int(data[idx + 1 : end]), end + 1
    elif c == "l":  # list: l<items>e
        items, idx = [], idx + 1
        while chr(data[idx]) != "e":
            val, idx = _bdecode(data, idx)
            items.append(val)
        return items, idx + 1
    elif c == "d":  # dict: d<key><val>...e
        d, idx = {}, idx + 1
        while chr(data[idx]) != "e":
            key, idx = _bdecode(data, idx)
            val, idx = _bdecode(data, idx)
            d[key.decode() if isinstance(key, bytes) else key] = val
        return d, idx + 1
    elif c.isdigit():  # string: <len>:<bytes>
        colon = data.index(b":", idx)
        length = int(data[idx:colon])
        start = colon + 1
        return data[start : start + length], start + length
    raise ValueError(f"Invalid bencode at {idx}: {c!r}")


VIDEO_EXTENSIONS = (".mkv", ".mp4", ".avi", ".webm")


def video_filename(torrent_path: Path) -> str | None:
    """Extract video filename from a torrent file."""
    try:
        data = torrent_path.read_bytes()
        info = _bdecode(data)[0].get("info", {})

        # Single file torrent
        if "name" in info and "files" not in info:
            name = info["name"]
            return name.decode() if isinstance(name, bytes) else name

        # Multi-file torrent - find the largest video file
        if "files" in info:
            best_file = None
            best_size = 0
            for f in info["files"]:
                path_parts = f.get("path", [])
                size = f.get("length", 0)
                if path_parts:
                    filename = path_parts[-1]
                    filename = (
                        filename.decode() if isinstance(filename, bytes) else filename
                    )
                    if filename.endswith(VIDEO_EXTENSIONS) and size > best_size:
                        best_file = filename
                        best_size = size
            return best_file
    except Exception as e:
        logger.warning(f"Failed to parse torrent {torrent_path}: {e}")
    return None


def video_path(torrent_path: Path) -> str | None:
    """Get full expected video path from a torrent file."""
    if filename := video_filename(torrent_path):
        return str(BASE_PATH / filename)
    return None


# --- Torrent downloading ---


def ensure_watch_dir():
    """Create watch directory if it doesn't exist."""
    WATCH_DIR.mkdir(parents=True, exist_ok=True)


def download(url: str) -> Path:
    """Download a nyaa.si torrent to the watch directory.

    Raises:
        ValueError: not a nyaa.si download URL, or the response is too big or slow
        httpx.HTTPError: the request failed
    """
    match = NYAA_DOWNLOAD_URL.fullmatch(url)
    if not match:
        raise ValueError(f"Not a nyaa.si torrent URL: {url!r}")

    deadline = time.monotonic() + DOWNLOAD_DEADLINE
    data = b""
    # A redirect would let nyaa.si point us at a LAN host.
    with httpx.Client(timeout=10.0, follow_redirects=False) as client:
        with client.stream("GET", url) as response:
            response.raise_for_status()
            for chunk in response.iter_bytes():
                data += chunk
                if len(data) > MAX_TORRENT_BYTES:
                    raise ValueError(f"Torrent larger than {MAX_TORRENT_BYTES} bytes: {url}")
                if time.monotonic() > deadline:
                    raise ValueError(f"Torrent download timed out: {url}")

    # Written in one go so rtorrent never picks up a partial file.
    ensure_watch_dir()
    dest = WATCH_DIR / f"{match['id']}.torrent"
    dest.write_bytes(data)
    return dest


# --- Nyaa.si fetching ---


def _parse_row(row) -> TorrentInfo | None:
    """Parse a single nyaa.si result row."""
    cells = row.find_all("td")
    if len(cells) < 8:
        return None

    cat, name, dl, size, date, seeds, leeches, status = cells
    title_link = name.find_all("a")[-1] if name.find_all("a") else None
    if not title_link:
        return None

    match = TORRENT_NAME_REGEX.match(title_link.get("title", ""))
    if not match:
        return None

    groups = match.groupdict()

    torrent_url = ""
    magnet_url = ""
    torrent_link = dl.find("i", attrs={"class": "fa-download"})
    magnet_link = dl.find("i", attrs={"class": "fa-magnet"})
    if torrent_link and torrent_link.parent:
        torrent_url = NYAA_BASE_URL + torrent_link.parent.get("href", "")
    if magnet_link and magnet_link.parent:
        magnet_url = magnet_link.parent.get("href", "")

    return TorrentInfo(
        group=groups["group"],
        title=groups["title"].strip(),
        episode=float(groups["episode"]) if groups["episode"] else -1,
        quality=groups["quality"],
        torrent=torrent_url,
        magnet=magnet_url,
    )


async def fetch_group_releases(group: str, pages: int = 3) -> list[TorrentInfo]:
    """Fetch recent releases from a trusted group via nyaa.si search.

    Args:
        group: Group name to search for
        pages: Number of pages to fetch (each ~75 results)

    Returns:
        List of parsed torrent info dicts
    """
    results = []

    headers = {
        "User-Agent": "Mozilla/5.0 (compatible; anime-checker/1.0)",
        "Accept-Encoding": "gzip, deflate",
    }

    async with httpx.AsyncClient(headers=headers) as client:
        for page in range(1, pages + 1):
            # f=2 = trusted only, c=1_2 = Anime English-translated
            url = f"{NYAA_BASE_URL}/?f=2&c=1_2&q={group}"
            if page > 1:
                url += f"&p={page}"

            response = await client.get(url, timeout=30.0)
            response.raise_for_status()

            soup = BeautifulSoup(response.text, "html.parser")
            for row in soup.find_all("tr", attrs={"class": "success"}):
                if info := _parse_row(row):
                    results.append(info)

    return results


async def search_releases(
    query: str,
    group: str = "SubsPlease",
    quality: str = "1080",
    pages: int = 1,
) -> list[TorrentInfo]:
    """Search nyaa.si for a series by name within a trusted group.

    Same trusted/English filters as fetch_group_releases (f=2, c=1_2).
    """
    results = []
    headers = {
        "User-Agent": "Mozilla/5.0 (compatible; anime-checker/1.0)",
        "Accept-Encoding": "gzip, deflate",
    }
    q = quote_plus(f"{group} {query} {quality}")

    async with httpx.AsyncClient(headers=headers) as client:
        for page in range(1, pages + 1):
            url = f"{NYAA_BASE_URL}/?f=2&c=1_2&q={q}"
            if page > 1:
                url += f"&p={page}"
            response = await client.get(url, timeout=30.0)
            response.raise_for_status()
            soup = BeautifulSoup(response.text, "html.parser")
            for row in soup.find_all("tr", attrs={"class": "success"}):
                if info := _parse_row(row):
                    results.append(info)
    return results
