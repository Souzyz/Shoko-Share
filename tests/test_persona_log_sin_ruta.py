"""Reauditoría de Pixel (2026-09-08), punto 4: privacidad del evento DEBUG.

`PersonaLoader.load()` registraba el directorio COMPLETO de persona a nivel
DEBUG. El comentario decía «solo el evento; jamás el contenido», y era cierto
del contenido y falso de la ruta: en la máquina del usuario esa ruta lleva su
nombre de usuario, y el redactor no la borra (Pixel lo comprobó con una ruta
Windows sintética). Con `--verbose` o con el nivel en DEBUG, el log del
programa acaba nombrando el perfil de quien lo ejecuta.

El evento sigue existiendo: se conserva el diagnóstico, sin la ruta.
"""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from asuna.persona.loader import PersonaLoader
from asuna.security.redaction import Redactor

# Ruta FICTICIA con la forma exacta que preocupa: usuario en el camino.
USUARIO_FICTICIO = "USUARIO_SINTETICO_DE_PRUEBA"

PERSONA = {
    "principios.md": "Acompano con calma.",
    "comunicacion.md": "Frases cortas.",
    "preferencias.yaml": "idioma:\n  principal: es-MX\n",
    "limites.md": "No afirmo capacidades que no tengo.",
}


@pytest.fixture()
def directorio(tmp_path: Path) -> Path:
    persona = tmp_path / "Users" / USUARIO_FICTICIO / "ASUNA" / "persona"
    persona.mkdir(parents=True)
    for nombre, contenido in PERSONA.items():
        (persona / nombre).write_text(contenido, encoding="utf-8")
    return persona


class TestElEventoNoLlevaRuta:
    def test_el_log_no_nombra_al_usuario(self, directorio: Path,
                                         caplog: pytest.LogCaptureFixture) -> None:
        with caplog.at_level(logging.DEBUG, logger="asuna.persona.loader"):
            PersonaLoader(directorio).load()
        registrado = "\n".join(r.getMessage() for r in caplog.records)
        assert USUARIO_FICTICIO not in registrado
        assert str(directorio) not in registrado
        assert "persona" in registrado.lower()

    def test_el_diagnostico_se_conserva(self, directorio: Path,
                                        caplog: pytest.LogCaptureFixture) -> None:
        """Quitar la ruta no es suprimir el evento."""
        with caplog.at_level(logging.DEBUG, logger="asuna.persona.loader"):
            PersonaLoader(directorio).load()
        assert [r for r in caplog.records if r.levelno == logging.DEBUG]

    def test_tampoco_viaja_el_contenido(self, directorio: Path,
                                        caplog: pytest.LogCaptureFixture) -> None:
        with caplog.at_level(logging.DEBUG, logger="asuna.persona.loader"):
            PersonaLoader(directorio).load()
        registrado = "\n".join(r.getMessage() for r in caplog.records)
        assert "Acompano con calma" not in registrado

    def test_el_redactor_no_borra_rutas_windows(self) -> None:
        """Por qué no bastaba con confiar en el redactor: no es su trabajo, y
        cambiarlo globalmente es otra decisión, con su propia política."""
        ruta = rf"C:\Users\{USUARIO_FICTICIO}\ASUNA\persona"
        assert Redactor().redact(ruta) == ruta


class TestLosErroresSiSiguenDiciendoDonde:
    """Las excepciones de configuración conservan la ruta a propósito: van a
    quien está arreglando su instalación, no al log rutinario. Queda
    inventariado como política aparte, no se cambia aquí."""

    def test_falta_el_directorio(self, tmp_path: Path) -> None:
        from asuna.persona.loader import PersonaError

        ausente = tmp_path / "no_existe"
        with pytest.raises(PersonaError, match="no_existe"):
            PersonaLoader(ausente).load()

    def test_falta_un_archivo(self, directorio: Path) -> None:
        from asuna.persona.loader import PersonaError

        (directorio / "limites.md").unlink()
        with pytest.raises(PersonaError, match="limites.md"):
            PersonaLoader(directorio).load()
