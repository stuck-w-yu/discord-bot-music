import asyncio
import json
import re
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional

API = "https://lrclib.net/api/search"
UA = "discord-music-bot/1.0 (https://lrclib.net)"

_NOISE = re.compile(
    r"\b(official|lyrics?|audio|video|videoclip|music\s*video|mv|hd|hq|remaster(ed)?|"
    r"visualizer|performance|live)\b",
    re.I,
)


def clean_query(query: str) -> str:
    """Strip brackets and YouTube-ish noise so the lyrics API gets a plain title."""
    q = re.sub(r"[\(\[\{].*?[\)\]\}]", " ", query)
    q = _NOISE.sub(" ", q)
    q = re.sub(r"\s*[-–—]\s*$", "", q)
    return " ".join(q.split())


def _fetch(query: str) -> List[Dict[str, Any]]:
    url = f"{API}?{urllib.parse.urlencode({'q': query})}"
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=10) as resp:
        data = json.loads(resp.read().decode("utf-8", errors="ignore"))
    return data if isinstance(data, list) else []


async def search_lyrics(query: str) -> Optional[Dict[str, Any]]:
    """Look up plain lyrics on lrclib.net. Returns the API item or None."""
    q = clean_query(query) or query.strip()
    if not q:
        return None

    tries = [q]
    if " - " in q:
        tries.append(q.split(" - ", 1)[1].strip())

    loop = asyncio.get_event_loop()
    for candidate in tries:
        if not candidate:
            continue
        try:
            results = await loop.run_in_executor(None, _fetch, candidate)
        except Exception as err:
            print(f"Lyrics lookup failed for '{candidate}': {err}")
            continue
        for item in results:
            if isinstance(item, dict) and item.get("plainLyrics"):
                return item
    return None


def split_chunks(text: str, size: int = 3800) -> List[str]:
    """Split text on line boundaries so each chunk fits in an embed description."""
    chunks: List[str] = []
    current = ""
    for line in text.splitlines(keepends=True):
        while len(line) > size:
            if current:
                chunks.append(current)
                current = ""
            chunks.append(line[:size])
            line = line[size:]
        if len(current) + len(line) > size:
            chunks.append(current)
            current = ""
        current += line
    if current:
        chunks.append(current)
    return chunks
