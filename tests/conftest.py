import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
sys.path.insert(0, os.path.dirname(__file__))


import pytest


@pytest.fixture(autouse=True)
def _sxm_history_in_tmp(tmp_path, monkeypatch):
    """Never touch a real /data/rad_streams/sxm-history.json (tests run in the container)."""
    from rs import sxm
    monkeypatch.setattr(sxm, "_data_dir", str(tmp_path))


@pytest.fixture(scope="session")
def _real_tqs():
    """Whether the installed ffmpeg takes -thread_queue_size on inputs, checked once for real."""
    from rs import encoder
    encoder._tqs_ok.clear()
    return encoder._input_queue_supported("ffmpeg")


@pytest.fixture(autouse=True)
def _tqs_known(_real_tqs, monkeypatch):
    """Seed the -thread_queue_size answer, so tests that fake subprocess.run never see
    the check (it would add a command they don't expect) and real-ffmpeg tests still
    get the right one. Tests of the check itself reset it."""
    from rs import encoder
    monkeypatch.setattr(encoder, "_tqs_ok", {"ffmpeg": _real_tqs})
