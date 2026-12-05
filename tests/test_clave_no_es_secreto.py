"""Defecto DEMOSTRADO, no corregido aquí: «clave:» en español normal impide
guardar el intercambio.

Encontrado con el arnés ya corregido, durante el experimento de persona. El
detector de material secreto trata `clave` como nombre de campo de credencial,
así que una frase española corriente del tipo «La clave: actuar rápido» hace
que `contains_secret_material` devuelva True. La sesión rechaza entonces el
intercambio completo (`InvalidTurnError`), la respuesta se ve en pantalla pero
NO queda en el historial, y el turno siguiente pierde esa continuidad.

Ocurrió de verdad, con conversaciones sintéticas, en los casos `G-5` (quitar
una mancha de café) y `C-CONT-1` (montar una estantería), que es justamente el
caso de continuidad del corpus.

**Clasificación corregida tras la revisión de Pixel.** La entrega anterior
metía «Mi clave: paciencia» y «clave = constancia» en el mismo saco que el
resto y las llamaba negativos limpios. No lo son: en español eso puede ser una
frase hecha o puede ser una contraseña. Son AMBIGUAS, y ninguna regla futura
debe convertirlas en negativos seguros. Las inequívocamente figuradas son
otras.

Por qué no se corrige aquí: tocar `_KV_SECRET` cambia el redactor globalmente,
y esta orden lo prohíbe. Un falso negativo significa guardar una contraseña
real en la base de datos de sesión. La propuesta y sus criterios de aceptación
están en `docs/propuestas_cerebro_local.md` y en
`tests/test_clave_propuesta.py`.
"""

from __future__ import annotations

import pytest

from asuna.security.redaction import contains_secret_material

# Figurado inequívoco: «clave» significa «lo importante», y lo que sigue es un
# consejo, no un valor. Aun así hoy se bloquean.
FIGURADO = (
    "La clave: actuar rápido antes de que la mancha seque.",
    "Clave: no frotar, dar toquecitos.",
    "La clave: nivelar antes de atornillar.",
)

# AMBIGUO: puede ser frase hecha o puede ser una contraseña. No son negativos
# limpios y no deben tratarse como tales.
AMBIGUO = (
    "Mi clave: paciencia.",
    "clave = constancia",
    "clave: girasol",
)

# Credenciales inequívocas, todas inventadas para esta prueba.
CREDENCIALES = (
    "api_key: sk-abcdefghijklmnop",
    "password: Sup3rSecreta2026",
    "token=abcdef123456",
    "Authorization: Bearer abcdefghijklmnop",
    "mi contraseña: girasol",
    "mi clave: 1234",
)


class TestDefectoVigente:
    @pytest.mark.parametrize("texto", FIGURADO)
    def test_el_figurado_inequivoco_se_marca_como_secreto(self, texto: str) -> None:
        """Conducta actual, documentada. No es la deseada."""
        assert contains_secret_material(texto) is True

    @pytest.mark.parametrize("texto", AMBIGUO)
    def test_lo_ambiguo_tambien_se_marca(self, texto: str) -> None:
        """Aquí bloquear es defendible: podría ser una contraseña."""
        assert contains_secret_material(texto) is True

    def test_una_frase_sin_dos_puntos_no_se_marca(self) -> None:
        """El disparador es el separador, no la palabra."""
        assert contains_secret_material("La clave es el agua fría.") is False


class TestLoQueNoDebeRomperse:
    @pytest.mark.parametrize("texto", CREDENCIALES)
    def test_las_credenciales_se_siguen_detectando(self, texto: str) -> None:
        assert contains_secret_material(texto) is True

    def test_una_contrasena_corta_y_alfabetica_tambien(self) -> None:
        """Ninguna regla de longitud o complejidad puede dejar pasar esto."""
        for texto in ("mi contraseña: abc", "mi contraseña: girasol",
                      "password: sol"):
            assert contains_secret_material(texto) is True, texto

    def test_texto_normal_sigue_limpio(self) -> None:
        for texto in ("Holal usuario, ¿qué tal la mañana?",
                      "Hierve el huevo unos diez minutos.",
                      "Te lo apunto para mañana a las nueve."):
            assert contains_secret_material(texto) is False


class TestEfectoObservado:
    def test_el_turno_afectado_no_llega_al_historial(self) -> None:
        """El puente entre el detector y lo que se midió: si el texto de la
        respuesta contiene el patrón, la sesión rechaza el intercambio."""
        from asuna.config.settings import SessionSettings
        from asuna.core.session import InvalidTurnError, SessionService

        servicio = SessionService.__new__(SessionService)
        servicio._settings = SessionSettings()  # noqa: SLF001
        servicio._known_secrets = ()  # noqa: SLF001
        with pytest.raises(InvalidTurnError, match="secreto"):
            servicio._validate_text(  # noqa: SLF001
                "La clave: actuar rápido antes de que seque.",
                "El turno", SessionSettings().max_turn_chars)
