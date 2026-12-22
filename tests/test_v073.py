"""v0.7.3: ffmpeg 9.1 and a VAAPI rate-control setting.

1. ffmpeg 9.1 (Dispatcharr v0.35.0) refuses -thread_queue_size before -i, which
   stopped every renderer. Each ffmpeg is checked once; the option is left out
   when it's refused, kept otherwise. Sync (forget) checks again.
2. The GPU test encode uses the same input options as a stream, so an option
   ffmpeg refuses fails the test instead of every channel.
3. "VAAPI Rate Control": auto (CBR, then CQP), cbr, or cqp first. The other
   mode is still the fallback.
"""
import shutil
import subprocess

import pytest

from rs import encoder
from rs.config import VAAPI_RATES, RenderSettings

ARGS = (1280, 720, 4, 25, 3000, 128, 5, "-")
TQS_ERROR = (b"Option thread_queue_size (set the maximum number of queued packets per stream on "
             b"the muxer) cannot be applied to input url pipe:0 -- you are trying to apply an "
             b"input option to an output file or vice versa.\n")
CBR_ERROR = b"[h264_vaapi @ 0x5] Driver does not support CBR RC mode (supported modes: CQP).\n"


class Run:
    """Stands in for subprocess.run; ``fail(cmd)`` returns stderr bytes to fail with, or None."""

    def __init__(self, fail=lambda cmd: None):
        self.fail, self.cmds = fail, []

    def __call__(self, cmd, **kwargs):
        self.cmds.append(cmd)
        err = self.fail(cmd)

        class Done:
            returncode = 1 if err else 0
            stderr = err or b""
        return Done()


def refuses_tqs(cmd):
    return TQS_ERROR if "-thread_queue_size" in cmd else None


@pytest.fixture
def fresh(monkeypatch):
    """No remembered results, and a render node exists."""
    monkeypatch.setattr(encoder, "_resolved", {})
    monkeypatch.setattr(encoder, "_vaapi_modes", {})
    monkeypatch.setattr(encoder, "_tqs_ok", {})
    monkeypatch.setattr(encoder, "render_device", lambda: "/dev/dri/renderD128")


# ---- 1. -thread_queue_size --------------------------------------------------
def test_refused_queue_option_is_left_out(fresh, monkeypatch):
    monkeypatch.setattr(encoder.subprocess, "run", Run(refuses_tqs))
    cmd = encoder.build_command(*ARGS)
    assert "-thread_queue_size" not in cmd
    assert cmd.count("-i") == 2 and "pipe:0" in cmd and "pipe:5" in cmd


def test_accepted_queue_option_is_kept_before_each_input(fresh, monkeypatch):
    monkeypatch.setattr(encoder.subprocess, "run", Run())
    cmd = encoder.build_command(*ARGS)
    v, a = cmd.index("pipe:0"), cmd.index("pipe:5")
    assert cmd[v - 3:v] == ["-thread_queue_size", "64", "-i"]
    assert cmd[a - 3:a] == ["-thread_queue_size", "256", "-i"]


def test_queue_check_runs_once_per_ffmpeg(fresh, monkeypatch):
    run = Run(refuses_tqs)
    monkeypatch.setattr(encoder.subprocess, "run", run)
    for _ in range(3):
        encoder.build_command(*ARGS)
    encoder.build_command(*ARGS, ffmpeg="/opt/ffmpeg")
    assert [c[0] for c in run.cmds] == ["ffmpeg", "/opt/ffmpeg"]


def test_an_unrelated_failure_keeps_the_option(fresh, monkeypatch):
    """Only the option's own error drops it; anything else is how older ffmpegs behaved."""
    monkeypatch.setattr(encoder.subprocess, "run", Run(lambda cmd: b"Unknown encoder 'foo'\n"))
    assert encoder.input_queue_opts("ffmpeg", 64) == ["-thread_queue_size", "64"]


@pytest.mark.parametrize("exc", [FileNotFoundError("ffmpeg"), subprocess.TimeoutExpired("ffmpeg", 1)])
def test_a_check_that_cannot_run_keeps_the_option(fresh, monkeypatch, exc):
    def boom(*a, **k):
        raise exc
    monkeypatch.setattr(encoder.subprocess, "run", boom)
    assert encoder.input_queue_opts("ffmpeg", 256) == ["-thread_queue_size", "256"]


def test_forget_checks_the_queue_option_again(fresh, monkeypatch):
    run = Run(refuses_tqs)
    monkeypatch.setattr(encoder.subprocess, "run", run)
    encoder.build_command(*ARGS)
    encoder.forget()
    monkeypatch.setattr(encoder.subprocess, "run", Run())     # ffmpeg was upgraded
    assert "-thread_queue_size" in encoder.build_command(*ARGS)


# ---- 2. the GPU test encode matches the stream's inputs -----------------------
def test_gpu_test_encode_uses_the_stream_input_options(fresh, monkeypatch):
    run = Run()
    monkeypatch.setattr(encoder.subprocess, "run", run)
    assert encoder.probe("vaapi") is None
    test = run.cmds[-1]
    i = test.index("pipe:0")
    assert test[i - 3:i] == ["-thread_queue_size", "64", "-i"]


def test_gpu_test_encode_drops_a_refused_option_too(fresh, monkeypatch):
    run = Run(refuses_tqs)
    monkeypatch.setattr(encoder.subprocess, "run", run)
    assert encoder.resolve("vaapi") == ("vaapi", None)
    assert "-thread_queue_size" not in run.cmds[-1]


# ---- 3. VAAPI Rate Control ------------------------------------------------------
def cqp_only(cmd):
    return None if "-rc_mode" in cmd else CBR_ERROR


@pytest.mark.parametrize("rate,first", [("auto", "cbr"), ("cbr", "cbr"), ("cqp", "cqp"),
                                        ("nonsense", "cbr")])
def test_rate_order(rate, first):
    order = encoder.rate_order(rate)
    assert order[0] == first and sorted(order) == ["cbr", "cqp"]


def test_cqp_setting_uses_constant_quality_even_when_cbr_works(fresh, monkeypatch):
    run = Run()
    monkeypatch.setattr(encoder.subprocess, "run", run)
    assert encoder.resolve("vaapi", vaapi_rate="cqp") == ("vaapi", None)
    cmd = encoder.build_command(*ARGS, video_encoder="vaapi", vaapi_rate="cqp")
    assert cmd[cmd.index("-rc_mode") + 1] == "CQP" and "-b:v" not in cmd
    assert encoder.describe("vaapi", 3000) == f"VAAPI (CQP {encoder.VAAPI_CQP})"


def test_auto_keeps_the_bitrate_when_cbr_works(fresh, monkeypatch):
    monkeypatch.setattr(encoder.subprocess, "run", Run())
    assert encoder.resolve("vaapi") == ("vaapi", None)
    cmd = encoder.build_command(*ARGS, video_encoder="vaapi")
    assert cmd[cmd.index("-b:v") + 1] == "3000k" and "-rc_mode" not in cmd


def test_cbr_setting_on_a_cqp_only_driver_falls_back_and_warns(fresh, monkeypatch, caplog):
    monkeypatch.setattr(encoder.subprocess, "run", Run(cqp_only))
    with caplog.at_level("WARNING", logger="rad_streams.encoder"):
        assert encoder.resolve("vaapi", vaapi_rate="cbr") == ("vaapi", None)
    assert encoder.vaapi_rate_mode() == "cqp"
    assert "CBR rate control isn't supported" in caplog.text


def test_auto_on_a_cqp_only_driver_falls_back_quietly(fresh, monkeypatch, caplog):
    monkeypatch.setattr(encoder.subprocess, "run", Run(cqp_only))
    with caplog.at_level("WARNING", logger="rad_streams.encoder"):
        assert encoder.resolve("vaapi") == ("vaapi", None)
    assert encoder.vaapi_rate_mode() == "cqp" and "isn't supported" not in caplog.text


def test_untested_mode_follows_the_setting(fresh):
    assert encoder.vaapi_rate_mode() == "cbr"
    assert encoder.vaapi_rate_mode(vaapi_rate="cqp") == "cqp"


def test_encoder_passes_the_setting_through(fresh, monkeypatch):
    monkeypatch.setattr(encoder.subprocess, "run", Run())
    enc = encoder.Encoder(320, 180, render_fps=4, output_fps=25, video_kbps=1000, audio_kbps=96,
                          output="-", video_encoder="vaapi", vaapi_rate="cqp")
    assert enc.args["vaapi_rate"] == "cqp" and encoder.vaapi_rate_mode() == "cqp"


def test_setting_is_validated_and_saved(tmp_path):
    import plugin as plugin_mod
    from rs.service import load_config
    p = plugin_mod.Plugin.__new__(plugin_mod.Plugin)
    p.data_dir = tmp_path
    assert VAAPI_RATES == ("auto", "cbr", "cqp")
    assert p._render_settings({"vaapi_rate": "cqp"}).vaapi_rate == "cqp"
    assert p._render_settings({"vaapi_rate": "; rm -rf /"}).vaapi_rate == "auto"
    assert p._render_settings({}).vaapi_rate == "auto"
    assert RenderSettings().vaapi_rate == "auto"
    p.config_path = tmp_path / "service.json"
    p._write_service_config([], RenderSettings(vaapi_rate="cqp"), 5980, desired=False)
    assert load_config(str(p.config_path))[1].vaapi_rate == "cqp"


def test_field_is_in_the_advanced_section():
    import plugin as plugin_mod
    f = next(f for f in plugin_mod.Plugin.fields if f["id"] == "vaapi_rate")
    assert f["section"] == "advanced" and f["default"] == "auto"
    assert [o["value"] for o in f["options"]] == list(VAAPI_RATES)


# ---- real ffmpeg ----------------------------------------------------------------
@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
def test_real_ffmpeg_runs_the_stream_input_options(monkeypatch):
    """Whatever ffmpeg is installed, the input half of a stream command opens."""
    monkeypatch.setattr(encoder, "_tqs_ok", {})
    opts = encoder.input_queue_opts("ffmpeg", 64)
    proc = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin",
                           "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", "16x16", "-framerate", "5",
                           *opts, "-i", "pipe:0", "-frames:v", "1", "-f", "null", "-"],
                          input=bytes(16 * 16 * 3), capture_output=True, timeout=30)
    assert proc.returncode == 0, proc.stderr.decode()
