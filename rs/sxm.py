"""SiriusXM stations: ``sxm:<channel>`` in the Stream URL column.

Live channels and Xtra channels both work. The SiriusXM side is the aiosxm
library (MIT, https://github.com/MizterB/aiosxm), which talks to the same API
the SiriusXM web player uses, for US and Canadian accounts alike.

aiosxm is asyncio and needs aiohttp, which Dispatcharr doesn't ship, so it is
installed into ``<data dir>/vendor`` (see the README) and runs on one
background event loop per process. Rad Streams' threads reach it through
``Bridge.call``.

* Live channels are one encrypted HLS stream. The playlist is fetched through
  aiosxm (it needs the account's token); the segments are signed CDN URLs
  fetched directly; the AES-128 key comes from aiosxm. rs/hls.py decrypts.
* Xtra channels are a queue of separate tracks, three per request. Each track
  is its own short encrypted HLS playlist with its own key. They are played
  back to back as one continuous station.

The login is read from ``SXM_USERNAME`` / ``SXM_PASSWORD`` in the environment
or in ``<data dir>/siriusxm.env``. It is never written to the plugin settings
(Dispatcharr has no password field, so it would show in plain text there).
"""
from __future__ import annotations

import asyncio
import bisect
import collections
import datetime
import logging
import os
import re
import sys
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Iterator, Optional

from . import hls
from .config import DEFAULT_DATA_DIR

log = logging.getLogger("rad_streams.sxm")

PREFIX = "sxm:"
CREDENTIALS_FILE = "siriusxm.env"
VENDOR_DIR = "vendor"
BITRATE = "256k"
ART_PX = 600                 # album art size asked of SiriusXM's image service
LIVE_WINDOW = 6              # live playlist segments kept (SiriusXM sends ~5 hours)
NOW_PLAYING_SECONDS = 15     # how often a live channel's track info is refreshed
CALL_TIMEOUT = 90.0
MAX_TRACK_FAILURES = 3       # Xtra tracks in a row that won't play before reconnecting
RECENT_TRACKS = 200          # Xtra track ids remembered, so a refill never repeats one

_HOST = "https://sxm.invalid"   # placeholder base so relative names resolve to something
_KEY = "sxm-key"

_data_dir = DEFAULT_DATA_DIR


class SxmUnavailable(Exception):
    """SiriusXM can't be used: library not installed, no login, bad login, no subscription."""


def set_data_dir(path: str) -> None:
    global _data_dir
    _data_dir = path


def is_sxm(url: str) -> bool:
    return (url or "").strip().lower().startswith(PREFIX)


def channel_spec(url: str) -> str:
    return (url or "").strip()[len(PREFIX):].strip()


def _import_aiosxm():
    vendor = os.path.join(_data_dir, VENDOR_DIR)
    # Appended, not prepended: Dispatcharr's own copies of shared packages win.
    if os.path.isdir(vendor) and vendor not in sys.path:
        sys.path.append(vendor)
    try:
        import aiosxm
    except ImportError as exc:
        raise SxmUnavailable(
            "SiriusXM support isn't installed (the aiosxm library). See 'SiriusXM' in the README.") from exc
    return aiosxm


def load_credentials() -> tuple[str, str]:
    user, password = os.environ.get("SXM_USERNAME"), os.environ.get("SXM_PASSWORD")
    path = os.path.join(_data_dir, CREDENTIALS_FILE)
    if not (user and password) and os.path.isfile(path):
        values = {}
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                key, sep, value = line.strip().partition("=")
                if sep and not key.startswith("#"):
                    values[key.strip()] = value.strip().strip('"').strip("'")
        user = user or values.get("SXM_USERNAME")
        password = password or values.get("SXM_PASSWORD")
    if not (user and password):
        raise SxmUnavailable(f"no SiriusXM login: put SXM_USERNAME and SXM_PASSWORD in {path}")
    return user, password


# ---- the asyncio side ------------------------------------------------------------
class Bridge:
    """One aiosxm client on a background event loop, shared by every station."""

    _instance: Optional["Bridge"] = None
    _instance_lock = threading.Lock()

    def __init__(self) -> None:
        self._aiosxm = _import_aiosxm()
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._loop.run_forever, name="rs-sxm", daemon=True)
        self._thread.start()
        self._client = None
        self._connect_lock: Optional[asyncio.Lock] = None

    @classmethod
    def get(cls) -> "Bridge":
        with cls._instance_lock:
            if cls._instance is None:
                cls._instance = cls()
            return cls._instance

    async def _get_client(self):
        if self._connect_lock is None:
            self._connect_lock = asyncio.Lock()
        async with self._connect_lock:
            if self._client is None:
                user, password = load_credentials()
                client = self._aiosxm.SxmClient(user, password)
                try:
                    await client.connect()
                except self._aiosxm.AuthenticationError as exc:
                    await client.close()
                    raise SxmUnavailable(f"SiriusXM login failed: {exc}") from exc
                if not await client.is_entitled():
                    await client.close()
                    raise SxmUnavailable("this SiriusXM account has no active streaming subscription")
                log.info("signed in to SiriusXM")
                self._client = client
            return self._client

    def call(self, fn: Callable[[Any], Any], timeout: float = CALL_TIMEOUT) -> Any:
        """Run ``await fn(client)`` on the SiriusXM loop and return its result."""
        async def run():
            return await fn(await self._get_client())
        return asyncio.run_coroutine_threadsafe(run(), self._loop).result(timeout)


# ---- channels ------------------------------------------------------------------
@dataclass
class ChannelInfo:
    id: str
    type: str
    title: str
    number: Optional[str]
    logo_url: Optional[str]                 # square channel tile
    background_url: Optional[str] = None    # SiriusXM's 16:9 channel artwork

    @property
    def is_live(self) -> bool:
        return self.type == "channel-linear"

    @property
    def kind(self) -> str:
        return "live" if self.is_live else "Xtra"

    def label(self) -> str:
        return f"{self.title} (ch {self.number}, {self.kind})" if self.number else f"{self.title} ({self.kind})"


def _norm(text: Optional[str]) -> str:
    return re.sub(r"[^a-z0-9]+", "", (text or "").lower())


def find_channel(channels: list, spec: str):
    """Match ``spec`` to a channel by number, id, then name (case and punctuation ignored).

    "2", "Hits 1", "siriusxmhits1" and "SiriusXM Hits 1" all find SiriusXM Hits 1.
    """
    spec = spec.strip()
    if not spec:
        return None
    number = spec.lstrip("#").strip()
    for c in channels:
        if c.channel_number and str(c.channel_number) == number:
            return c
    for c in channels:
        if c.id == spec:
            return c
    want = _norm(spec)
    for c in channels:
        if want in (_norm(c.title), _norm(c.title_short)):
            return c
    for c in channels:   # "Hits 1" for "SiriusXM Hits 1"
        if _norm(c.title).removeprefix("siriusxm") == want.removeprefix("siriusxm"):
            return c
    return None


def resolve(spec: str, bridge: Optional[Bridge] = None) -> ChannelInfo:
    bridge = bridge or Bridge.get()
    channels = bridge.call(lambda c: c.get_channels())
    ch = find_channel(channels, spec)
    if ch is None:
        raise ValueError(f"no SiriusXM channel matches {spec!r} (use its number or name)")
    if getattr(ch, "unentitled", False):
        raise SxmUnavailable(f"{ch.title} isn't included in this SiriusXM subscription")
    return channel_info(ch)


def channel_info(ch) -> ChannelInfo:
    return ChannelInfo(ch.id, ch.type, ch.title, ch.channel_number,
                       ch.image_url("tile", "1x1", (512, 512)),
                       ch.image_url("background", "16x9", (1920, 1080)))


def now_playing_art(np) -> Optional[str]:
    """Album art for the current song (or the show's art), None during ads."""
    if np is None or np.is_ad:
        return None
    try:
        return np.image_url(ART_PX, ART_PX)
    except Exception:
        return None


def track_art(track) -> Optional[str]:
    try:
        return track.image_url(ART_PX, ART_PX)
    except Exception:
        return None


def now_playing_title(np) -> Optional[str]:
    """"Artist - Title" for a live channel, the show between songs, None during ads."""
    if np is None or np.is_ad:
        return None

    def real(text: Optional[str]) -> Optional[str]:
        # Between songs the "track" is the channel's social handle (@SiriusXMHits1).
        text = (text or "").strip()
        return None if not text or text.startswith("@") else text
    artist, title, show = real(np.artist), real(np.title), real(np.show)
    if artist and title and artist != title:
        return f"{artist} - {title}"
    return title or show or None


def resolve_once(specs: list[str]) -> dict[str, ChannelInfo]:
    """Look up several channels with a short-lived client (Sync runs in a worker, not the service).

    Returns {spec: ChannelInfo} for the ones found. Raises SxmUnavailable when
    SiriusXM can't be used at all.
    """
    aiosxm = _import_aiosxm()
    user, password = load_credentials()

    async def run():
        client = aiosxm.SxmClient(user, password)
        try:
            try:
                await client.connect()
            except aiosxm.AuthenticationError as exc:
                raise SxmUnavailable(f"SiriusXM login failed: {exc}") from exc
            channels = await client.get_channels()
        finally:
            await client.close()
        found = {}
        for spec in specs:
            ch = find_channel(channels, spec)
            if ch is not None:
                found[spec] = channel_info(ch)
        return found
    return asyncio.run(run())


LOGO_MAX_AGE_DAYS = 30


def logo_path(logos_dir: str, station) -> str:
    return os.path.join(logos_dir, f"rad-streams-sxm-{station.station_id}.png")


def save_logos(stations: list, logos_dir: str, resolver: Callable = None) -> list[str]:
    """Give SiriusXM stations without a Logo URL their channel's tile as the logo.

    Saves it as a PNG in ``logos_dir`` (Dispatcharr serves channel logos from
    /data/logos; hotlinked images can fail through its logo proxy) and points
    ``station.logo_url`` at it. Signs in only when a logo is missing or over
    LOGO_MAX_AGE_DAYS old. Returns warnings; a problem never stops Sync.
    """
    import io
    from PIL import Image
    from . import net

    want = [st for st in stations if is_sxm(st.stream_url) and not st.logo_url]
    if not want:
        return []
    stale = [st for st in want if not os.path.isfile(logo_path(logos_dir, st))
             or time.time() - os.stat(logo_path(logos_dir, st)).st_mtime > LOGO_MAX_AGE_DAYS * 86400]
    warnings: list[str] = []
    if stale:
        try:
            found = (resolver or resolve_once)([channel_spec(st.stream_url) for st in stale])
        except Exception as exc:
            found = {}
            warnings.append(f"SiriusXM logos skipped ({exc})")
        for st in stale:
            info = found.get(channel_spec(st.stream_url))
            if info is None or not info.logo_url:
                if found:   # signed in, but this channel has no tile
                    warnings.append(f"{st.name}: no SiriusXM logo found")
                continue
            try:
                r = net.fetch_limited(info.logo_url, 10 * 1024 * 1024, timeout=(8, 15), deadline=30.0)
                with Image.open(io.BytesIO(r.content)) as im:
                    im = im.convert("RGBA")
                    os.makedirs(logos_dir, exist_ok=True)
                    dest = logo_path(logos_dir, st)
                    tmp = dest + ".tmp"
                    im.save(tmp, "PNG")
                    os.replace(tmp, dest)   # atomic, so a half-written logo is never served
            except Exception as exc:
                warnings.append(f"{st.name}: SiriusXM logo download failed ({exc})")
    for st in want:
        if os.path.isfile(logo_path(logos_dir, st)):
            st.logo_url = logo_path(logos_dir, st)
    return warnings


class Schedule:
    """What plays when: (time, title, art) entries; ``at(t)`` is the one playing at ``t``.

    SiriusXM says what's on at the live edge, and Xtra tracks are fetched ahead,
    but Rad Streams plays ~30 s behind both, so titles and art must wait for the audio.
    """

    MAX = 50

    def __init__(self) -> None:
        self._times: list[float] = []
        self._items: list[tuple] = []

    def add(self, t: float, title: Optional[str], art_url: Optional[str]) -> None:
        i = bisect.bisect_right(self._times, t)
        if i and self._items[i - 1] == (title, art_url):
            return                                   # same as what's already on then
        self._times.insert(i, t)
        self._items.insert(i, (title, art_url))
        del self._times[:-self.MAX], self._items[:-self.MAX]

    def at(self, t: float) -> tuple[Optional[str], Optional[str]]:
        i = bisect.bisect_right(self._times, t)
        return self._items[i - 1] if i else (None, None)


def _epoch(iso: Optional[str]) -> Optional[float]:
    if not iso:
        return None
    try:
        return datetime.datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


PRIME_SECONDS = 2.0   # RadioSource's PCM buffer holds this much before playing (HLS)


# ---- live channels ----------------------------------------------------------------
class LiveFetcher(hls.Fetcher):
    """Playlist and key through aiosxm, segments straight from the signed CDN URLs."""

    def __init__(self, bridge: Bridge, channel: ChannelInfo) -> None:
        self.bridge = bridge
        self.channel = channel
        self.url = f"{_HOST}/live/{channel.id}/playlist.m3u8"
        self.schedule = Schedule()
        self.delay: Optional[float] = None    # seconds behind SiriusXM's live edge
        self._next_title = 0.0

    def playlist(self, url: str) -> tuple[str, str]:
        ch = self.channel

        async def get(client):
            stream = await client.get_stream(ch.type, ch.id)
            return await stream.get_proxied_playlist(_KEY, BITRATE, absolute_segments=True, window=LIVE_WINDOW)
        text = self.bridge.call(get)
        if self.delay is None:
            # hls.segments starts LIVE_EDGE_SEGMENTS behind the newest segment.
            durs = [float(m) for m in re.findall(r"^#EXTINF:([\d.]+)", text, re.M)]
            self.delay = sum(durs[-hls.LIVE_EDGE_SEGMENTS:]) + PRIME_SECONDS if durs else 30.0
        self._refresh_title()
        return text, self.url

    def now(self) -> tuple[Optional[str], Optional[str]]:
        """(title, art) for the audio being heard now."""
        return self.schedule.at(time.time() - (self.delay or 0.0))

    def key(self, uri: str) -> bytes:
        ch = self.channel

        async def get(client):
            return await (await client.get_stream(ch.type, ch.id)).get_key(BITRATE)
        return self.bridge.call(get)

    def _refresh_title(self) -> None:
        now = time.monotonic()
        if now < self._next_title:
            return
        self._next_title = now + NOW_PLAYING_SECONDS
        try:
            np = self.bridge.call(lambda c: c.get_now_playing(self.channel.id))
            started = _epoch(getattr(np, "started_at", None)) if np is not None else None
            self.schedule.add(started if started is not None else time.time(),
                              now_playing_title(np), now_playing_art(np))
        except Exception as exc:   # track info must never stop the audio
            log.debug("%s: now playing failed: %s", self.channel.title, exc)


# ---- Xtra channels ----------------------------------------------------------------
class TrackFetcher(hls.Fetcher):
    """One Xtra track: playlist, key and segments all through aiosxm."""

    def __init__(self, bridge: Bridge, channel: ChannelInfo, track) -> None:
        self.bridge = bridge
        self.channel = channel
        self.track = track
        self.url = f"{_HOST}/xtra/{channel.id}/{track.id}/playlist.m3u8"

    def _stream(self, client):
        return client.get_stream(self.channel.type, self.channel.id)

    def playlist(self, url: str) -> tuple[str, str]:
        async def get(client):
            return await (await self._stream(client)).get_track_playlist(self.track, _KEY, BITRATE)
        return self.bridge.call(get), self.url

    def key(self, uri: str) -> bytes:
        async def get(client):
            return await (await self._stream(client)).get_track_key(self.track)
        return self.bridge.call(get)

    def segment(self, url: str, stop: threading.Event) -> Optional[bytes]:
        name = url.rsplit("/", 1)[-1]

        async def get(client):
            return await (await self._stream(client)).get_track_segment(self.track, name, BITRATE)
        for attempt in range(3):
            try:
                return self.bridge.call(get)
            except Exception as exc:
                log.warning("%s: Xtra segment %s failed: %s", self.channel.title, name, exc)
                if stop.wait(1.0 + attempt):
                    return None
        return None


def _forget_stream(client, channel: ChannelInfo) -> None:
    """Drop aiosxm's cached tune for an Xtra channel, so the next get_stream re-tunes.

    aiosxm keeps one stream per channel for the client's whole life and only
    re-tunes when a *live* master URL is about to expire. Xtra track URLs are
    signed for about an hour and never checked, so a viewer coming back later got
    the old queue and every track failed with "403 expired token".
    """
    streams = getattr(client, "_streams", None)
    if isinstance(streams, dict):
        streams.pop((channel.type, channel.id), None)


class TrackQueue:
    """Hands out an Xtra channel's tracks one at a time, refilling and never repeating."""

    def __init__(self, bridge: Bridge, channel: ChannelInfo) -> None:
        self.bridge = bridge
        self.channel = channel
        self._pending: collections.deque = collections.deque()
        self._recent: collections.deque = collections.deque(maxlen=RECENT_TRACKS)
        self._started = False

    def next(self):
        for _ in range(4):
            if self._pending:
                track = self._pending.popleft()
                self._recent.append(track.id)
                return track
            ch, first = self.channel, not self._started

            async def fill(client):
                if first:
                    _forget_stream(client, ch)   # a fresh tune: signed URLs that work now
                stream = await client.get_stream(ch.type, ch.id)
                return list(stream.tracks) if first else await stream.next_tracks()
            self._started = True
            batch = self.bridge.call(fill)
            seen = set(self._recent) | {t.id for t in self._pending}
            self._pending.extend(t for t in batch if t.url and t.id not in seen)
        raise hls.HlsError(f"{self.channel.title}: SiriusXM sent no new tracks")

    def restart(self) -> None:
        """Throw away the queued tracks and tune again (their URLs may have expired)."""
        self._pending.clear()
        self._started = False


# ---- the source RadioSource reads ------------------------------------------------
def open_source(url: str, bridge: Optional[Bridge] = None) -> "SxmSource":
    bridge = bridge or Bridge.get()
    return SxmSource(bridge, resolve(channel_spec(url), bridge))


class SxmSource:
    def __init__(self, bridge: Bridge, channel: ChannelInfo) -> None:
        self.bridge = bridge
        self.channel = channel
        self.art_url: Optional[str] = None   # the current song's album art, None when there is none
        self._now: Callable[[], tuple] = lambda: (None, None)

    def now(self) -> tuple[Optional[str], Optional[str]]:
        """(title, album art URL) for the audio being heard right now."""
        return self._now()

    def chunks(self, stop: threading.Event) -> Iterator[tuple[bytes, Optional[str]]]:
        """(decrypted AAC, title or None), forever, until ``stop`` or an error."""
        if self.channel.is_live:
            yield from self._live(stop)
        else:
            yield from self._xtra(stop)

    def _live(self, stop: threading.Event):
        fetcher = LiveFetcher(self.bridge, self.channel)
        self._now = fetcher.now
        for body, _ in hls.segments(fetcher.url, stop, fetcher):
            title, self.art_url = fetcher.now()
            yield body, title

    def _xtra(self, stop: threading.Event):
        queue = TrackQueue(self.bridge, self.channel)
        pacer = hls.Pacer()
        schedule = self.schedule = Schedule()
        self._now = lambda: schedule.at(time.monotonic())
        failures = 0
        while not stop.is_set():
            track = queue.next()
            title = f"{track.artist} - {track.title}" if track.artist and track.title else (track.title or None)
            log.debug("%s: Xtra track %r", self.channel.title, title)
            fetcher = TrackFetcher(self.bridge, self.channel, track)
            art = track_art(track)
            # The pacer's clock is when the audio fetched so far runs out: this track starts then.
            schedule.add(max(pacer.clock, time.monotonic()) + PRIME_SECONDS, title, art)
            played = False
            try:
                for body, _ in hls.segments(fetcher.url, stop, fetcher, pacer=pacer,
                                            skip_seconds=track.start_offset):
                    played = True
                    now_title, self.art_url = self.now()
                    yield body, now_title
            except EOFError:
                pass   # the track ended: on to the next one
            except Exception as exc:
                log.warning("%s: Xtra track %r failed: %s", self.channel.title, title, exc)
            failures = 0 if played else failures + 1
            if not played:
                queue.restart()
            if failures >= MAX_TRACK_FAILURES:
                raise hls.HlsError(f"{failures} SiriusXM Xtra tracks in a row would not play")
