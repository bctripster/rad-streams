"""Minimal live HLS audio client (``.m3u8`` radio streams).

Follows a master playlist to one audio variant, polls the media playlist,
and yields each new segment's bytes in order, with any track title found in
the playlist (``#EXTINF:...,title="...",artist="..."`` as Triton/StreamTheWorld
and others send) or in the segment's ID3 tag (packed AAC). The caller feeds
the bytes to the same ffmpeg decoder used for Icecast streams.

AES-128 encrypted segments (#EXT-X-KEY:METHOD=AES-128) are decrypted when
the ``cryptography`` package is available (Dispatcharr ships it). Not
supported: SAMPLE-AES, fMP4 (#EXT-X-MAP) and byte-range (#EXT-X-BYTERANGE)
streams.

Playlists, keys and segments are fetched over plain HTTP unless the caller
passes a ``Fetcher``: SiriusXM (rs/sxm.py) uses that to sign its requests.
"""
from __future__ import annotations

import logging
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Iterator, Optional
from urllib.parse import urljoin

import requests

from . import net

log = logging.getLogger("rad_streams.hls")

LIVE_EDGE_SEGMENTS = 3   # start this many segments behind the newest one


def is_hls(url: str, content_type: str = "") -> bool:
    ct = (content_type or "").split(";")[0].strip().lower()
    return (url.lower().split("?")[0].endswith(".m3u8")
            or ct in ("application/vnd.apple.mpegurl", "application/x-mpegurl"))


def looks_like_hls(text: str) -> bool:
    """A playlist body that is HLS rather than a plain .m3u list of streams."""
    return text.lstrip().startswith("#EXTM3U") and ("#EXT-X-TARGETDURATION" in text
                                                    or "#EXT-X-STREAM-INF" in text)


@dataclass
class Segment:
    seq: int
    url: str
    duration: float
    title: Optional[str] = None
    key_uri: Optional[str] = None    # AES-128 key for this segment, None when clear
    iv: Optional[bytes] = None       # explicit IV; None means "the sequence number"


@dataclass
class Playlist:
    variants: list[tuple[int, str]] = field(default_factory=list)   # (bandwidth, url)
    audio_variants: list[tuple[int, str]] = field(default_factory=list)   # the ones without video
    segments: list[Segment] = field(default_factory=list)
    target: float = 6.0
    ended: bool = False
    encrypted: bool = False
    unsupported_key: Optional[str] = None   # an encryption method we can't decrypt
    fmp4: bool = False
    byterange: bool = False


# Codec names that mean a variant carries video (H.264, HEVC, VP9, AV1, Dolby Vision).
_VIDEO_CODEC = re.compile(r"\b(avc[13]|hvc1|hev1|vp0?9|av01|dvh[1e])", re.I)


def _is_audio_only(stream_inf: str) -> bool:
    """True when an #EXT-X-STREAM-INF line describes a variant with no video."""
    if "RESOLUTION=" in stream_inf.upper():
        return False
    m = re.search(r'CODECS="([^"]*)"', stream_inf, re.I)
    # No CODECS and no RESOLUTION: nothing says it has video (the usual radio case).
    return not (m and _VIDEO_CODEC.search(m.group(1)))


_ATTR = re.compile(r'([A-Za-z_-]+)\s*=\s*"((?:[^"\\]|\\.)*)"')
_KEY_ATTR = re.compile(r'([A-Z0-9-]+)=("[^"]*"|[^,]*)')


def _key_attrs(line: str) -> dict:
    """``#EXT-X-KEY:METHOD=AES-128,URI="k",IV=0x..`` -> {"METHOD": ..., "URI": ..., "IV": ...}."""
    body = line.split(":", 1)[1] if ":" in line else ""
    return {k.upper(): v.strip().strip('"') for k, v in _KEY_ATTR.findall(body)}


def _parse_iv(text: str) -> Optional[bytes]:
    text = (text or "").strip()
    if not text.lower().startswith("0x"):
        return None
    try:
        return bytes.fromhex(text[2:].rjust(32, "0"))[-16:]
    except ValueError:
        return None


def extinf_title(info: str) -> Optional[str]:
    """Title from the part of an #EXTINF line after the duration.

    Handles ``title="Song",artist="Band"`` attributes and plain ``Band - Song``.
    """
    rest = info.split(",", 1)[1].strip() if "," in info else ""
    if not rest:
        return None
    attrs = {k.lower(): v.strip() for k, v in _ATTR.findall(rest)}
    if attrs:
        title, artist = attrs.get("title", ""), attrs.get("artist", "")
        if title and artist:
            return f"{artist} - {title}"
        return title or artist or None
    return rest


def parse_playlist(text: str, base: str) -> Playlist:
    pl = Playlist()
    if not text.lstrip().startswith("#EXTM3U"):
        raise ValueError("not an HLS playlist")
    seq = 0
    key_uri: Optional[str] = None
    key_iv: Optional[bytes] = None
    pending_dur, pending_title, pending_bw = None, None, None
    pending_audio = False
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#EXT-X-STREAM-INF"):
            m = re.search(r"BANDWIDTH=(\d+)", line)
            pending_bw = int(m.group(1)) if m else 0
            pending_audio = _is_audio_only(line)
        elif line.startswith("#EXT-X-MEDIA-SEQUENCE:"):
            seq = int(line.split(":", 1)[1])
        elif line.startswith("#EXT-X-TARGETDURATION:"):
            pl.target = float(line.split(":", 1)[1])
        elif line.startswith("#EXT-X-ENDLIST"):
            pl.ended = True
        elif line.startswith("#EXT-X-KEY"):
            attrs = _key_attrs(line)
            method = attrs.get("METHOD", "").upper()
            if method in ("", "NONE"):
                key_uri, key_iv = None, None
            else:
                pl.encrypted = True
                if method != "AES-128" or not attrs.get("URI"):
                    pl.unsupported_key = method or "unknown"
                key_uri = urljoin(base, attrs.get("URI", ""))
                key_iv = _parse_iv(attrs.get("IV", ""))
        elif line.startswith("#EXT-X-MAP"):
            pl.fmp4 = True
        elif line.startswith("#EXT-X-BYTERANGE"):
            pl.byterange = True
        elif line.startswith("#EXTINF:"):
            info = line[len("#EXTINF:"):]
            try:
                pending_dur = float(info.split(",", 1)[0])
            except ValueError:
                pending_dur = pl.target
            pending_title = extinf_title(info)
        elif not line.startswith("#"):
            url = urljoin(base, line)
            if pending_bw is not None:
                pl.variants.append((pending_bw, url))
                if pending_audio:
                    pl.audio_variants.append((pending_bw, url))
                pending_bw = None
            else:
                pl.segments.append(Segment(seq, url, pending_dur or pl.target, pending_title,
                                           key_uri, key_iv))
                seq += 1
                pending_dur, pending_title = None, None
    return pl


# ---- ID3 (packed audio segments carry their metadata in an ID3v2 header) ----
def _syncsafe(b: bytes) -> int:
    return (b[0] << 21) | (b[1] << 14) | (b[2] << 7) | b[3]


def _id3_text(payload: bytes) -> str:
    if not payload:
        return ""
    enc, data = payload[0], payload[1:]
    codec = {0: "latin-1", 1: "utf-16", 2: "utf-16-be", 3: "utf-8"}.get(enc, "latin-1")
    try:
        return data.decode(codec).strip("\x00 ").replace("\x00", " / ")
    except UnicodeDecodeError:
        return ""


def split_id3(data: bytes) -> tuple[dict, bytes]:
    """Strip a leading ID3v2 tag. Returns ({frame id: text}, remaining bytes)."""
    if len(data) < 10 or data[:3] != b"ID3":
        return {}, data
    version, flags = data[3], data[5]
    size = _syncsafe(data[6:10])
    end = 10 + size + (10 if flags & 0x10 else 0)
    frames: dict = {}
    pos = 10
    while pos + 10 <= min(end, len(data)):
        fid = data[pos:pos + 4]
        if not fid.strip(b"\x00"):
            break
        fsize = _syncsafe(data[pos + 4:pos + 8]) if version == 4 else int.from_bytes(data[pos + 4:pos + 8], "big")
        payload = data[pos + 10:pos + 10 + fsize]
        name = fid.decode("latin-1", "replace")
        if name.startswith("T") and name != "TXXX":
            frames[name] = _id3_text(payload)
        elif name == "TXXX":
            text = _id3_text(payload)
            desc, _, value = text.partition(" / ")
            frames[f"TXXX:{desc}"] = value
        pos += 10 + fsize
    return frames, data[end:]


def id3_title(frames: dict) -> Optional[str]:
    title, artist = frames.get("TIT2", ""), frames.get("TPE1", "")
    if title and artist:
        return f"{artist} - {title}"
    return title or artist or frames.get("TXXX:StreamTitle") or None


# ---- the client --------------------------------------------------------------
class HlsError(Exception):
    pass


def decrypt_aes128(data: bytes, key: bytes, iv: bytes) -> bytes:
    """AES-128-CBC with PKCS#7 padding, as HLS uses for whole segments."""
    try:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    except ImportError as exc:  # pragma: no cover - Dispatcharr ships cryptography
        raise HlsError("encrypted HLS needs the 'cryptography' package") from exc
    if len(key) != 16:
        raise HlsError(f"AES-128 key is {len(key)} bytes, expected 16")
    if not data or len(data) % 16:
        raise HlsError("encrypted segment is not a whole number of AES blocks")
    dec = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
    out = dec.update(data) + dec.finalize()
    pad = out[-1]
    if 1 <= pad <= 16 and out.endswith(bytes([pad]) * pad):
        out = out[:-pad]
    return out


def _can_decrypt() -> bool:
    try:
        import cryptography.hazmat.primitives.ciphers  # noqa: F401
        return True
    except ImportError:  # pragma: no cover
        return False


def _get_text(url: str) -> tuple[str, str]:
    # Capped: a URL ending .m3u8 that is really a live stream would never end.
    r = net.fetch_limited(url, net.MAX_HLS_PLAYLIST_BYTES, timeout=(8, 10), deadline=20.0)
    return r.text, r.url


class Fetcher:
    """Where playlists, keys and segments come from. The default is plain HTTP."""

    def playlist(self, url: str) -> tuple[str, str]:
        """(playlist text, final URL after redirects)."""
        return _get_text(url)

    def segment(self, url: str, stop: threading.Event) -> Optional[bytes]:
        """Segment bytes, or None when it can't be had (it is skipped)."""
        return _get_segment(url, stop)

    def key(self, uri: str) -> bytes:
        r = net.fetch_limited(uri, 4096, timeout=(8, 10), deadline=20.0)
        return r.content


class Pacer:
    """Real-time pacing for a VOD (ENDLIST) playlist.

    Shared across back-to-back playlists (SiriusXM Xtra tracks) so the next
    track starts where the last one left off instead of racing ahead again.
    """

    def __init__(self) -> None:
        self.clock = time.monotonic()


def open_media_playlist(url: str, fetcher: Optional[Fetcher] = None) -> tuple[str, Playlist]:
    """Resolve redirects and a master playlist to (media playlist URL, parsed)."""
    fetcher = fetcher or Fetcher()
    for _ in range(3):
        text, final = fetcher.playlist(url)
        pl = parse_playlist(text, final)
        if not pl.variants:
            if pl.unsupported_key:
                raise HlsError(f"{pl.unsupported_key} encrypted HLS streams are not supported")
            if pl.encrypted and not _can_decrypt():  # pragma: no cover
                raise HlsError("encrypted HLS needs the 'cryptography' package")
            if pl.fmp4:
                raise HlsError("fMP4 HLS streams are not supported")
            if pl.byterange:
                # Each "segment" is a slice of one big file; fetching by URL would
                # download the whole file again for every slice.
                raise HlsError("byte-range HLS streams are not supported")
            return final, pl
        # Prefer a variant without video, so a station that also offers a video
        # feed doesn't have us downloading it. Among those, the highest
        # bandwidth is still small for audio.
        url = max(pl.audio_variants or pl.variants)[1]
    raise HlsError("too many nested HLS playlists")


def segments(url: str, stop: threading.Event, fetcher: Optional[Fetcher] = None,
             pacer: Optional[Pacer] = None,
             skip_seconds: float = 0.0) -> Iterator[tuple[bytes, Optional[str]]]:
    """Yield (segment bytes without ID3, title or None) until ``stop`` is set.

    ``skip_seconds`` drops that much from the start of a VOD playlist (a
    SiriusXM Xtra track tuned mid-song).
    """
    fetcher = fetcher or Fetcher()
    pacer = pacer or Pacer()
    media_url, pl = open_media_playlist(url, fetcher)
    keys: dict[str, bytes] = {}
    last_seq = None
    stale_polls = 0
    while not stop.is_set():
        if pl.segments:
            newest = pl.segments[-1].seq
            if last_seq is None or newest < last_seq - LIVE_EDGE_SEGMENTS:
                # First look, or the media sequence restarted (encoder restart): go to the live edge.
                if last_seq is not None:
                    log.info("HLS media sequence restarted (%s -> %s)", last_seq, newest)
                start = 0 if pl.ended else max(0, len(pl.segments) - LIVE_EDGE_SEGMENTS)
                if pl.ended and skip_seconds > 0:
                    skipped = 0.0
                    while start < len(pl.segments) - 1 and skipped + pl.segments[start].duration <= skip_seconds:
                        skipped += pl.segments[start].duration
                        start += 1
                last_seq = pl.segments[start].seq - 1
        new = [s for s in pl.segments if last_seq is not None and s.seq > last_seq]
        for seg in new:
            if stop.is_set():
                return
            if pl.ended:
                # Not live: fetch no faster than it plays, keeping a few segments ahead.
                ahead = pacer.clock - time.monotonic()
                if ahead > LIVE_EDGE_SEGMENTS * pl.target and stop.wait(ahead - LIVE_EDGE_SEGMENTS * pl.target):
                    return
            body = fetcher.segment(seg.url, stop)
            last_seq = seg.seq
            if body is None:       # gone or failing: skip it rather than restart the session
                continue
            if seg.key_uri:
                if seg.key_uri not in keys:
                    keys[seg.key_uri] = fetcher.key(seg.key_uri)
                iv = seg.iv or seg.seq.to_bytes(16, "big")
                body = decrypt_aes128(body, keys[seg.key_uri], iv)
            frames, body = split_id3(body)
            pacer.clock = max(pacer.clock, time.monotonic()) + (seg.duration or pl.target)
            yield body, (id3_title(frames) or seg.title)
        if pl.ended and not new:
            raise EOFError("HLS playlist ended")
        stale_polls = 0 if new else stale_polls + 1
        if stale_polls > 6:
            raise HlsError("HLS playlist stopped updating")
        # Poll about every half target duration, as the HLS spec suggests.
        if stop.wait(max(1.0, pl.target / 2)):
            return
        text, final = fetcher.playlist(media_url)
        pl = parse_playlist(text, final)


def _get_segment(url: str, stop: threading.Event, tries: int = 3) -> Optional[bytes]:
    """Fetch one segment, retrying briefly. None if it can't be had."""
    for attempt in range(tries):
        try:
            r = net.fetch_limited(url, net.MAX_SEGMENT_BYTES, timeout=(8, 20), deadline=60.0,
                                  ok_statuses=(404, 410))
            if r.status_code in (404, 410):
                log.warning("HLS segment missing (%s): %s", r.status_code, url)
                return None
            return r.content
        except net.TooLarge as exc:
            # Not worth retrying: it would be just as large the second time.
            log.warning("HLS segment skipped (%s): %s", exc, url)
            return None
        except (requests.RequestException, TimeoutError) as exc:
            log.warning("HLS segment fetch failed (%s): %s", exc, url)
            if attempt == tries - 1 or stop.wait(1.0 + attempt):
                return None
    return None
