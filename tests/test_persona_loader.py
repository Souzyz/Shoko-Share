"""Pruebas del loader y la composición de Persona."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from asuna.persona.loader import (
    PERSONA_FILES,
    Persona,
    PersonaError,
    PersonaLoader,
)

VALID_FILES = {
    "principios.md": "# Principios\nSoy ASUNA, una sola identidad continua.",
    "comunicacion.md": "# Comunicación\nHablo español mexicano natural.",
    "preferencias.yaml": (
        "idioma:\n"
        "  principal: es-MX\n"
        "trato:\n"
        "  tono: cercano\n"
        "  humor_ligero: true\n"
    ),
    "limites.md": "# Límites\nNo invento hechos.",
}


@pytest.fixture
def persona_dir(tmp_path: Path) -> Path:
    directory = tmp_path / "persona"
    directory.mkdir()
    for name, content in VALID_FILES.items():
        (directory / name).write_text(content, encoding="utf-8")
    return directory


class TestLoad:
    def test_loads_all_fields_typed(self, persona_dir: Path) -> None:
        persona = PersonaLoader(persona_dir).load()
        assert isinstance(persona, Persona)
        assert "identidad continua" in persona.principios
        assert "español mexicano" in persona.comunicacion
        assert persona.preferencias["idioma"]["principal"] == "es-MX"
        assert persona.preferencias["trato"]["humor_ligero"] is True
        assert "No invento hechos" in persona.limites

    def test_system_block_has_fixed_section_order(self, persona_dir: Path) -> None:
        # Límites PRIMERO: son reglas operativas obligatorias y ninguna
        # instrucción posterior de la Persona debe competir con ellas.
        block = PersonaLoader(persona_dir).load().system_block()
        positions = [
            block.index("## Límites"),
            block.index("## Principios"),
            block.index("## Comunicación"),
            block.index("## Preferencias"),
        ]
        assert positions == sorted(positions)
        assert block.startswith("# Persona de ASUNA")

    def test_composition_is_deterministic(self, persona_dir: Path) -> None:
        loader = PersonaLoader(persona_dir)
        assert loader.load().system_block() == loader.load().system_block()

    def test_preferences_render_booleans_in_spanish(
        self, persona_dir: Path
    ) -> None:
        block = PersonaLoader(persona_dir).load().system_block()
        assert "humor_ligero: sí" in block
        assert "principal: es-MX" in block


class TestReload:
    def test_disk_changes_apply_without_restart(self, persona_dir: Path) -> None:
        loader = PersonaLoader(persona_dir)
        assert "más directa" not in loader.load().comunicacion
        (persona_dir / "comunicacion.md").write_text(
            "# Comunicación\nAhora soy más directa.", encoding="utf-8"
        )
        assert "más directa" in loader.load().comunicacion


class TestValidation:
    @pytest.mark.parametrize("missing", PERSONA_FILES)
    def test_missing_file_names_the_file(
        self, persona_dir: Path, missing: str
    ) -> None:
        (persona_dir / missing).unlink()
        with pytest.raises(PersonaError, match=missing):
            PersonaLoader(persona_dir).load()

    @pytest.mark.parametrize("empty", PERSONA_FILES)
    def test_empty_file_is_rejected(self, persona_dir: Path, empty: str) -> None:
        (persona_dir / empty).write_text("   \n", encoding="utf-8")
        with pytest.raises(PersonaError, match="vac"):
            PersonaLoader(persona_dir).load()

    def test_invalid_yaml_is_a_clear_error(self, persona_dir: Path) -> None:
        (persona_dir / "preferencias.yaml").write_text(
            "gustos:\n  - listas no soportadas\n", encoding="utf-8"
        )
        with pytest.raises(PersonaError, match="preferencias.yaml"):
            PersonaLoader(persona_dir).load()

    def test_non_utf8_file_is_rejected(self, persona_dir: Path) -> None:
        (persona_dir / "limites.md").write_bytes(b"l\xedmites en latin-1")
        with pytest.raises(PersonaError, match="UTF-8"):
            PersonaLoader(persona_dir).load()

    def test_missing_directory(self, tmp_path: Path) -> None:
        with pytest.raises(PersonaError, match="directorio"):
            PersonaLoader(tmp_path / "no_existe").load()


class TestPrivacy:
    def test_persona_content_is_never_logged(
        self, persona_dir: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.DEBUG):
            PersonaLoader(persona_dir).load()
        assert "identidad continua" not in caplog.text
        assert "es-MX" not in caplog.text
        assert "No invento hechos" not in caplog.text

    def test_block_contains_only_the_four_files(self, persona_dir: Path) -> None:
        # Nada de configuración interna, rutas ni secretos en el bloque.
        block = PersonaLoader(persona_dir).load().system_block()
        assert str(persona_dir) not in block
        assert "ASUNA_MASTER_KEY" not in block
        assert "api_key" not in block
