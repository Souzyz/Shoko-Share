"""Pruebas del comando `asuna key generate` (auditoría C10.7–C10.9, MC1).

Contrato: stdout = ÚNICAMENTE la clave + salto final; stderr vacío; código
0; sin clave previa; sin cargar `.env`/Settings/locations/base/logging/
proveedor/scheduler; sin crear directorios ni archivos; sin red; claves
distintas por ejecución; validación estricta existente; sin exposición por
logs; documentado en `--help`.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

from asuna.security.crypto import decode_fernet_key_strict


def _entorno_desechable(base: Path) -> dict[str, str]:
    env = {
        name: value
        for name, value in os.environ.items()
        if not name.startswith("ASUNA_")
    }
    local = base / "localappdata"
    roaming = base / "appdata"
    local.mkdir(parents=True)
    roaming.mkdir(parents=True)
    env["LOCALAPPDATA"] = str(local)
    env["APPDATA"] = str(roaming)
    return env


def _generar(cwd: Path, env: dict[str, str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "asuna", "key", "generate"],
        capture_output=True,
        text=True,
        cwd=cwd,
        env=env,
        timeout=120,
    )


class TestKeyGenerate:
    def test_stdout_solo_clave_stderr_vacio_codigo_cero(
        self, tmp_path: Path
    ) -> None:
        cwd = tmp_path / "cwd"
        cwd.mkdir()
        env = _entorno_desechable(tmp_path)
        result = _generar(cwd, env)
        assert result.returncode == 0
        assert result.stderr == ""
        assert re.fullmatch(r"[A-Za-z0-9_\-=]{44}\n", result.stdout)

    def test_pasa_la_validacion_estricta_existente(self, tmp_path: Path) -> None:
        cwd = tmp_path / "cwd"
        cwd.mkdir()
        result = _generar(cwd, _entorno_desechable(tmp_path))
        clave = result.stdout.strip()
        decode_fernet_key_strict(clave.encode("ascii"))  # no lanza

    def test_no_crea_nada_ni_requiere_clave_previa(self, tmp_path: Path) -> None:
        # CWD y LOCALAPPDATA/APPDATA desechables COMPLETAMENTE vacíos: el
        # comando funciona sin clave previa y no deja ni un archivo.
        cwd = tmp_path / "cwd"
        cwd.mkdir()
        env = _entorno_desechable(tmp_path)
        result = _generar(cwd, env)
        assert result.returncode == 0
        assert list(cwd.iterdir()) == []
        assert list(Path(env["LOCALAPPDATA"]).iterdir()) == []
        assert list(Path(env["APPDATA"]).iterdir()) == []

    def test_dos_ejecuciones_claves_distintas(self, tmp_path: Path) -> None:
        cwd = tmp_path / "cwd"
        cwd.mkdir()
        env = _entorno_desechable(tmp_path)
        primera = _generar(cwd, env).stdout
        segunda = _generar(cwd, env).stdout
        assert primera != segunda

    def test_help_lo_documenta_y_sigue_inocuo(self, tmp_path: Path) -> None:
        cwd = tmp_path / "cwd"
        cwd.mkdir()
        env = _entorno_desechable(tmp_path)
        ayuda = subprocess.run(
            [sys.executable, "-m", "asuna", "--help"],
            capture_output=True,
            text=True,
            cwd=cwd,
            env=env,
            timeout=120,
        )
        assert ayuda.returncode == 0
        assert "key" in ayuda.stdout
        version = subprocess.run(
            [sys.executable, "-m", "asuna", "--version"],
            capture_output=True,
            text=True,
            cwd=cwd,
            env=env,
            timeout=120,
        )
        assert version.returncode == 0
        assert list(cwd.iterdir()) == []

    def test_en_proceso_sin_settings_ni_logging(self, capsys, monkeypatch) -> None:
        import asuna.interfaces.cli.main as cli_main

        def _boom(*_args, **_kwargs):  # noqa: ANN002, ANN003, ANN202
            raise AssertionError("key generate no debe cargar esto")

        monkeypatch.setattr(cli_main, "build_settings", _boom)
        monkeypatch.setattr(cli_main, "bootstrap_stage1", _boom)
        monkeypatch.setattr(cli_main, "bootstrap_stage2", _boom)
        monkeypatch.setattr(cli_main, "current_locations", _boom)
        assert cli_main.main(["key", "generate"]) == 0
        salida = capsys.readouterr()
        assert re.fullmatch(r"[A-Za-z0-9_\-=]{44}\n", salida.out)
        assert salida.err == ""

    def test_la_clave_no_viaja_a_logs(self, capsys, caplog) -> None:
        import logging

        import asuna.interfaces.cli.main as cli_main

        with caplog.at_level(logging.DEBUG):
            assert cli_main.main(["key", "generate"]) == 0
        clave = capsys.readouterr().out.strip()
        assert clave not in caplog.text
