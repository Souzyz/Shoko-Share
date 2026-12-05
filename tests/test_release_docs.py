"""Honestidad de la documentación de release (C10.9): temas obligatorios
presentes, versión real vigente, límites declarados sin sobreafirmar y cero
rutas privadas.
"""

from __future__ import annotations

from pathlib import Path

from asuna import __version__

REPO = Path(__file__).resolve().parents[1]


class TestDocDeRelease:
    def _text(self) -> str:
        return (REPO / "docs" / "desktop_release.md").read_text(encoding="utf-8")

    def _plano(self) -> str:
        """Texto con espacios normalizados: las aserciones no dependen de
        dónde caiga un salto de línea."""
        return " ".join(self._text().split())

    def test_temas_obligatorios_presentes(self) -> None:
        text = self._plano()
        for tema in (
            "onedir",
            "ZIP",
            "Requisitos y compatibilidad",
            "sin administrador",
            "Gate de clave maestra",
            "Ubicación de datos y logs",
            "ASUNA_LLM__PROVIDER=openai",
            "Ollama instalado por tu cuenta",
            "autostart --on",
            "autostart --status",
            "autostart --off",
            "Actualización / migración (offline)",
            "Respaldo manual",
            "Conserva también la clave maestra",
            "Recuperación y límites honestos",
            "Cierre, bandeja y fin de sesión",
            "Diagnóstico básico",
            "Desinstalación diferenciada",
        ):
            assert tema in text, f"falta el tema: {tema}"

    def test_desinstalacion_en_tres_operaciones_separadas(self) -> None:
        text = self._text()
        assert "Borrar la aplicación conservando los datos" in text
        assert "Desactivar el inicio con Windows" in text
        assert "Borrar los datos personales" in text
        assert "IRREVERSIBLE" in text
        assert "NO borra estos datos" in text  # onedir ≠ datos

    def test_version_real_y_build_obsoleto(self) -> None:
        text = self._text()
        assert __version__ == "0.1.0"  # esta etapa no cambia la versión
        assert "0.1.0" in text
        # El build bda73a9 vuelve a quedar OBSOLETO (nuevo comando CLI) y el
        # candidato exige reconstrucción limpia desde el HEAD final.
        assert "bda73a9" in text
        assert "OBSOLETO" in text
        assert "reconstrucción LIMPIA desde el HEAD final" in text

    def test_sin_sobreafirmaciones(self) -> None:
        text = self._text()
        # La restauración automatizada sigue aplazada: la doc lo dice.
        assert "No existe todavía una restauración Desktop automatizada" in text
        # El comando real de generación (ya existente) sustituye al
        # workaround con Python externo.
        assert "asuna-consola.exe key generate" in text
        assert "Fernet.generate_key" not in text.replace(
            "backup_database", ""
        )  # sin workaround de generación externa

    def test_proveedores_honestos(self) -> None:
        text = self._text()
        # El predeterminado ACTUAL es fake y es solo de prueba; el uso real
        # exige configuración explícita.
        assert "es **`fake`**" in text
        assert "respuestas simuladas" in text
        assert "ASUNA_LLM__PROVIDER=openai" in text
        assert "ASUNA_LLM__PROVIDER=local" in text
        assert "decisión separada del usuario" in text

    def test_migracion_vinculante_desde_desarrollo(self) -> None:
        text = self._plano()
        assert "Migración VINCULANTE desde el repositorio de desarrollo" in text
        assert "backup_database" in text
        assert "jamás se respalda una base viva" in text
        assert "Verifica tamaño y SHA-256" in text
        assert "EXACTAMENTE la misma clave maestra" in text
        assert "antes de retirar la instalación anterior" in text
        # Las cuatro superficies verificadas antes de retirar lo viejo.
        for superficie in ("Hoy", "Recordatorios", "Memoria", "Estado"):
            assert superficie in text

    def test_sin_rutas_privadas(self) -> None:
        lowered = self._text().lower()
        assert "c:\\users\\" not in lowered and "usuario-ejemplo" not in lowered
