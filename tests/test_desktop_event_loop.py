"""Fresh processes exercise Qt loops without nesting pytest's asyncio loop."""
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest


@pytest.mark.parametrize("scenario", ["completed", "cancelled", "close", "run_failed"])
def test_managed_qt_loop_closes_http_and_async_generators_without_gc_errors(tmp_path, scenario):
    repo = Path(__file__).resolve().parents[1]
    output = tmp_path / "result.json"
    env = {**os.environ, "PYTHONPATH": str(repo / "src"), "PYTHONUTF8": "1"}
    result = subprocess.run([sys.executable, "-X", "utf8", "-B", str(repo / "qa/qt_http_lifecycle.py"),
                             "--loop", "managed", "--scenario", scenario, "--output", str(output)],
                            cwd=repo, env=env, capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr
    record = json.loads(output.read_text(encoding="utf-8"))
    assert not record["issues"] and record["hooks_restored"] and record["loop_closed"]
    assert "GeneratorExit" not in result.stderr and "cancel scope" not in result.stderr
    if scenario == "close":
        assert record["finalized_on_close"] == 1
    elif scenario == "run_failed":
        assert record["run_failed"]
    else:
        assert record["connections_closed"] == 4
        assert record[scenario] == 4
