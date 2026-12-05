"""The opt-in paid benchmark cannot reset its cap by restarting a process."""
import importlib.util
from pathlib import Path
import sqlite3

import pytest

from asuna.voice.fish import VoiceError


def allowance_type():
    path = Path(__file__).resolve().parents[1] / "qa/voice_pipeline_native.py"
    spec = importlib.util.spec_from_file_location("voice_pipeline_budget_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.BoundedAllowance


def test_pipeline_task_cap_survives_new_allowance_instances(tmp_path):
    cls = allowance_type()
    usage, task = tmp_path / "usage.sqlite", tmp_path / "task.sqlite"
    for _ in range(4):
        cls(usage, 1000, task).reserve(160)
    with pytest.raises(VoiceError, match="budget"):
        cls(usage, 1000, task).reserve(1)
    with sqlite3.connect(usage) as db:
        assert db.execute("SELECT sum(bytes) FROM voice_allowance").fetchone()[0] == 640
    with sqlite3.connect(task) as db:
        assert db.execute("SELECT count(*) FROM attempts").fetchone()[0] == 4


def test_pipeline_keeps_normal_monthly_guard_and_short_text_bound(tmp_path):
    cls = allowance_type()
    usage, task = tmp_path / "usage.sqlite", tmp_path / "task.sqlite"
    with pytest.raises(VoiceError, match="budget"):
        cls(usage, 1000, task).reserve(161)
    assert not usage.exists() and not task.exists()
    with pytest.raises(VoiceError, match="budget"):
        cls(usage, 100, task).reserve(160)
    with sqlite3.connect(task) as db:
        assert db.execute("SELECT count(*) FROM attempts").fetchone()[0] == 1
    assert not usage.exists()  # normal allowance refuses before creating its DB
