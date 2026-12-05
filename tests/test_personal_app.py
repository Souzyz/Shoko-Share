"""Entrada diaria: mismo código, perfil y datos; diagnóstico sin arrancar servicios."""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from asuna.interfaces.desktop import personal_app

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def configuration(tmp_path, monkeypatch):
    monkeypatch.setattr(os, "environ", dict(os.environ))
    monkeypatch.chdir(tmp_path)
    avatar = tmp_path / "Avatar con espacios" / "Shoko.exe"
    avatar.parent.mkdir()
    avatar.write_bytes(b"synthetic")
    avatar.with_name("shoko-display-v1.json").write_text('{"version":1}', encoding="utf-8")
    path = tmp_path / "runtime.json"
    path.write_text(json.dumps({"format": 1, "repo": str(ROOT), "avatar": str(avatar), "display": "arzopa"}), encoding="utf-8-sig")
    return path


def test_check_uses_current_source_preserves_data_and_does_not_start_runtime(configuration, tmp_path, monkeypatch):
    monkeypatch.setenv("ASUNA_PATHS__DATA_DIR", str(tmp_path / "datos existentes"))
    monkeypatch.setenv("ASUNA_LLM__PROVIDER", "openai")
    local_before = {k:v for k,v in os.environ.items() if k.startswith("ASUNA_LOCAL__")}
    monkeypatch.setattr(personal_app, "ensure_local_runtime", lambda: pytest.fail("diagnóstico inició servicios"))
    report = tmp_path / "informe con espacios.json"
    assert personal_app.main(["--config", str(configuration), "--check", str(report)]) == 0
    data = json.loads(report.read_text("utf-8"))
    assert data["ready"] and data["provider"] == "openai"
    assert Path(data["source"]).is_relative_to(ROOT / "src")
    assert Path(data["data_dir"]) == tmp_path / "datos existentes"
    assert not (tmp_path / "datos existentes").exists()
    assert data["display"] == "arzopa"
    assert {k:v for k,v in os.environ.items() if k.startswith("ASUNA_LOCAL__")} == local_before
    assert os.environ["ASUNA_LLM__PROVIDER"] == "openai"


@pytest.mark.parametrize("provider", ["openai", "local", "fake"])
def test_launcher_respects_dotenv_provider_and_local_vision(configuration, tmp_path, monkeypatch, provider):
    settings_file = tmp_path / "chosen.env"
    settings_file.write_text(f"ASUNA_LLM__PROVIDER={provider}\nASUNA_LOCAL__PERFIL=personalizado\n"
                             "ASUNA_LOCAL__MODEL=vision-fixture\n", encoding="utf-8")
    monkeypatch.setenv("ASUNA_ENV_FILE", str(settings_file))
    for key in tuple(os.environ):
        if key.startswith("ASUNA_LOCAL__") or key == "ASUNA_LLM__PROVIDER":
            monkeypatch.delenv(key)
    report = tmp_path / "report.json"
    assert personal_app.main(["--config", str(configuration), "--check", str(report)]) == 0
    data = json.loads(report.read_text("utf-8"))
    assert data["provider"] == provider and data["local_model"] == "vision-fixture"
    assert "ASUNA_LLM__PROVIDER" not in os.environ
    assert not any(key.startswith("ASUNA_LOCAL__") for key in os.environ)


@pytest.mark.parametrize("change", [
    {"format": 999}, {"repo": "relative"}, {"repo": str(ROOT.parent / "other")},
    {"avatar": "relative.exe"}, {"display": "random"},
])
def test_invalid_installation_does_not_change_environment(configuration, tmp_path, change):
    original = dict(os.environ)
    data = json.loads(configuration.read_text("utf-8-sig"))
    data.update(change)
    configuration.write_text(json.dumps(data), encoding="utf-8")
    report = tmp_path / "check.json"
    assert personal_app.main(["--config", str(configuration), "--check", str(report)]) == 1
    assert not json.loads(report.read_text())["ready"]
    assert dict(os.environ) == original


def test_missing_avatar_is_reported_before_starting(configuration, tmp_path):
    data = json.loads(configuration.read_text("utf-8-sig"))
    Path(data["avatar"]).unlink()
    report = tmp_path / "check.json"
    assert personal_app.main(["--config", str(configuration), "--check", str(report)]) == 1
    assert not json.loads(report.read_text())["ready"]


def test_running_local_runtime_is_reused_without_another_process(monkeypatch):
    monkeypatch.setattr(personal_app, "runtime_ready", lambda: True)
    monkeypatch.setattr(personal_app.subprocess, "Popen", lambda *a, **k: pytest.fail("duplicó el servidor"))
    assert personal_app.ensure_local_runtime()


def test_update_relaunches_only_after_normal_desktop_shutdown(configuration, monkeypatch):
    from asuna.interfaces.desktop import app
    events = []
    monkeypatch.setattr(personal_app, "ensure_local_runtime", lambda: True)
    def desktop(**kwargs):
        assert kwargs["resume_session"] is None
        kwargs["updates"].requested = True
        kwargs["updates"].session = "older-chat"
        events.append("shutdown-finished")
        return 0
    def launch(argv, **kwargs):
        assert events == ["shutdown-finished"]
        assert kwargs["env"]["SHOKO_RESUME_SESSION"] == "older-chat"
        assert argv[-1] == str(configuration.resolve())
        events.append("new-process")
    monkeypatch.delenv("SHOKO_RESUME_SESSION", raising=False)
    monkeypatch.setattr(app, "run_desktop", desktop)
    monkeypatch.setattr(personal_app.subprocess, "Popen", launch)
    assert personal_app.main(["--config", str(configuration)]) == 0
    assert events == ["shutdown-finished", "new-process"]
