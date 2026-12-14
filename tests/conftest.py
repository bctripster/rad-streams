import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
sys.path.insert(0, os.path.dirname(__file__))


import pytest


@pytest.fixture(autouse=True)
def _sxm_history_in_tmp(tmp_path, monkeypatch):
    """Never touch a real /data/rad_streams/sxm-history.json (tests run in the container)."""
    from rs import sxm
    monkeypatch.setattr(sxm, "_data_dir", str(tmp_path))
