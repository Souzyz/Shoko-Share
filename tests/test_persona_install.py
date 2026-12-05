"""Pruebas de la instalación atómica de la Persona de fábrica (persona/install.py).

Cubren F-4 de la arquitectura C10: instalación solo si no existe, publicación
atómica, nunca sobrescribir/fusionar, cancelación sin Persona parcial y staging
seguro (no seguir enlaces, no borrar staging dudoso/ajeno/fuera del padre).

Todas usan directorios temporales: JAMÁS tocan la Persona real de C:\\ASUNA.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from asuna.persona.install import (
    STAGING_MARKER,
    STAGING_PREFIX,
    _is_own_staging,
    ensure_factory_persona,
    factory_persona_source,
)
from asuna.persona.loader import PERSONA_FILES, PersonaLoader


def _fake_factory(tmp_path: Path) -> Path:
    src = tmp_path / "factory_src"
    src.mkdir()
    for name in ("principios.md", "comunicacion.md", "limites.md"):
        (src / name).write_text(f"# {name}\ncontenido de {name}\n", encoding="utf-8")
    (src / "preferencias.yaml").write_text(
        "idioma:\n  principal: es-MX\n", encoding="utf-8"
    )
    return src


def _make_symlink(link: Path, target: Path) -> bool:
    """Crea un symlink de directorio; devuelve False si el SO no lo permite
    (p. ej. Windows sin privilegio), para poder saltar la prueba con honestidad."""
    try:
        link.symlink_to(target, target_is_directory=True)
        return True
    except (OSError, NotImplementedError):
        return False


class TestFactoryResource:
    def test_source_has_the_four_persona_files(self) -> None:
        source = factory_persona_source()
        assert source.is_dir()
        for name in PERSONA_FILES:
            assert (source / name).is_file()

    def test_installed_factory_persona_is_loadable(self, tmp_path: Path) -> None:
        persona_dir = tmp_path / "persona"
        assert ensure_factory_persona(persona_dir) is True
        # La Persona instalada desde el recurso REAL carga sin errores.
        persona = PersonaLoader(persona_dir).load()
        assert "ASUNA" in persona.system_block()


class TestAtomicInstall:
    def test_installs_when_missing(self, tmp_path: Path) -> None:
        persona_dir = tmp_path / "persona"
        assert ensure_factory_persona(persona_dir, factory_source=_fake_factory(tmp_path)) is True
        for name in ("principios.md", "comunicacion.md", "limites.md", "preferencias.yaml"):
            assert (persona_dir / name).is_file()
        # El destino final queda LIMPIO: sin marcador de staging.
        assert not (persona_dir / STAGING_MARKER).exists()
        # Sin stagings residuales en el padre.
        assert not any(p.name.startswith(STAGING_PREFIX) for p in tmp_path.iterdir())

    def test_never_overwrites_existing_persona(self, tmp_path: Path) -> None:
        persona_dir = tmp_path / "persona"
        persona_dir.mkdir()
        sentinel = persona_dir / "principios.md"
        sentinel.write_text("PERSONA EDITADA POR MAX", encoding="utf-8")
        assert ensure_factory_persona(persona_dir, factory_source=_fake_factory(tmp_path)) is False
        # Intacta: ni sobrescrita ni fusionada.
        assert sentinel.read_text(encoding="utf-8") == "PERSONA EDITADA POR MAX"
        assert not (persona_dir / "comunicacion.md").exists()

    def test_cancellation_midway_leaves_no_partial_persona(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        persona_dir = tmp_path / "persona"
        import asuna.persona.install as install_mod

        calls = {"n": 0}
        real_copy = install_mod.shutil.copy2

        def _explode(src: Path, dst: Path) -> None:
            calls["n"] += 1
            if calls["n"] >= 2:
                raise OSError("fallo simulado a mitad de la copia")
            real_copy(src, dst)

        monkeypatch.setattr(install_mod.shutil, "copy2", _explode)
        with pytest.raises(OSError):
            ensure_factory_persona(persona_dir, factory_source=_fake_factory(tmp_path))
        # No hay Persona final ni staging residual.
        assert not persona_dir.exists()
        assert not any(p.name.startswith(STAGING_PREFIX) for p in tmp_path.iterdir())


class TestStagingSecurity:
    def test_own_orphan_staging_is_recovered(self, tmp_path: Path) -> None:
        persona_dir = tmp_path / "persona"
        # Staging propio válido (marcador + directorio real, hijo directo).
        orphan = tmp_path / f"{STAGING_PREFIX}viejo"
        orphan.mkdir()
        (orphan / STAGING_MARKER).write_text("x", encoding="utf-8")
        assert ensure_factory_persona(persona_dir, factory_source=_fake_factory(tmp_path)) is True
        # El huérfano validado se eliminó y la Persona quedó instalada.
        assert not orphan.exists()
        assert (persona_dir / "principios.md").is_file()

    def test_staging_name_without_marker_is_left_intact(self, tmp_path: Path) -> None:
        persona_dir = tmp_path / "persona"
        suspicious = tmp_path / f"{STAGING_PREFIX}ajeno"
        suspicious.mkdir()
        (suspicious / "algo_importante.txt").write_text("NO BORRAR", encoding="utf-8")
        # Sin marcador: no es nuestro. Se deja intacto.
        assert ensure_factory_persona(persona_dir, factory_source=_fake_factory(tmp_path)) is True
        assert suspicious.is_dir()
        assert (suspicious / "algo_importante.txt").read_text(encoding="utf-8") == "NO BORRAR"

    def test_symlink_staging_is_never_followed_or_deleted(self, tmp_path: Path) -> None:
        foreign = tmp_path / "ajeno_real"
        foreign.mkdir()
        (foreign / "tesoro.txt").write_text("DATOS AJENOS", encoding="utf-8")
        link = tmp_path / f"{STAGING_PREFIX}enlace"
        if not _make_symlink(link, foreign):
            pytest.skip("El SO no permite crear symlinks sin privilegio (Windows).")
        persona_dir = tmp_path / "persona"
        assert ensure_factory_persona(persona_dir, factory_source=_fake_factory(tmp_path)) is True
        # El enlace y su objetivo quedan intactos: nunca se siguió ni se borró.
        assert link.is_symlink()
        assert (foreign / "tesoro.txt").read_text(encoding="utf-8") == "DATOS AJENOS"

    def test_is_own_staging_requires_real_dir_with_marker(self, tmp_path: Path) -> None:
        # Directorio real con marcador y hijo directo: reconocido.
        good = tmp_path / f"{STAGING_PREFIX}bueno"
        good.mkdir()
        (good / STAGING_MARKER).write_text("x", encoding="utf-8")
        assert _is_own_staging(good, tmp_path) is True
        # Sin marcador: no reconocido.
        nomark = tmp_path / f"{STAGING_PREFIX}sinmarca"
        nomark.mkdir()
        assert _is_own_staging(nomark, tmp_path) is False
        # No es hijo directo del padre indicado: no reconocido.
        assert _is_own_staging(good, tmp_path / "otro") is False

    @pytest.mark.skipif(sys.platform != "win32", reason="reparse point es de Windows")
    def test_reparse_point_is_rejected_on_windows(self, tmp_path: Path) -> None:
        # Certificación Windows: una junction (reparse point) con nombre de
        # staging NO debe reconocerse como propia. Se crea con `mklink /J`.
        import subprocess

        target = tmp_path / "objetivo_junction"
        target.mkdir()
        junction = tmp_path / f"{STAGING_PREFIX}junction"
        result = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(junction), str(target)],
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            pytest.skip("No se pudo crear la junction en este entorno.")
        assert _is_own_staging(junction, tmp_path) is False
