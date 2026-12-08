"""Finding a song on YouTube by its title and artist, for a job that has no link (docs/api.md, "search" jobs).

The search is yt-dlp's YouTube search (`ytsearch`), with only YouTube's extractors loaded. It reads the result list
without fetching anything, logs each result, and picks one:

- its link passes the allowlist (both this helper's and the site's), and it isn't live or longer than the limit;
- it isn't another version of the song: a title with a word such as live, remix, cover, karaoke, instrumental,
  acoustic, sped up, slowed or nightcore is skipped, unless the song's own title or the person's words have it
  ("Song - Live" may pick a live upload);
- with the track's length known (`duration_s`), a result within LENGTH_SLACK_S or LENGTH_SLACK of it, whichever is
  larger; none that close fails the job, so the wrong version is never saved. Of those, an official upload (a
  YouTube "Topic" channel, VEVO, or the artist's own channel) wins, then one naming the artist, then a result that
  isn't a lyric video, then the closest length;
- without a length, the first result whose title has the song's title in it (an official upload first), else the
  first result.

The site checks what was picked again when the audio arrives, so a find that may be another song waits for the
person there.

The worker then fetches the picked link like any other, after the same allowlist check.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Iterable

from .fetch import _YdlLogger, clean_detail, map_error, public_addresses_only, url_allowed
from .plugins import FetchFailed

log = logging.getLogger(__name__)

RESULTS = 8
LENGTH_SLACK_S = 10.0
LENGTH_SLACK = 0.05
SEARCH_EXTRACTORS = [r"youtube(:.+)?"]  # the search ("youtube:search") and nothing else
_WORD = re.compile(r"[\w']+")
# Words in a result's title that mark another version than the song's (checked as whole words or phrases)
OTHER_VERSIONS = ("live", "remix", "cover", "karaoke", "instrumental", "acoustic", "sped up", "slowed", "nightcore",
                  "8d", "reverb", "mashup", "bootleg", "demo", "reaction", "tutorial", "full album")
LYRIC_VIDEO = ("lyric", "lyrics", "lyric video")


def query_for(hints: dict[str, Any]) -> str:
    """artist, title and the person's extra words, in that order."""
    return " ".join(str(hints[k]).strip() for k in ("artist", "title", "words") if hints.get(k))[:300]


def clock(seconds: float | None) -> str:
    if not isinstance(seconds, (int, float)):
        return "?:??"
    s = int(round(seconds))
    return f"{s // 3600}:{s // 60 % 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60}:{s % 60:02d}"


def _link(entry: dict[str, Any]) -> str | None:
    url = entry.get("webpage_url") or entry.get("url")
    if isinstance(url, str) and url.startswith("https://"):
        return url
    vid = entry.get("id")
    if isinstance(vid, str) and re.fullmatch(r"[A-Za-z0-9_-]{6,20}", vid):
        return f"https://www.youtube.com/watch?v={vid}"
    return None


def _words(text: object) -> set[str]:
    return {w.casefold() for w in _WORD.findall(str(text or ""))}


def pick(entries: Iterable[dict[str, Any]], hints: dict[str, Any], limits: dict[str, int],
         server_hosts: Iterable[str] | None) -> tuple[str, dict[str, Any]]:
    """The link to fetch and its entry. Raises FetchFailed("unavailable") when nothing fits."""
    target = hints.get("duration_s")
    entries = list(entries)
    usable: list[tuple[str, dict[str, Any]]] = []
    for n, entry in enumerate(entries, 1):
        if not isinstance(entry, dict):
            continue
        link, title, length = _link(entry), entry.get("title"), entry.get("duration")
        why = None
        if link is None or not url_allowed(link, server_hosts):
            why = "not on the allowlist"
        elif entry.get("live_status") in ("is_live", "is_upcoming") or entry.get("is_live"):
            why = "live"
        elif isinstance(length, (int, float)) and length > limits["max_seconds"]:
            why = "longer than the limit"
        elif other_version(entry, hints):
            why = f"another version ({other_version(entry, hints)})"
        log.info("Result %d: %s (%s) by %s, %s%s", n, title or "?", clock(length),
                 entry.get("channel") or entry.get("uploader") or "?", link or "no link", f": skipped, {why}" if why else "")
        if why is None:
            usable.append((link, entry))
    if not usable:
        versions = sorted({v for v in (other_version(e, hints) for e in entries if isinstance(e, dict)) if v})
        raise FetchFailed("unavailable", "the search found only other versions of the song (" + ", ".join(versions)
                          + "); add words such as \"live\", or a link" if versions
                          else "the search found nothing to fetch")
    if isinstance(target, (int, float)) and target > 0:
        timed = [(abs(e["duration"] - target), link, e) for link, e in usable
                 if isinstance(e.get("duration"), (int, float))]
        slack = max(LENGTH_SLACK_S, target * LENGTH_SLACK)
        if not timed or min(timed, key=lambda t: t[0])[0] > slack:
            nearest = min(timed, key=lambda t: t[0]) if timed else None
            raise FetchFailed("unavailable", f"no result is close to the track's length of {clock(target)}"
                              + (f" (nearest: {nearest[2].get('title')!r}, {clock(nearest[2]['duration'])})"
                                 if nearest else "") + "; add words such as \"extended mix\", or a link")
        close = [(gap, link, e) for gap, link, e in timed if gap <= slack]
        _, link, entry = min(close, key=lambda t: (tuple(not r for r in _rank(t[2], hints)), t[0]))
        log.info("Picked %s: %s, %s, %s", link, entry.get("title"), clock(entry.get("duration")),
                 _why(entry, hints, f"near the track's {clock(target)}"))
        return link, entry
    wanted = _words(hints.get("title"))
    titled = [(link, e) for link, e in usable if wanted and wanted <= _words(e.get("title"))]
    if titled:
        link, entry = max(titled, key=lambda t: _rank(t[1], hints))  # max() keeps the first of equals
        log.info("Picked %s: %s, %s", link, entry.get("title"), _why(entry, hints, "the title in it"))
        return link, entry
    link, entry = usable[0]
    log.info("Picked %s: %s, the first result (no length to compare)", link, entry.get("title"))
    return link, entry


def _fold(text: object) -> str:
    return " ".join(w.casefold() for w in re.findall(r"[^\W_]+", str(text or "")))


def _has(folded: str, phrase: str) -> bool:
    return f" {phrase} " in f" {folded} "


def other_version(entry: dict[str, Any], hints: dict[str, Any]) -> str | None:
    """The word in a result's title that marks another version than the one asked for, if any."""
    title, asked = _without_artist(entry.get("title"), hints), _fold(f"{hints.get('title') or ''} {hints.get('words') or ''}")
    return next((w for w in OTHER_VERSIONS if _has(title, w) and not _has(asked, w)), None)


def _without_artist(text: object, hints: dict[str, Any]) -> str:
    """A title folded, with the artist's own name taken out (once): the band Live's "Live - Lightning Crashes" isn't live."""
    out = f" {_fold(text)} "
    for name in re.split(r",|&|;|\band\b|\bx\b|\bfeat\.?|\bft\.?", str(hints.get("artist") or ""), flags=re.I):
        folded = _fold(name)
        if folded:
            out = out.replace(f" {folded} ", " ", 1)  # once: the name, not a "(Live at …)" after it
    return " ".join(out.split())


def _artists(hints: dict[str, Any]) -> list[str]:
    parts = re.split(r",|&|;|\band\b|\bx\b|\bfeat\.?|\bft\.?", str(hints.get("artist") or ""), flags=re.I)
    return [n for n in (_fold(p).replace(" ", "") for p in parts) if len(n) >= 2]


def _channel(entry: dict[str, Any]) -> str:
    return str(entry.get("channel") or entry.get("uploader") or "")


def official(entry: dict[str, Any], hints: dict[str, Any]) -> bool:
    """A YouTube "Topic" channel (the label's own upload), VEVO, or a channel named for one of the artists."""
    ch = _fold(_channel(entry))
    flat = ch.replace(" ", "")
    return ch.endswith(" topic") or "vevo" in flat or any(flat in (n, n + "official") for n in _artists(hints))


def _names_artist(entry: dict[str, Any], hints: dict[str, Any]) -> bool:
    hay = _fold(f"{entry.get('title') or ''} {_channel(entry)}").replace(" ", "")
    return any(n in hay for n in _artists(hints))


def _lyric_video(entry: dict[str, Any], hints: dict[str, Any]) -> bool:
    title, asked = _without_artist(entry.get("title"), hints), _fold(f"{hints.get('title') or ''} {hints.get('words') or ''}")
    return any(_has(title, w) and not _has(asked, w) for w in LYRIC_VIDEO)


def _rank(entry: dict[str, Any], hints: dict[str, Any]) -> tuple[bool, bool, bool]:
    """Higher is better: official upload, then naming the artist, then not a lyric video."""
    return official(entry, hints), _names_artist(entry, hints), not _lyric_video(entry, hints)


def _why(entry: dict[str, Any], hints: dict[str, Any], base: str) -> str:
    extra = ["an official upload"] if official(entry, hints) else []
    return ", ".join([base, *extra])


def find_song(hints: dict[str, Any], limits: dict[str, int], *, server_hosts: Iterable[str] | None = None,
              cache_dir: str | None = None, ydl_class=None, results: int = RESULTS) -> str:
    """Search YouTube for the song in `hints` and return the link to fetch. Raises FetchFailed."""
    query = query_for(hints)
    if not hints.get("title") or not query:
        raise FetchFailed("unavailable", "a search needs at least the song's title")
    from yt_dlp.utils import DownloadError

    if ydl_class is None:
        from yt_dlp import YoutubeDL as ydl_class
    params = {"extract_flat": "in_playlist", "allowed_extractors": list(SEARCH_EXTRACTORS), "quiet": True,
              "noprogress": True, "logger": _YdlLogger(), "cachedir": cache_dir or False, "socket_timeout": 30,
              "playlistend": results}
    log.info("Searching YouTube for %r%s", query,
             f", for a track {clock(hints['duration_s'])} long" if hints.get("duration_s") else "")
    with public_addresses_only(), ydl_class(params) as ydl:
        try:
            found = ydl.extract_info(f"ytsearch{results}:{query}", download=False)
        except DownloadError as e:
            raise FetchFailed(map_error(str(e)), clean_detail(str(e))) from None
    entries = list((found or {}).get("entries") or [])
    log.info("The search gave %d result%s", len(entries), "" if len(entries) == 1 else "s")
    link, _ = pick(entries, hints, limits, server_hosts)
    return link
