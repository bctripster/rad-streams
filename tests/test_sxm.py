"""SiriusXM (sxm:) stations and AES-128 HLS, with a fake aiosxm client."""
import asyncio
import base64
import collections
import json
import threading
from dataclasses import dataclass, field
from typing import Optional

import pytest
from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from rs import hls, sxm, validate
from rs.config import check_station

KEY = bytes(range(16))
ADTS = b"\xff\xf1\x50\x80" + bytes(200)       # looks like AAC to _sniff_format


def encrypt(data: bytes, key: bytes, iv: bytes) -> bytes:
    p = padding.PKCS7(128).padder()
    padded = p.update(data) + p.finalize()
    e = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
    return e.update(padded) + e.finalize()


# ---- AES-128 in the HLS client ---------------------------------------------------------
def test_key_lines_are_parsed_per_segment():
    pl = hls.parse_playlist(
        "#EXTM3U\n#EXT-X-TARGETDURATION:10\n#EXT-X-MEDIA-SEQUENCE:7\n"
        '#EXT-X-KEY:METHOD=AES-128,URI="key/1",IV=0x000102030405060708090a0b0c0d0e0f\n'
        "#EXTINF:10,\na.aac\n#EXT-X-KEY:METHOD=NONE\n#EXTINF:10,\nb.aac\n", "http://h/x/m.m3u8")
    a, b = pl.segments
    assert a.key_uri == "http://h/x/key/1" and a.iv == bytes(range(16))
    assert b.key_uri is None and pl.encrypted and pl.unsupported_key is None


def test_sample_aes_is_refused(monkeypatch):
    text = "#EXTM3U\n#EXT-X-TARGETDURATION:10\n#EXT-X-KEY:METHOD=SAMPLE-AES,URI=\"k\"\n#EXTINF:10,\na.aac\n"
    monkeypatch.setattr(hls, "_get_text", lambda url: (text, url))
    with pytest.raises(hls.HlsError, match="SAMPLE-AES"):
        hls.open_media_playlist("http://h/m.m3u8")


class DictFetcher(hls.Fetcher):
    def __init__(self, text, files):
        self.text, self.files, self.keys_fetched = text, files, 0

    def playlist(self, url):
        return self.text, "http://h/m.m3u8"

    def segment(self, url, stop):
        return self.files[url]

    def key(self, uri):
        self.keys_fetched += 1
        return KEY


def test_default_key_fetch(monkeypatch):
    from rs.net import Fetched
    monkeypatch.setattr(hls.net, "fetch_limited", lambda url, *a, **k: Fetched(200, url, KEY))
    assert hls.Fetcher().key("https://h/key") == KEY


def test_segments_are_decrypted_with_sequence_iv():
    # No IV attribute: the IV is the media sequence number, as the HLS spec says.
    text = ("#EXTM3U\n#EXT-X-TARGETDURATION:1\n#EXT-X-MEDIA-SEQUENCE:5\n"
            '#EXT-X-KEY:METHOD=AES-128,URI="sxm-key"\n'
            "#EXTINF:1,\na.aac\n#EXTINF:1,\nb.aac\n#EXT-X-ENDLIST\n")
    files = {"http://h/a.aac": encrypt(b"first" + ADTS, KEY, (5).to_bytes(16, "big")),
             "http://h/b.aac": encrypt(b"second" + ADTS, KEY, (6).to_bytes(16, "big"))}
    f = DictFetcher(text, files)
    got = []
    with pytest.raises(EOFError):
        for body, _ in hls.segments("http://h/m.m3u8", threading.Event(), f):
            got.append(body)
    assert got == [b"first" + ADTS, b"second" + ADTS]
    assert f.keys_fetched == 1   # cached per key URI


def test_skip_seconds_starts_mid_track():
    text = ("#EXTM3U\n#EXT-X-TARGETDURATION:1\n" + "".join(f"#EXTINF:1,\n{i}.aac\n" for i in range(4))
            + "#EXT-X-ENDLIST\n")
    files = {f"http://h/{i}.aac": bytes([i]) for i in range(4)}
    got = []
    with pytest.raises(EOFError):
        for body, _ in hls.segments("u", threading.Event(), DictFetcher(text, files), skip_seconds=2.5):
            got.append(body)
    assert got == [b"\x02", b"\x03"]


# ---- the fake aiosxm --------------------------------------------------------------------
@dataclass
class FakeChannel:
    id: str
    type: str
    title: str
    channel_number: Optional[str] = None
    title_short: Optional[str] = None
    unentitled: bool = False

    def image_url(self, *a, **k):
        return f"https://img/{self.id}.png"


@dataclass
class FakeTrack:
    id: str
    title: str
    artist: Optional[str] = None
    url: Optional[str] = "https://cdn/t.m3u8"
    start_offset: float = 0.0


@dataclass
class FakeNowPlaying:
    artist: Optional[str] = None
    title: Optional[str] = None
    show: Optional[str] = None
    is_ad: bool = False
    started_at: Optional[str] = "2020-01-01T00:00:00Z"


def track_playlist(n=2):
    return ("#EXTM3U\n#EXT-X-TARGETDURATION:1\n#EXT-X-KEY:METHOD=AES-128,URI=\"sxm-key\",IV=0x"
            + "00" * 16 + "\n" + "".join(f"#EXTINF:0.01,\nseg{i}.aac\n" for i in range(n)) + "#EXT-X-ENDLIST\n")


@dataclass
class FakeStream:
    batches: list             # an Xtra channel's queue: [first tune's tracks, then each peek's]
    sent: list = field(default_factory=list)
    live_text: str = ""
    expired: tuple = ()       # track ids whose signed URLs have run out
    pos: int = 0              # SiriusXM's position in the queue (server side)
    _tune_source: Optional[dict] = None

    @property
    def tracks(self):
        return self._tune_source["streams"] if self._tune_source else self.batches[0]

    async def get_track_playlist(self, track, key_url, bitrate):
        if track.id in self.expired:
            raise RuntimeError("HTTP 403: expired token")
        return track_playlist()

    async def get_track_key(self, track):
        return KEY

    async def get_track_segment(self, track, name, bitrate):
        self.sent.append((track.id, name))
        return encrypt(ADTS, KEY, bytes(16))

    async def get_proxied_playlist(self, key_url, bitrate, absolute_segments, window):
        return self.live_text

    async def get_key(self, bitrate):
        return KEY


def token(n):
    raw = json.dumps({"xtra": {"sourceContextId": "wave#me"}, "n": n}).encode()
    return base64.b64encode(raw).decode().rstrip("=")


class FakeClient:
    """aiosxm's client, plus SiriusXM's Xtra endpoints as they behave for real."""

    def __init__(self, channels, stream, now=None):
        self.channels, self.stream, self.now = channels, stream, now
        self.calls = []

    async def get_channels(self):
        return self.channels

    async def get_stream(self, entity_type, entity_id):
        return self.stream

    async def get_now_playing(self, channel_id):
        return self.now

    async def request(self, method, url, json=None):
        st, ep = self.stream, url.rsplit("/", 1)[-1]
        self.calls.append(ep)
        if ep == "tuneSource":       # always starts the queue over
            st.pos = 0
        elif ep == "peek":           # one step on from the server's position, whatever the token
            assert json["sourceContextId"] == "wave#me"
            if st.pos + 1 >= len(st.batches):
                return {"streams": st.batches[st.pos], "sequenceToken": json["sequenceToken"]}
            st.pos += 1
        return {"streams": st.batches[st.pos], "sequenceToken": token(st.pos)}


class FakeBridge:
    def __init__(self, client):
        self.client = client

    def call(self, fn, timeout=None):
        return asyncio.run(fn(self.client))


CHANNELS = [FakeChannel("hits1", "channel-linear", "SiriusXM Hits 1", "2", "Hits 1"),
            FakeChannel("wave", "channel-xtra", "1st Wave Deep Cuts", "1125"),
            FakeChannel("pay", "channel-linear", "Premium Thing", "999", unentitled=True)]


def test_schedule_follows_the_audio():
    sch = sxm.Schedule()
    assert sch.at(5) == (None, None)
    sch.add(10, "A - One", "a.jpg")
    sch.add(20, "B - Two", "b.jpg")
    sch.add(25, "B - Two", "b.jpg")          # the same song again: ignored
    sch.add(15, None, None)                  # an ad break, learned late
    assert sch.at(9) == (None, None) and sch.at(12) == ("A - One", "a.jpg")
    assert sch.at(16) == (None, None) and sch.at(30) == ("B - Two", "b.jpg")
    assert len(sch._items) == 3


def test_live_titles_wait_for_the_audio(monkeypatch):
    text = ("#EXTM3U\n#EXT-X-TARGETDURATION:10\n" + "#EXTINF:10,\nhttps://cdn/s.aac\n" * 5)
    now = 1_000_000.0
    monkeypatch.setattr(sxm.time, "time", lambda: now)
    np = FakeNowPlaying("A", "Song", started_at=None)
    bridge = FakeBridge(FakeClient(CHANNELS, FakeStream([[]], live_text=text), np))
    f = sxm.LiveFetcher(bridge, sxm.resolve("2", bridge))
    f.playlist("x")
    assert f.delay == 30 + sxm.PRIME_SECONDS      # 3 segments behind the live edge, plus the buffer
    assert f.now() == (None, None)                # SiriusXM's song hasn't reached our audio yet
    now += 40
    assert f.now() == ("A - Song", None)


def test_find_channel_by_number_id_and_name():
    f = sxm.find_channel
    assert f(CHANNELS, "2").id == "hits1"
    assert f(CHANNELS, "#1125").id == "wave"
    assert f(CHANNELS, "hits1").id == "hits1"
    assert f(CHANNELS, "siriusxm hits 1").id == "hits1"
    assert f(CHANNELS, "Hits 1").id == "hits1"
    assert f(CHANNELS, "1st wave deep-cuts").id == "wave"
    assert f(CHANNELS, "Nope") is None


def test_resolve_reports_unknown_and_unentitled_channels():
    bridge = FakeBridge(FakeClient(CHANNELS, None))
    info = sxm.resolve("Hits 1", bridge)
    assert info.is_live and info.label() == "SiriusXM Hits 1 (ch 2, live)"
    assert not sxm.resolve("1125", bridge).is_live
    with pytest.raises(ValueError):
        sxm.resolve("Nope", bridge)
    with pytest.raises(sxm.SxmUnavailable):
        sxm.resolve("999", bridge)


def test_now_playing_titles():
    t = sxm.now_playing_title
    assert t(FakeNowPlaying("Justice, The Weeknd", "My Only Vice")) == "Justice, The Weeknd - My Only Vice"
    assert t(FakeNowPlaying("@SiriusXMHits1", "@SiriusXMHits1", "Morning Show")) == "Morning Show"
    assert t(FakeNowPlaying("@SiriusXMHits1", "@SiriusXMHits1")) is None
    assert t(FakeNowPlaying("A", "B", is_ad=True)) is None
    assert t(None) is None


def test_xtra_plays_tracks_back_to_back_without_repeats():
    a, b, c = FakeTrack("a", "One", "X"), FakeTrack("b", "Two", "Y"), FakeTrack("c", "Three", "Z")
    # The next batch starts with the track already played, as SiriusXM does.
    stream = FakeStream([[a, b], [b, c]])
    bridge = FakeBridge(FakeClient(CHANNELS, stream))
    src = sxm.SxmSource(bridge, sxm.resolve("1125", bridge))
    stop = threading.Event()
    n = 0
    for body, _ in src.chunks(stop):
        assert body == ADTS
        n += 1
        if n == 6:
            break
    assert [t for t, _ in stream.sent] == ["a", "a", "b", "b", "c", "c"]
    # Each title is scheduled for when its track's audio starts, in order.
    assert [i[0] for i in src.schedule._items] == ["X - One", "Y - Two", "Z - Three"]
    times = src.schedule._times
    assert times == sorted(times) and src.now()[0] in ("X - One", "Y - Two", "Z - Three")


def test_xtra_gives_up_when_no_new_tracks():
    a = FakeTrack("a", "One", "X")
    stream = FakeStream([[a]])
    bridge = FakeBridge(FakeClient(CHANNELS, stream))
    src = sxm.SxmSource(bridge, sxm.resolve("1125", bridge))
    with pytest.raises(hls.HlsError, match="no new tracks"):
        for _ in src.chunks(threading.Event()):
            pass


@pytest.fixture(autouse=True)
def _xtra_uses_the_fake_stream(monkeypatch):
    monkeypatch.setattr(sxm, "_track_stream", lambda client, channel: client.stream)


def _launch(stream, n_chunks):
    """One viewer: play n_chunks (each fake track is 2), return the track ids heard."""
    client = FakeClient(CHANNELS, stream)
    bridge = FakeBridge(client)
    src = sxm.SxmSource(bridge, sxm.resolve("1125", bridge))
    stream.sent.clear()
    for i, _ in enumerate(src.chunks(threading.Event()), 1):
        if i == n_chunks:
            break
    return [t for t, _ in stream.sent][::2], client.calls


def _tracks(names):
    return [FakeTrack(x, x.upper()) for x in names]


def test_xtra_continues_past_the_first_three_tracks():
    a, b, c, d, e = _tracks("abcde")
    heard, calls = _launch(FakeStream([[a, b, c], [d], [e]]), 10)
    assert heard == ["a", "b", "c", "d", "e"]
    assert calls == ["tuneSource", "peek", "peek"]


def test_xtra_launch_carries_on_from_last_time():
    a, b, c, d, e = _tracks("abcde")
    stream = FakeStream([[a, b, c], [d], [e]])
    assert _launch(stream, 2)[0] == ["a"]
    heard, calls = _launch(stream, 2)        # no tune: that would start the queue over
    assert heard == ["d"] and calls == ["peek"]
    assert _launch(stream, 2)[0] == ["e"]


def test_xtra_bad_saved_token_starts_over(tmp_path):
    sxm.History("wave").save("not-a-token")
    a, b = _tracks("ab")
    heard, calls = _launch(FakeStream([[a], [b]]), 2)
    assert heard == ["a"] and calls == ["tuneSource"]


def test_xtra_failed_track_is_replaced_by_a_fresh_one():
    a, b, c = _tracks("abc")
    heard, _ = _launch(FakeStream([[a, b], [c]], expired=("a", "b")), 2)
    assert heard == ["c"]      # not b: queued with a, its URL may be just as stale


def test_history_file_survives_bad_contents(tmp_path):
    path = tmp_path / "h.json"
    path.write_text("not json")
    sxm.History("wave", str(path)).save("t1")
    assert sxm.History("wave", str(path)).token == "t1"
    assert sxm.History("other", str(path)).token is None


def test_live_channel_decrypts_and_titles(monkeypatch):
    text = ("#EXTM3U\n#EXT-X-TARGETDURATION:1\n#EXT-X-MEDIA-SEQUENCE:1\n"
            '#EXT-X-KEY:METHOD=AES-128,URI="sxm-key"\n'
            "#EXTINF:1,\nhttps://cdn/s1.aac\n#EXTINF:1,\nhttps://cdn/s2.aac\n")
    stream = FakeStream([[]], live_text=text)
    bridge = FakeBridge(FakeClient(CHANNELS, stream, FakeNowPlaying("A", "Song")))
    monkeypatch.setattr(hls, "_get_segment",
                        lambda url, stop: encrypt(ADTS, KEY, int(url[-5]).to_bytes(16, "big")))
    src = sxm.SxmSource(bridge, sxm.resolve("2", bridge))
    out = []
    for body, title in src.chunks(threading.Event()):
        out.append((body, title))
        if len(out) == 2:
            break
    assert out == [(ADTS, "A - Song")] * 2


# ---- login, config, validation ----------------------------------------------------------
def test_credentials_file(tmp_path, monkeypatch):
    monkeypatch.delenv("SXM_USERNAME", raising=False)
    monkeypatch.delenv("SXM_PASSWORD", raising=False)
    monkeypatch.setattr(sxm, "_data_dir", str(tmp_path))
    with pytest.raises(sxm.SxmUnavailable, match="no SiriusXM login"):
        sxm.load_credentials()
    (tmp_path / "siriusxm.env").write_text("# login\nSXM_USERNAME=me@example.com\nSXM_PASSWORD='p=w'\n")
    assert sxm.load_credentials() == ("me@example.com", "p=w")


def test_missing_library_is_explained(tmp_path, monkeypatch):
    monkeypatch.setattr(sxm, "_data_dir", str(tmp_path))
    monkeypatch.setitem(__import__("sys").modules, "aiosxm", None)
    with pytest.raises(sxm.SxmUnavailable, match="isn't installed"):
        sxm._import_aiosxm()


def test_station_table_accepts_sxm_urls():
    st, err = check_station("Hits 1", "sxm:Hits 1", "Theme: Space")
    assert err is None and st.stream_url == "sxm:Hits 1"
    assert check_station("X", "sxm:", "Seattle")[1][0] == "url"
    assert check_station("X", "ftp://x", "Seattle")[1][0] == "url"


def test_validate_reports_sxm_problems(monkeypatch):
    def no_login(url, bridge=None):
        raise sxm.SxmUnavailable("no SiriusXM login")
    monkeypatch.setattr(sxm, "open_source", no_login)
    out = validate.check_stream("sxm:2", "Hits 1")
    assert not out["reachable"] and "no SiriusXM login" in out["error"]


def test_validate_reads_a_title(monkeypatch):
    class Src:
        channel = sxm.ChannelInfo("hits1", "channel-linear", "SiriusXM Hits 1", "2", None)

        def chunks(self, stop):
            yield ADTS, "A - Song"
    monkeypatch.setattr(sxm, "open_source", lambda url, bridge=None: Src())
    out = validate.check_stream("sxm:2", "Hits 1")
    assert out["reachable"] and out["title"] == "A - Song"
    assert out["content_type"] == "SiriusXM SiriusXM Hits 1 (ch 2, live)"


# ---- album art, logos ---------------------------------------------------------------------
import io  # noqa: E402
import time  # noqa: E402

from PIL import Image  # noqa: E402

from rs import art, cleanup, render  # noqa: E402
from rs.channels import guide_about  # noqa: E402
from rs.config import RenderSettings, Station  # noqa: E402


def png(color=(200, 40, 40), size=(64, 64)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "PNG")
    return buf.getvalue()


def Resp(content):
    """What net.fetch_limited returns (it raises on HTTP errors itself)."""
    from rs.net import Fetched
    return Fetched(200, "https://img/x", content)


def test_art_is_cached_and_prepared(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(art.net, "fetch_limited", lambda url, *a, **k: calls.append(url) or Resp(png()))
    p1 = art.fetch("https://img/a.jpg", str(tmp_path))
    p2 = art.fetch("https://img/a.jpg", str(tmp_path))
    assert p1 == p2 and calls == ["https://img/a.jpg"]
    bg = art.backdrop(p1, (320, 180))
    assert bg.size == (320, 180) and bg.mode == "RGB"
    assert max(bg.getpixel((160, 90))) < 200 * art.BACKDROP_BRIGHTNESS + 30   # darkened
    cv = art.cover(p1, 50)
    assert cv.size == (50, 50) and cv.getpixel((0, 0))[3] == 0 and cv.getpixel((25, 25))[3] == 255
    assert art.channel_backdrop(p1, (320, 180)).size == (320, 180)


def test_bad_art_is_skipped(tmp_path, monkeypatch):
    monkeypatch.setattr(art.net, "fetch_limited", lambda url, *a, **k: Resp(b"not an image"))
    assert art.fetch("https://img/x.jpg", str(tmp_path)) is None


def test_cleanup_drops_old_art(tmp_path):
    d = tmp_path / "art"
    d.mkdir()
    old, new = d / "old.img", d / "new.img"
    old.write_bytes(b"x")
    new.write_bytes(b"x")
    past = time.time() - 40 * 86400
    import os
    os.utime(old, (past, past))
    cleanup.sweep(str(tmp_path))
    assert not old.exists() and new.exists()


def test_panel_makes_room_for_the_cover():
    fonts = render.Fonts(1080)
    info = render.PanelInfo("Nitro", "SiriusXM", title="Kiss - Detroit Rock City", themed=True)
    plain = render.build_panel(info, fonts, 1920, (255, 0, 0, 255))
    cov = Image.new("RGBA", (200, 200), (0, 255, 0, 255))
    with_cover = render.build_panel(
        render.PanelInfo("Nitro", "SiriusXM", title="Kiss - Detroit Rock City", themed=True,
                         cover_key="u", cover=cov), fonts, 1920, (255, 0, 0, 255))
    assert with_cover.width > plain.width + 200 and with_cover.height >= 200
    assert info.key() != render.PanelInfo("Nitro", "SiriusXM", title="Kiss - Detroit Rock City",
                                          themed=True, cover_key="u", cover=cov).key()


def test_blank_city_means_album_art_for_sxm_only():
    st, err = check_station("Nitro", "sxm:Nitro", "")
    assert err is None and st.album_art and guide_about(st) == "SiriusXM"
    assert not check_station("Nitro", "sxm:Nitro", "Theme: Rock")[0].album_art
    assert check_station("KEXP", "https://x/stream", "")[1][0] == "city"


def test_xtra_and_live_publish_album_art(monkeypatch):
    class ArtTrack(FakeTrack):
        def image_url(self, w=300, h=300):
            return f"https://img/{self.id}.jpg"
    a, b = ArtTrack("a", "One", "X"), ArtTrack("b", "Two", "Y")
    stream = FakeStream([[a, b], [b]])
    bridge = FakeBridge(FakeClient(CHANNELS, stream))
    src = sxm.SxmSource(bridge, sxm.resolve("1125", bridge))
    n = 0
    for _ in src.chunks(threading.Event()):
        n += 1
        if n == 3:
            break
    assert src.schedule._items == [("X - One", "https://img/a.jpg"), ("Y - Two", "https://img/b.jpg")]

    class ArtNow(FakeNowPlaying):
        def image_url(self, w=300, h=300):
            return None if self.is_ad else "https://img/cut.jpg"
    assert sxm.now_playing_art(ArtNow("A", "B")) == "https://img/cut.jpg"
    assert sxm.now_playing_art(ArtNow("A", "B", is_ad=True)) is None


def test_station_follows_the_album_art(tmp_path, monkeypatch):
    from rs.station import StationRunner
    monkeypatch.setattr(art.net, "fetch_limited",
                        lambda url, *a, **k: Resp(png((0, 0, 255) if "song" in url else (0, 255, 0))))
    settings = RenderSettings(data_dir=str(tmp_path), width=320, height=180)
    runner = StationRunner(Station("Nitro", "sxm:Nitro", ""), settings, str(tmp_path / "out.ts"))
    runner.started_at = time.monotonic() - 60          # past the splash
    runner.radio.sxm_channel = sxm.ChannelInfo("wave", "channel-xtra", "Nitro", "1049",
                                               "https://img/tile.png", "https://img/chan-bg.png")
    runner._update_art()                                 # no song art yet: the channel's art
    assert runner._bg_url == "https://img/chan-bg.png" and runner._cover_pair[0] == "https://img/tile.png"
    runner.radio.art_url = "https://img/song.jpg"
    runner._update_art()
    assert runner._bg_url == "https://img/song.jpg" and runner._cover_pair[0] == "https://img/song.jpg"
    runner._advance_photo(time.monotonic())
    assert runner.comp.current is runner._art_bg and not runner.comp.on_splash
    info = runner.panel_info()
    assert info.themed and info.cover is not None and info.cover_key == "https://img/song.jpg"


def test_sync_saves_sxm_logos(tmp_path, monkeypatch):
    import rs.net as net
    monkeypatch.setattr(net, "fetch_limited", lambda url, *a, **k: Resp(png()))
    st = Station("Nitro", "sxm:Nitro", "")
    own = Station("Hits", "sxm:2", "", logo_url="https://mine/logo.png")
    plain = Station("KEXP", "https://x/s", "Seattle")
    asked = []

    def resolver(specs):
        asked.append(specs)
        return {"Nitro": sxm.ChannelInfo("n", "channel-xtra", "Nitro", "1049", "https://img/t.png")}
    assert sxm.save_logos([st, own, plain], str(tmp_path), resolver) == []
    assert st.logo_url == str(tmp_path / f"rad-streams-sxm-{st.station_id}.png")
    assert own.logo_url == "https://mine/logo.png" and plain.logo_url is None
    with Image.open(st.logo_url) as im:
        assert im.format == "PNG"
    st2 = Station("Nitro", "sxm:Nitro", "")
    sxm.save_logos([st2], str(tmp_path), resolver)     # fresh file: no sign-in
    assert len(asked) == 1 and st2.logo_url == st.logo_url


def test_sync_logo_problems_are_warnings(tmp_path):
    def broken(specs):
        raise sxm.SxmUnavailable("no SiriusXM login")
    st = Station("Nitro", "sxm:Nitro", "")
    warnings = sxm.save_logos([st], str(tmp_path), broken)
    assert warnings and "no SiriusXM login" in warnings[0] and st.logo_url is None
