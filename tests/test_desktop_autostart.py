"""Pruebas del inicio con Windows administrado (desktop/autostart.py) — C10.5.

Cubren R-7: subcomandos on/off/status, marcador ASUNA-managed-v1, working dir
explícito, idempotencia, y que --off solo borra un acceso cuyo marcador Y
destino coinciden (ajeno, symlink/reparse o destino distinto quedan intactos).

Backend FALSO en memoria y carpeta de Inicio inyectada: la suite JAMÁS toca la
carpeta de Inicio real ni crea accesos verdaderos.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from asuna.interfaces.cli.main import run_autostart
from asuna.interfaces.desktop.autostart import (
    MARKER,
    SHORTCUT_NAME,
    AutostartManager,
    AutostartUnavailableError,
    ShortcutInfo,
    _normcase,
    default_startup_dir,
    resolve_gui_target,
)

OUR_TARGET = r"C:\Apps\ASUNA\ASUNA.exe"
OUR_WORKDIR = r"C:\Apps\ASUNA"


class FakeBackend:
    def __init__(self) -> None:
        self.store: dict[str, ShortcutInfo] = {}
        self.writes: list[dict[str, str]] = []
        self.deletes: list[str] = []

    def read(self, path: Path) -> ShortcutInfo | None:
        return self.store.get(str(path))

    def write(self, path, *, target, working_dir, description, arguments="") -> None:  # noqa: ANN001
        self.writes.append(
            {
                "path": str(path),
                "target": target,
                "working_dir": working_dir,
                "description": description,
                "arguments": arguments,
            }
        )
        self.store[str(path)] = ShortcutInfo(
            target=target,
            description=description,
            is_link_or_reparse=False,
            working_dir=working_dir,
        )

    def delete(self, path, *, expected_target, expected_description, expected_working_dir="") -> bool:  # noqa: ANN001
        # RE-VALIDA contra el estado ACTUAL del store justo antes de borrar.
        info = self.store.get(str(path))
        if info is None or info.is_link_or_reparse:
            return False
        if info.description.strip() != expected_description:
            return False
        if _normcase(info.target) != _normcase(expected_target):
            return False
        self.deletes.append(str(path))
        self.store.pop(str(path), None)
        return True

    # Utilidad para sembrar un acceso existente sin pasar por write().
    def seed(self, path: Path, info: ShortcutInfo) -> None:
        self.store[str(path)] = info


def _manager(tmp_path: Path, backend: FakeBackend) -> AutostartManager:
    return AutostartManager(
        startup_dir=tmp_path / "Startup",
        target=OUR_TARGET,
        working_dir=OUR_WORKDIR,
        backend=backend,
    )


class TestEnableDisableStatus:
    def test_status_off_when_nothing(self, tmp_path: Path) -> None:
        assert _manager(tmp_path, FakeBackend()).status() == "off"

    def test_enable_creates_managed_shortcut(self, tmp_path: Path) -> None:
        backend = FakeBackend()
        mgr = _manager(tmp_path, backend)
        assert mgr.enable() == "enabled"
        assert mgr.status() == "enabled"
        assert len(backend.writes) == 1
        write = backend.writes[0]
        assert write["path"].endswith(SHORTCUT_NAME)
        assert write["description"] == MARKER
        assert write["target"] == OUR_TARGET
        assert write["working_dir"] == OUR_WORKDIR  # working directory explícito

    def test_enable_is_idempotent(self, tmp_path: Path) -> None:
        backend = FakeBackend()
        mgr = _manager(tmp_path, backend)
        assert mgr.enable() == "enabled"
        assert mgr.enable() == "enabled"
        assert mgr.status() == "enabled"
        assert len(backend.store) == 1  # un solo acceso

    def test_disable_removes_our_shortcut(self, tmp_path: Path) -> None:
        backend = FakeBackend()
        mgr = _manager(tmp_path, backend)
        mgr.enable()
        assert mgr.disable() == "disabled"
        assert mgr.status() == "off"
        assert len(backend.deletes) == 1

    def test_disable_when_off_is_noop(self, tmp_path: Path) -> None:
        backend = FakeBackend()
        assert _manager(tmp_path, backend).disable() == "already_off"
        assert backend.deletes == []


class TestSafety:
    def test_foreign_marker_is_left_intact(self, tmp_path: Path) -> None:
        backend = FakeBackend()
        mgr = _manager(tmp_path, backend)
        backend.seed(
            mgr.shortcut_path,
            ShortcutInfo(target=OUR_TARGET, description="otra-app", is_link_or_reparse=False),
        )
        assert mgr.status() == "foreign"
        assert mgr.disable() == "left_foreign"
        assert backend.deletes == []  # nunca se borró un acceso ajeno

    def test_different_target_is_left_intact(self, tmp_path: Path) -> None:
        backend = FakeBackend()
        mgr = _manager(tmp_path, backend)
        # Nuestro marcador pero destino DISTINTO: no es nuestro.
        backend.seed(
            mgr.shortcut_path,
            ShortcutInfo(
                target=r"C:\Otro\cosa.exe", description=MARKER, is_link_or_reparse=False
            ),
        )
        assert mgr.disable() == "left_foreign"
        assert backend.deletes == []

    def test_symlink_or_reparse_is_never_deleted_or_overwritten(
        self, tmp_path: Path
    ) -> None:
        backend = FakeBackend()
        mgr = _manager(tmp_path, backend)
        backend.seed(
            mgr.shortcut_path,
            ShortcutInfo(target="", description="", is_link_or_reparse=True),
        )
        # --off deja intacto un enlace/reparse.
        assert mgr.disable() == "left_foreign"
        assert backend.deletes == []
        # --on NO lo sobrescribe.
        assert mgr.enable() == "conflict"
        assert backend.writes == []

    def test_enable_does_not_clobber_foreign(self, tmp_path: Path) -> None:
        backend = FakeBackend()
        mgr = _manager(tmp_path, backend)
        backend.seed(
            mgr.shortcut_path,
            ShortcutInfo(target=OUR_TARGET, description="ajeno", is_link_or_reparse=False),
        )
        assert mgr.enable() == "conflict"
        assert backend.writes == []


class TestConstantsAndScript:
    def test_marker_and_name(self) -> None:
        assert MARKER == "ASUNA-managed-v1"
        assert SHORTCUT_NAME == "ASUNA.lnk"

    def test_ps1_is_packaged_and_static(self) -> None:
        ps1 = Path(__file__).resolve().parents[1] / "src" / "asuna" / "interfaces" / "desktop" / "autostart.ps1"
        assert ps1.is_file()
        text = ps1.read_text(encoding="utf-8")
        assert "param(" in text  # parámetros como datos
        # Sin ejecución de código a partir de cadenas.
        assert "Invoke-Expression" not in text
        assert "iex " not in text


class TestCliDispatch:
    def test_status_does_not_modify(self, tmp_path: Path) -> None:
        backend = FakeBackend()
        mgr = _manager(tmp_path, backend)
        args = SimpleNamespace(on=False, off=False, status=True)
        assert run_autostart(args, manager=mgr) == 0
        assert backend.writes == [] and backend.deletes == []

    def test_on_then_off(self, tmp_path: Path) -> None:
        backend = FakeBackend()
        mgr = _manager(tmp_path, backend)
        assert run_autostart(SimpleNamespace(on=True, off=False, status=False), manager=mgr) == 0
        assert mgr.status() == "enabled"
        assert run_autostart(SimpleNamespace(on=False, off=True, status=False), manager=mgr) == 0
        assert mgr.status() == "off"

    def test_on_conflict_returns_nonzero(self, tmp_path: Path) -> None:
        backend = FakeBackend()
        mgr = _manager(tmp_path, backend)
        backend.seed(
            mgr.shortcut_path,
            ShortcutInfo(target="", description="", is_link_or_reparse=True),
        )
        assert run_autostart(SimpleNamespace(on=True, off=False, status=False), manager=mgr) == 1


# ---------------------------------------------------------------------------
# Endurecimiento de auditoría (microcommit 2)
# ---------------------------------------------------------------------------


class TestTargetResolution:
    def test_frozen_console_exe_targets_sibling_gui(self, tmp_path: Path) -> None:
        # Lanzado desde asuna-consola.exe (congelado): el destino es el ASUNA.exe
        # HERMANO, nunca el ejecutable de consola.
        exe = tmp_path / "asuna-consola.exe"
        target, working_dir = resolve_gui_target(frozen=True, executable=exe)
        assert target == str(tmp_path / "ASUNA.exe")
        assert Path(target).name == "ASUNA.exe"
        assert "asuna-consola.exe" not in target
        # Working dir = carpeta onedir que contiene ambos ejecutables.
        assert working_dir == str(tmp_path)

    def test_development_refuses_typed(self, tmp_path: Path) -> None:
        # No congelado: se niega con error tipado; jamás produce un destino hacia
        # python.exe o el repositorio.
        with pytest.raises(AutostartUnavailableError):
            resolve_gui_target(frozen=False, executable=tmp_path / "python.exe")

    def test_target_with_spaces_and_accents(self, tmp_path: Path) -> None:
        onedir = tmp_path / "Árchivos de programa" / "ASUNA (edición)"
        exe = onedir / "asuna-consola.exe"
        target, working_dir = resolve_gui_target(frozen=True, executable=exe)
        assert target == str(onedir / "ASUNA.exe")
        assert working_dir == str(onedir)
        # La política funciona íntegra con esos valores.
        backend = FakeBackend()
        mgr = AutostartManager(
            startup_dir=tmp_path / "Startup",
            target=target,
            working_dir=working_dir,
            backend=backend,
        )
        assert mgr.enable() == "enabled"
        assert mgr.status() == "enabled"
        assert backend.writes[0]["target"] == target
        assert backend.writes[0]["working_dir"] == working_dir


class TestStartupDir:
    def test_appdata_absent_fails_typed_without_touching_cwd(self) -> None:
        with pytest.raises(AutostartUnavailableError):
            default_startup_dir({})
        with pytest.raises(AutostartUnavailableError):
            default_startup_dir({"APPDATA": "   "})

    def test_appdata_present_builds_startup_path(self, tmp_path: Path) -> None:
        path = default_startup_dir({"APPDATA": str(tmp_path)})
        assert path == tmp_path / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"

    def test_dev_run_autostart_on_does_not_write(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # En desarrollo, default_manager lanza y `--on` se niega sin escribir.
        import asuna.interfaces.desktop.autostart as autostart_mod

        def _refuse(startup_dir=None):  # noqa: ANN001
            raise AutostartUnavailableError("desarrollo")

        monkeypatch.setattr(autostart_mod, "default_manager", _refuse)
        code = run_autostart(SimpleNamespace(on=True, off=False, status=False))
        assert code == 1  # negativa; ningún backend, ninguna escritura


class TestWorkingDirConflict:
    def test_marker_and_target_ok_but_workdir_differs_is_conflict(
        self, tmp_path: Path
    ) -> None:
        backend = FakeBackend()
        mgr = _manager(tmp_path, backend)
        # Marcador y destino nuestros, pero working dir DISTINTO (legible).
        backend.seed(
            mgr.shortcut_path,
            ShortcutInfo(
                target=OUR_TARGET,
                description=MARKER,
                is_link_or_reparse=False,
                working_dir=r"C:\Otro\lugar",
            ),
        )
        assert mgr.status() == "foreign"
        assert mgr.enable() == "conflict"
        assert backend.writes == []
        assert mgr.disable() == "left_foreign"
        assert backend.deletes == []

    def test_unreadable_workdir_does_not_block_match(self, tmp_path: Path) -> None:
        # working_dir vacío = no legible: no descarta la coincidencia.
        backend = FakeBackend()
        mgr = _manager(tmp_path, backend)
        backend.seed(
            mgr.shortcut_path,
            ShortcutInfo(
                target=OUR_TARGET,
                description=MARKER,
                is_link_or_reparse=False,
                working_dir="",
            ),
        )
        assert mgr.status() == "enabled"


class TestDeleteTOCTOU:
    def test_shortcut_changed_between_read_and_delete_is_not_deleted(
        self, tmp_path: Path
    ) -> None:
        # El backend re-valida en delete contra el estado ACTUAL. Aunque Python
        # haya leído "nuestro", si cambió antes del borrado, NO se borra.
        our = ShortcutInfo(
            target=OUR_TARGET,
            description=MARKER,
            is_link_or_reparse=False,
            working_dir=OUR_WORKDIR,
        )
        changed = ShortcutInfo(
            target=r"C:\Secuestrado\otro.exe",
            description=MARKER,
            is_link_or_reparse=False,
            working_dir=OUR_WORKDIR,
        )

        class RaceBackend:
            def __init__(self) -> None:
                self.deletes: list[str] = []

            def read(self, path):  # noqa: ANN001
                return our  # lectura de Python: parece nuestro

            def write(self, path, **kw):  # noqa: ANN001
                raise AssertionError("no debe escribir")

            def delete(self, path, *, expected_target, expected_description, expected_working_dir=""):  # noqa: ANN001
                # Estado ACTUAL cambiado: re-validación falla ⇒ no borra.
                if _normcase(changed.target) != _normcase(expected_target):
                    return False
                self.deletes.append(str(path))
                return True

        backend = RaceBackend()
        mgr = AutostartManager(
            startup_dir=tmp_path / "Startup",
            target=OUR_TARGET,
            working_dir=OUR_WORKDIR,
            backend=backend,
        )
        assert mgr.disable() == "left_foreign"
        assert backend.deletes == []  # cero borrados de un acceso cambiado
