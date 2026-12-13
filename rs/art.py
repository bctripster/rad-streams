"""Album and channel art (SiriusXM): download, cache, and prepare for the screen.

* ``backdrop``: album art blown up to fill the frame, blurred and darkened,
  the "now playing" look. Blurring hides that album art is often ~600 px.
* ``channel_backdrop``: SiriusXM's own 16:9 channel artwork, darkened a little,
  for ad breaks and talk with no art.
* ``cover``: the album art, sharp, with rounded corners, for the text panel.

Downloads are cached under ``<cache>/art`` by URL and reused (each use
touches the file, so the daily cleanup only drops art nobody has shown lately).
"""
from __future__ import annotations

import hashlib
import io
import logging
import os
import time
from typing import Optional

from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageOps

from . import net

log = logging.getLogger("rad_streams.art")

ART_DIR = "art"
MAX_ART_BYTES = 10 * 1024 * 1024
MAX_ART_PIXELS = 40_000_000
BACKDROP_BRIGHTNESS = 0.55
CHANNEL_BRIGHTNESS = 0.8


def art_dir(cache_dir: str) -> str:
    return os.path.join(cache_dir, ART_DIR)


def fetch(url: str, cache_dir: str) -> Optional[str]:
    """Local path of the image at ``url``, downloading it once. None if it can't be had."""
    d = art_dir(cache_dir)
    path = os.path.join(d, hashlib.sha1(url.encode("utf-8")).hexdigest()[:20] + ".img")
    if os.path.isfile(path):
        try:
            os.utime(path)          # still in use: keep it through the cleanup
        except OSError:
            pass
        return path
    try:
        r = net.fetch_limited(url, MAX_ART_BYTES, timeout=(8, 15), deadline=30.0)
        with Image.open(io.BytesIO(r.content)) as im:
            if im.width * im.height > MAX_ART_PIXELS:
                raise ValueError(f"image too large ({im.width}x{im.height})")
            im.verify()
        os.makedirs(d, exist_ok=True)
        tmp = f"{path}.{os.getpid()}.tmp"
        with open(tmp, "wb") as fh:
            fh.write(r.content)
        os.replace(tmp, path)
        return path
    except Exception as exc:
        log.warning("art download failed (%s): %s", exc, url)
        return None


def _open_rgb(path: str) -> Image.Image:
    with Image.open(path) as im:
        im = ImageOps.exif_transpose(im)
        return im.convert("RGB")


def backdrop(path: str, size: tuple[int, int]) -> Image.Image:
    """Album art filling the frame, heavily blurred and darkened."""
    w, h = size
    im = _open_rgb(path)
    # Blur a small copy and scale it up: far cheaper than blurring at 1080p, and smoother.
    small = ImageOps.fit(im, (max(16, w // 12), max(9, h // 12)), Image.BILINEAR, centering=(0.5, 0.5))
    small = small.filter(ImageFilter.GaussianBlur(radius=max(2, w // 320)))
    big = small.resize((w, h), Image.BICUBIC).filter(ImageFilter.GaussianBlur(radius=max(4, w // 160)))
    big = ImageEnhance.Color(big).enhance(1.15)
    return ImageEnhance.Brightness(big).enhance(BACKDROP_BRIGHTNESS)


def channel_backdrop(path: str, size: tuple[int, int]) -> Image.Image:
    im = ImageOps.fit(_open_rgb(path), size, Image.LANCZOS, centering=(0.5, 0.5))
    return ImageEnhance.Brightness(im).enhance(CHANNEL_BRIGHTNESS)


def cover(path: str, px: int) -> Image.Image:
    """Square RGBA cover with rounded corners."""
    im = ImageOps.fit(_open_rgb(path), (px, px), Image.LANCZOS).convert("RGBA")
    mask = Image.new("L", (px, px), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, px - 1, px - 1), radius=max(2, px // 24), fill=255)
    im.putalpha(mask)
    return im


def sweep(cache_dir: str, max_age_days: float, now: Optional[float] = None) -> int:
    """Drop cached art not shown for ``max_age_days``."""
    now = time.time() if now is None else now
    d = art_dir(cache_dir)
    removed = 0
    try:
        names = os.listdir(d)
    except OSError:
        return 0
    for name in names:
        path = os.path.join(d, name)
        try:
            if os.path.isfile(path) and now - os.stat(path).st_mtime > max_age_days * 86400:
                os.unlink(path)
                removed += 1
        except OSError:
            pass
    return removed
