"""The ffmpeg process that turns raw frames + PCM into an MPEG-TS stream.

Video arrives on stdin as rgb24 at the render rate (a few fps); audio arrives
on a second pipe as s16le PCM. Both are raw with fixed rates, so ffmpeg can
derive timestamps from byte counts and the two stay in sync as long as the
writers pace themselves against the same clock (see station.py).
"""
from __future__ import annotations

import glob
import logging
import os
import re
import shutil
import subprocess
import threading
import time
from typing import IO, Optional, Union

from .audio import CHANNELS, SAMPLE_RATE
from .config import VIDEO_ENCODERS, X264_PRESETS

log = logging.getLogger("rad_streams.encoder")

ENCODER_LABELS = {"software": "software (CPU)", "vaapi": "VAAPI (Intel/AMD GPU)",
                  "qsv": "Intel Quick Sync", "nvenc": "NVIDIA NVENC"}
PROBE_TIMEOUT = 10.0
PROBE_SIZE = (640, 360)
PROBE_FRAMES = 5
# A GPU encoder that passed its test can still fail for real (a card's limit
# on simultaneous encodes, a driver reset). An ffmpeg that exits this soon
# after starting counts as that, and the software encoder takes over.
EARLY_EXIT_SECONDS = 15.0
SOFTWARE_CRF = 23           # libx264 quality target; the bitrate setting caps it
# VAAPI rate control. Some Intel drivers (older iGPUs such as the UHD 630) accept
# only constant QP and reject a bitrate ("Driver does not support CBR RC mode").
# The mode is tested once per process. The "VAAPI Rate Control" setting picks
# which mode is tried first: "auto" and "cbr" try CBR first (it keeps to the
# bitrate setting), "cqp" tries constant QP first (steady quality, the bitrate
# setting is ignored). The other mode is the fallback either way, so a driver
# that can't do the chosen mode still works.
VAAPI_CQP = 28
VAAPI_RATE_ORDER = {"auto": ("cbr", "cqp"), "cbr": ("cbr", "cqp"), "cqp": ("cqp", "cbr")}
FFMPEG_LOG_MAX = 2 * 1024 * 1024


def rotate_log(path: Optional[str], max_bytes: int = FFMPEG_LOG_MAX, in_use: bool = False) -> bool:
    """Keep an ffmpeg log from growing forever: past ``max_bytes`` it becomes ``<path>.1``.

    With ``in_use`` the file is copied and then emptied in place, because a
    running ffmpeg holds it open; it was opened for appending, so its next
    line lands at the new end. Returns True if the log was rotated.
    """
    if not path:
        return False
    try:
        if os.path.getsize(path) <= max_bytes:
            return False
        if in_use:
            shutil.copyfile(path, path + ".1")
            os.truncate(path, 0)
        else:
            os.replace(path, path + ".1")
        return True
    except OSError:
        return False


def render_device() -> Optional[str]:
    """The first DRM render node (``/dev/dri/renderD128`` on most systems), if any."""
    nodes = sorted(glob.glob("/dev/dri/renderD*"))
    return nodes[0] if nodes else None


def video_args(encoder: str, video_kbps: int, gop: int, preset: str = "veryfast",
               rate_mode: Optional[str] = None) -> tuple[list[str], str, list[str]]:
    """``(global args, pixel-format filter, codec args)`` for one video encoder.

    The global args go before the inputs (a VAAPI device has to be opened
    first); the filter is appended to the frame-rate filter. An unknown or
    unusable name gives the software encoder. ``preset`` is the libx264 speed
    preset (software only). ``rate_mode`` ("cbr" or "cqp") is VAAPI's rate
    control; None uses the mode found by the last test (CBR if not tested).
    """
    rate = ["-b:v", f"{video_kbps}k", "-maxrate", f"{video_kbps}k",
            "-bufsize", f"{video_kbps * 2}k", "-g", str(gop)]
    if encoder == "vaapi":
        device = render_device()
        if device:
            mode = rate_mode or vaapi_rate_mode()
            if mode == "cqp":
                rate = ["-rc_mode", "CQP", "-qp", str(VAAPI_CQP), "-g", str(gop)]
            # Frames are uploaded to the GPU as NV12 and encoded there. The
            # RGB->NV12 conversion stays on the CPU (not every driver can scale
            # or convert on the GPU), and ffmpeg's default multi-threaded filter
            # graph made that conversion cost several times the CPU: one filter
            # thread is enough for it.
            return (["-vaapi_device", device, "-filter_threads", "1"], "format=nv12,hwupload",
                    ["-c:v", "h264_vaapi", *rate, "-bf", "0"])
    if encoder == "qsv":
        return ([], "format=nv12",
                ["-c:v", "h264_qsv", "-preset", "veryfast", "-look_ahead", "0", *rate, "-bf", "0"])
    if encoder == "nvenc":
        return ([], "format=yuv420p",
                ["-c:v", "h264_nvenc", "-preset", "p4", *rate, "-bf", "0", "-forced-idr", "1"])
    if preset not in X264_PRESETS:
        preset = "veryfast"
    # Quality-based with the bitrate as a ceiling: a still photo then uses only
    # what it needs, instead of always spending the whole bitrate. No
    # "-tune zerolatency": it turns off lookahead and mbtree, and with a tight
    # buffer that starved each keyframe of detail (a starfield visibly went soft
    # every 2 s and sharpened again). The 4x buffer lets a keyframe borrow bits.
    # B-frames stay off so latency stays low.
    quality = ["-crf", str(SOFTWARE_CRF), "-maxrate", f"{video_kbps}k",
               "-bufsize", f"{video_kbps * 4}k", "-g", str(gop)]
    return ([], "format=yuv420p",
            ["-c:v", "libx264", "-preset", preset, *quality, "-bf", "0",
             "-keyint_min", str(gop), "-sc_threshold", "0"])


def describe(encoder: str, video_kbps: Optional[int] = None, ffmpeg: str = "ffmpeg") -> str:
    """A short label for logs, e.g. "VAAPI (CQP 28)" or "software (CRF 23, max 3000k)"."""
    label = ENCODER_LABELS.get(encoder, encoder)
    cap = f"{video_kbps}k" if video_kbps else "bitrate setting"
    if encoder == "vaapi" and render_device():
        if vaapi_rate_mode(ffmpeg) == "cqp":
            return f"VAAPI (CQP {VAAPI_CQP})"
        return f"VAAPI (CBR {cap})"
    if encoder in ("qsv", "nvenc"):
        return f"{label} (CBR {cap})"
    return f"software (CRF {SOFTWARE_CRF}, max {cap})"


_vaapi_modes: dict = {}       # ffmpeg path -> the rate mode that passed the test


def rate_order(vaapi_rate: str = "auto") -> tuple:
    """The VAAPI rate modes to try, in order, for a "VAAPI Rate Control" setting."""
    return VAAPI_RATE_ORDER.get(vaapi_rate, VAAPI_RATE_ORDER["auto"])


def vaapi_rate_mode(ffmpeg: str = "ffmpeg", vaapi_rate: str = "auto") -> str:
    """The VAAPI rate mode the last test found; untested, the setting's first choice."""
    return _vaapi_modes.get(ffmpeg) or rate_order(vaapi_rate)[0]


# -thread_queue_size used to be an input option. ffmpeg 9.1 made it a muxer
# option and refuses it before -i ("cannot be applied to input url"), which
# stopped every renderer at once. Each ffmpeg binary is checked once.
_tqs_ok: dict = {}            # ffmpeg path -> True if it takes -thread_queue_size on an input
_tqs_lock = threading.Lock()  # separate from _resolve_lock: probe() runs under that one


def _input_queue_supported(ffmpeg: str) -> bool:
    with _tqs_lock:
        ok = _tqs_ok.get(ffmpeg)
        if ok is None:
            cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin",
                   "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", "16x16", "-framerate", "5",
                   "-thread_queue_size", "8", "-i", "pipe:0",
                   "-frames:v", "1", "-f", "null", "-"]
            try:
                proc = subprocess.run(cmd, input=bytes(16 * 16 * 3), stdout=subprocess.DEVNULL,
                                      stderr=subprocess.PIPE, timeout=PROBE_TIMEOUT)
                err = proc.stderr.decode("utf-8", "replace") if proc.stderr else ""
                # Only the option error counts; any other failure says nothing about
                # the option, so keep it (that's how every earlier ffmpeg worked).
                ok = not (proc.returncode != 0 and "thread_queue_size" in err)
            except (OSError, subprocess.SubprocessError):
                ok = True
            if not ok:
                log.info("this ffmpeg doesn't take -thread_queue_size on inputs; leaving it out")
            _tqs_ok[ffmpeg] = ok
        return ok


def input_queue_opts(ffmpeg: str, size: int) -> list[str]:
    """``["-thread_queue_size", "<size>"]`` for an input, or [] if this ffmpeg refuses it."""
    return ["-thread_queue_size", str(size)] if _input_queue_supported(ffmpeg) else []


def _test_encode(encoder: str, ffmpeg: str, timeout: float, frames: int,
                 rate_mode: Optional[str] = None) -> Optional[str]:
    """Encode ``frames`` black frames with exactly the options a stream would use.

    Returns None if that works, else a short reason. Uses raw frames on stdin,
    so it needs no lavfi.
    """
    w, h = PROBE_SIZE
    pre, fmt, codec = video_args(encoder, 1000, 10, rate_mode=rate_mode)
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", *pre,
           "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{w}x{h}", "-framerate", "5",
           *input_queue_opts(ffmpeg, 64), "-i", "pipe:0",
           "-frames:v", str(frames), "-vf", fmt, *codec, "-f", "null", "-"]
    try:
        # -nostdin only stops ffmpeg reading keys; the frames still come through pipe:0.
        proc = subprocess.run(cmd, input=bytes(w * h * 3 * frames),
                              stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=timeout)
    except FileNotFoundError:
        return "ffmpeg not found"
    except subprocess.TimeoutExpired:
        return "the test encode timed out"
    except OSError as exc:
        return str(exc)
    if proc.returncode == 0:
        return None
    # The first error names the cause ("Cannot load libcuda.so.1"); later ones are
    # generic. Drop the "[h264_nvenc @ 0x55d…]" prefix, which only adds noise.
    lines = [re.sub(r"^\[[^\]]*\]\s*", "", l).strip()
             for l in proc.stderr.decode("utf-8", "replace").splitlines()]
    lines = [l for l in lines if l]
    return lines[0][:200] if lines else f"ffmpeg exited with code {proc.returncode}"


def probe(encoder: str, ffmpeg: str = "ffmpeg", timeout: float = PROBE_TIMEOUT,
          vaapi_rate: str = "auto") -> Optional[str]:
    """Test ``encoder`` with the options a stream will use. Returns None if it
    works, else a short reason.

    VAAPI tries each rate mode in the order ``vaapi_rate`` asks for (a one-frame
    encode each) and remembers the first that works, so a driver that only does
    constant QP still passes and the stream then uses constant QP too.
    """
    if encoder == "vaapi":
        if not render_device():
            return "no /dev/dri render device (pass the GPU through to the container)"
        reasons = []
        order = rate_order(vaapi_rate)
        for mode in order:
            reason = _test_encode(encoder, ffmpeg, timeout, 1, rate_mode=mode)
            if reason is None:
                _vaapi_modes[ffmpeg] = mode
                if vaapi_rate != "auto" and mode != order[0]:
                    log.warning("VAAPI %s rate control isn't supported here (%s); using %s",
                                order[0].upper(), reasons[0], mode.upper())
                return None
            reasons.append(reason)
            if reason in ("ffmpeg not found", "the test encode timed out"):
                break                 # another rate mode won't help
        # The first mode's error usually names the real cause (no driver, no
        # permission); a CQP-only driver never gets here.
        return reasons[0]
    return _test_encode(encoder, ffmpeg, timeout, PROBE_FRAMES)


def cached(encoder: str, ffmpeg: str = "ffmpeg") -> Optional[tuple[str, Optional[str]]]:
    """``resolve()``'s answer if it's already known, without testing anything."""
    if encoder not in VIDEO_ENCODERS or encoder == "software":
        return "software", None
    with _resolve_lock:
        if (encoder, ffmpeg) not in _resolved:
            return None
        reason = _resolved[(encoder, ffmpeg)]
    return ("software", reason) if reason else (encoder, None)


_resolved: dict = {}
_resolve_lock = threading.Lock()


def resolve(encoder: str, ffmpeg: str = "ffmpeg", vaapi_rate: str = "auto") -> tuple[str, Optional[str]]:
    """The encoder to use for ``encoder``, and why it fell back (None if it didn't).

    A GPU encoder is tested once per process; if the test fails the software
    encoder is used, so a missing driver never takes the channels down. A
    settings change goes through forget(), so ``vaapi_rate`` needn't be in the key.
    """
    if encoder not in VIDEO_ENCODERS or encoder == "software":
        return "software", None
    with _resolve_lock:      # one test per encoder, even when stations start together
        key = (encoder, ffmpeg)
        if key not in _resolved:
            reason = probe(encoder, ffmpeg, vaapi_rate=vaapi_rate)
            if reason:
                log.warning("%s encoding unavailable (%s); using software encoding",
                            ENCODER_LABELS.get(encoder, encoder), reason)
            else:
                log.info("encoder: %s", describe(encoder, ffmpeg=ffmpeg))
            _resolved[key] = reason
        reason = _resolved[key]
    return ("software", reason) if reason else (encoder, None)


def mark_failed(encoder: str, reason: str, ffmpeg: str = "ffmpeg") -> None:
    """Record that a GPU encoder stopped working, so later renderers use software."""
    if encoder not in VIDEO_ENCODERS or encoder == "software":
        return
    with _resolve_lock:
        _resolved[(encoder, ffmpeg)] = reason
    log.warning("%s encoding failed (%s); using software encoding from now on",
                ENCODER_LABELS.get(encoder, encoder), reason)


def forget() -> None:
    """Drop every remembered test result, so each GPU encoder is tested again (on Sync).

    The -thread_queue_size check goes too, in case ffmpeg was upgraded.
    """
    with _resolve_lock:
        _resolved.clear()
        _vaapi_modes.clear()
    with _tqs_lock:
        _tqs_ok.clear()


def build_command(width: int, height: int, render_fps: float, output_fps: int, video_kbps: int,
                  audio_kbps: int, audio_fd: int, output: str, *, ffmpeg: str = "ffmpeg",
                  smooth: bool = True, video_encoder: str = "software",
                  x264_preset: str = "veryfast", vaapi_rate: str = "auto") -> list[str]:
    """``video_encoder`` should already be ``resolve()``-d: it isn't tested here."""
    gop = max(1, int(output_fps * 2))  # keyframe every 2 s so viewers join quickly
    # framerate= blends neighbouring frames, which turns the few-fps render
    # into smooth crossfades; fps= only repeats frames.
    vf = (f"framerate=fps={output_fps}:interp_start=0:interp_end=255:scene=100"
          if smooth else f"fps={output_fps}")
    pre, fmt, codec = video_args(video_encoder, video_kbps, gop, x264_preset,
                                 rate_mode=vaapi_rate_mode(ffmpeg, vaapi_rate))
    cmd = [
        ffmpeg, "-hide_banner", "-loglevel", "warning", "-nostdin", *pre,
        "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{width}x{height}",
        "-framerate", f"{render_fps:g}", *input_queue_opts(ffmpeg, 64), "-i", "pipe:0",
        "-f", "s16le", "-ar", str(SAMPLE_RATE), "-ac", str(CHANNELS),
        *input_queue_opts(ffmpeg, 256), "-i", f"pipe:{audio_fd}",
        "-map", "0:v", "-map", "1:a",
        "-vf", f"{vf},{fmt}",
        *codec,
        "-c:a", "aac", "-b:a", f"{audio_kbps}k", "-ar", str(SAMPLE_RATE),
        "-f", "mpegts", "-mpegts_flags", "+resend_headers", "-flush_packets", "1",
        "-muxdelay", "0", "-muxpreload", "0",
    ]
    if output == "-":
        cmd.append("pipe:1")
    else:
        cmd += ["-y", output]
    return cmd


class Encoder:
    def __init__(self, width: int, height: int, *, render_fps: float, output_fps: int,
                 video_kbps: int, audio_kbps: int, output: Union[str, IO[bytes]],
                 ffmpeg: str = "ffmpeg", smooth: bool = True, log_path: Optional[str] = None,
                 video_encoder: str = "software", x264_preset: str = "veryfast",
                 vaapi_rate: str = "auto"):
        self.width, self.height = width, height
        self.args = dict(render_fps=render_fps, output_fps=output_fps, video_kbps=video_kbps,
                         audio_kbps=audio_kbps, ffmpeg=ffmpeg, smooth=smooth,
                         x264_preset=x264_preset, vaapi_rate=vaapi_rate)
        # A GPU encoder is tested (once per process) before it's used.
        self.args["video_encoder"], self.fallback_reason = resolve(video_encoder, ffmpeg, vaapi_rate)
        self.output = output
        self.log_path = log_path
        self.proc: Optional[subprocess.Popen] = None
        self.audio_w: Optional[int] = None
        self.started_at = 0.0

    @property
    def stdout(self) -> Optional[IO[bytes]]:
        return self.proc.stdout if self.proc else None

    def start(self) -> None:
        audio_r, audio_w = os.pipe()
        if isinstance(self.output, str) and self.output != "-":
            out_arg, stdout = self.output, subprocess.DEVNULL
        elif self.output == "-":
            out_arg, stdout = "-", subprocess.PIPE      # caller reads self.stdout
        else:
            out_arg, stdout = "-", self.output           # an open file object
        # pass_fds keeps the read end at the same fd number in the child, so
        # ffmpeg can open it as pipe:<n> without a preexec hook (unsafe in a
        # threaded process like Dispatcharr's).
        cmd = build_command(self.width, self.height, audio_fd=audio_r, output=out_arg, **self.args)
        stderr = open(self.log_path, "ab") if self.log_path else subprocess.DEVNULL
        log.info("encoder: %s", describe(self.args["video_encoder"], self.args["video_kbps"],
                                              self.args["ffmpeg"]))
        log.debug("ffmpeg: %s", " ".join(cmd))
        try:
            self.proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=stdout, stderr=stderr,
                                         pass_fds=(audio_r,), bufsize=0)
        except BaseException:
            os.close(audio_w)
            raise
        finally:
            os.close(audio_r)
            if stderr is not subprocess.DEVNULL:
                stderr.close()
        self.audio_w = audio_w
        self.started_at = time.monotonic()

    def write_video(self, frame_bytes: bytes) -> None:
        # The pipe is unbuffered, so one write can send only part of a frame (if a
        # signal interrupts it). Keep going until all of it is sent: a short
        # frame would shift every frame after it.
        view = memoryview(frame_bytes)
        while view:
            n = self.proc.stdin.write(view)
            if not n:
                raise BrokenPipeError("encoder stopped")
            view = view[n:]

    def gpu_failed_at_start(self) -> Optional[str]:
        """Why a GPU encode died right after starting, or None if that isn't what happened.

        Call when writing to ffmpeg failed. True only when a GPU encoder is in
        use and ffmpeg exited by itself within ``EARLY_EXIT_SECONDS``.
        """
        proc, used = self.proc, self.args["video_encoder"]
        if proc is None or used == "software":
            return None
        if time.monotonic() - self.started_at > EARLY_EXIT_SECONDS:
            return None
        try:
            code = proc.wait(timeout=1.0)     # it has just closed its pipes; let it finish exiting
        except subprocess.TimeoutExpired:
            return None                       # still running: not an encoder failure
        return f"ffmpeg exited with code {code} right after starting"

    def write_audio(self, pcm: bytes) -> None:
        view = memoryview(pcm)
        while view:
            fd = self.audio_w
            if fd is None:
                raise BrokenPipeError("encoder stopped")
            n = os.write(fd, view)
            view = view[n:]

    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def stop(self, timeout: float = 5.0) -> None:
        proc = self.proc
        if proc is None:
            return
        fd, self.audio_w = self.audio_w, None     # close once: a reused fd number isn't ours
        try:
            proc.stdin.close()
        except Exception:
            pass
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.terminate()
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()

    def abort(self) -> None:
        """Kill ffmpeg at once, so whoever reads its output sees the end."""
        proc = self.proc
        if proc is not None and proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass
