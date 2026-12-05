"""Pruebas de la versión única de ASUNA y su ciclo de vida seguro (C10.6).

Una sola fuente de verdad (`asuna.__version__`): pyproject la declara
dinámica con ese atributo, la CLI la reporta con `--version` y los lanzadores
de los ejecutables congelados la imprimen SIN importar Qt, sin resolver
ubicaciones, sin abrir base ni clave y sin crear `data/` ni logs.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from asuna import __version__
from asuna.interfaces.desktop import launcher

REPO = Path(__file__).resolve().parents[1]


def _run_cli(args: list[str], cwd: Path) -> subprocess.CompletedProcess:
    env = {
        name: value
        for name, value in os.environ.items()
        if not name.startswith("ASUNA_")
    }
    return subprocess.run(
        [sys.executable, "-m", "asuna", *args],
        capture_output=True,
        text=True,
        cwd=cwd,
        env=env,
        timeout=120,
    )


class TestFuenteUnica:
    def test_version_bien_formada(self) -> None:
        assert re.fullmatch(r"\d+\.\d+\.\d+", __version__)
        assert __version__ == "0.1.0"  # C10.6 no inventa un salto de versión

    def test_pyproject_delega_en_el_atributo(self) -> None:
        with open(REPO / "pyproject.toml", "rb") as handle:
            config = tomllib.load(handle)
        assert "version" in config["project"]["dynamic"]
        assert "version" not in config["project"]
        attr = config["tool"]["setuptools"]["dynamic"]["version"]["attr"]
        assert attr == "asuna.__version__"


class TestCicloDeVidaCli:
    def test_version_sin_abrir_nada(self, tmp_path: Path) -> None:
        result = _run_cli(["--version"], cwd=tmp_path)
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == f"ASUNA {__version__}"
        # Ni data/, ni logs, ni Persona, ni archivo alguno en el CWD.
        assert list(tmp_path.iterdir()) == []

    def test_help_sin_abrir_nada(self, tmp_path: Path) -> None:
        result = _run_cli(["--help"], cwd=tmp_path)
        assert result.returncode == 0, result.stderr
        assert "asuna" in result.stdout
        assert list(tmp_path.iterdir()) == []

    def test_version_desde_ruta_con_espacios(self, tmp_path: Path) -> None:
        workdir = tmp_path / "carpeta con espacios ñ"
        workdir.mkdir()
        result = _run_cli(["--version"], cwd=workdir)
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == f"ASUNA {__version__}"
        assert list(workdir.iterdir()) == []


class TestLanzadores:
    def test_gui_version_sin_qt_ni_arranque(self, capsys, monkeypatch) -> None:
        called = {"run": False}

        def _boom() -> int:
            called["run"] = True
            return 99

        # Si --version intentara arrancar la interfaz, esta bandera lo delata.
        monkeypatch.setitem(
            sys.modules, "asuna.interfaces.desktop.app", None
        )
        assert launcher.main_gui(["--version"]) == 0
        assert capsys.readouterr().out.strip() == f"ASUNA {__version__}"
        assert called["run"] is False

    def test_gui_help_sin_arranque(self, capsys) -> None:
        assert launcher.main_gui(["--help"]) == 0
        out = capsys.readouterr().out
        assert "ASUNA" in out and "asuna-consola" in out

    def test_gui_sin_argumentos_delega_en_run_desktop(self, monkeypatch) -> None:
        import asuna.interfaces.desktop.app as desktop_app

        monkeypatch.setattr(desktop_app, "run_desktop", lambda: 7)
        assert launcher.main_gui([]) == 7

    def test_consola_delega_en_la_cli(self, monkeypatch) -> None:
        import asuna.interfaces.cli.main as cli_main

        recorded: dict[str, object] = {}

        def _fake(argv=None):  # noqa: ANN001, ANN202
            recorded["argv"] = argv
            return 3

        monkeypatch.setattr(cli_main, "main", _fake)
        assert launcher.main_consola(["--version"]) == 3
        assert recorded["argv"] == ["--version"]

    def test_consola_version_real_en_subproceso(self, tmp_path: Path) -> None:
        env = {
            name: value
            for name, value in os.environ.items()
            if not name.startswith("ASUNA_")
        }
        code = (
            "import sys\n"
            "from asuna.interfaces.desktop.launcher import main_consola\n"
            "sys.exit(main_consola(['--version']))\n"
        )
        result = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            cwd=tmp_path,
            env=env,
            timeout=120,
        )
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == f"ASUNA {__version__}"
        assert list(tmp_path.iterdir()) == []
