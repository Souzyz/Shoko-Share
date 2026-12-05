"""Pruebas del filtro de redacción inspeccionando la salida final escrita."""

from __future__ import annotations

import io
import logging

import pytest

from asuna.security.redaction import REDACTED, RedactionFilter, Redactor
from asuna.security.secrets import generate_master_key


@pytest.fixture
def capture():
    """Logger aislado con un handler cuyo filtro es la redacción,
    escribiendo a un buffer que representa la salida final."""
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(logging.Formatter("%(name)s %(levelname)s %(message)s"))
    redactor = Redactor()
    handler.addFilter(RedactionFilter(redactor))

    logger = logging.getLogger("asuna_prueba")
    logger.setLevel(logging.DEBUG)
    logger.handlers = [handler]
    logger.propagate = False

    yield logger, stream, redactor

    logger.handlers = []


def output(stream: io.StringIO) -> str:
    return stream.getvalue()


class TestPatterns:
    def test_emails_are_redacted(self, capture) -> None:
        logger, stream, _ = capture
        logger.info("correo recibido de max.trampa@example.com hoy")
        assert "max.trampa@example.com" not in output(stream)
        assert REDACTED in output(stream)

    def test_authorization_and_bearer(self, capture) -> None:
        logger, stream, _ = capture
        logger.info("Authorization: Bearer TRAMPA.abc123.def456")
        logger.info("cabecera authorization=TokenTrampa999")
        text = output(stream)
        assert "TRAMPA.abc123.def456" not in text
        assert "TokenTrampa999" not in text

    def test_api_keys_and_tokens(self, capture) -> None:
        logger, stream, _ = capture
        logger.info("usando api_key=sk-TRAMPA1234567890abc")
        logger.info("token: 'TRAMPA-token-xyz'")
        logger.info("clave AIzaTRAMPA-google-key-123 detectada")
        logger.info("password=TrampaSecreta1")
        text = output(stream)
        for trap in (
            "sk-TRAMPA1234567890abc",
            "TRAMPA-token-xyz",
            "AIzaTRAMPA-google-key-123",
            "TrampaSecreta1",
        ):
            assert trap not in text

    def test_fernet_key_and_token(self, capture) -> None:
        logger, stream, _ = capture
        fernet_key = generate_master_key()
        fernet_token = "gAAAAABlTrampaTokenCifrado123456789"
        logger.info("clave fernet %s y token %s", fernet_key, fernet_token)
        text = output(stream)
        assert fernet_key not in text
        assert fernet_token not in text

    def test_labeled_body_is_fully_redacted_without_sensitive_patterns(
        self, capture
    ) -> None:
        # Cuerpo privado ordinario: sin correos, tokens, tarjetas ni códigos.
        logger, stream, _ = capture
        logger.info("body: Hola, nos vemos mañana en la biblioteca a las cinco")
        logger.info("message_body=Recuerda llevar los apuntes de la clase")
        logger.info('respuesta {"email_body": "Estimado profesor, adjunto la tarea"}')
        logger.info("cuerpo del mensaje: Compra pan cuando salgas")
        text = output(stream)
        for private in (
            "nos vemos mañana en la biblioteca",
            "Recuerda llevar los apuntes",
            "Estimado profesor, adjunto la tarea",
            "Compra pan cuando salgas",
        ):
            assert private not in text
        assert text.count(REDACTED) >= 4

    def test_multiline_bodies_are_fully_redacted(self, capture) -> None:
        logger, stream, _ = capture
        logger.info(
            "cuerpo del mensaje: Primera línea privada del correo\n"
            "Segunda línea privada con la despedida"
        )
        logger.info(
            "body: línea uno del recado\n"
            "línea dos con detalles\n"
            "línea tres de cierre"
        )
        text = output(stream)
        for private in (
            "Primera línea privada del correo",
            "Segunda línea privada con la despedida",
            "línea uno del recado",
            "línea dos con detalles",
            "línea tres de cierre",
        ):
            assert private not in text
        assert text.count(REDACTED) >= 2

    def test_message_body_traps(self, capture) -> None:
        logger, stream, _ = capture
        logger.info(
            "cuerpo del mensaje: Estimado el usuario, tu código de verificación: 482913. "
            "Tarjeta 4111 1111 1111 1111. Escríbeme a profe@uni.mx"
        )
        text = output(stream)
        assert "482913" not in text
        assert "4111 1111 1111 1111" not in text
        assert "profe@uni.mx" not in text


class TestKnownSecrets:
    def test_registered_secret_is_redacted_anywhere(self, capture) -> None:
        logger, stream, redactor = capture
        redactor.add_secret("VALOR-TRAMPA-CONOCIDO")
        logger.info("arrancando con la clave maestra VALOR-TRAMPA-CONOCIDO cargada")
        assert "VALOR-TRAMPA-CONOCIDO" not in output(stream)
        assert REDACTED in output(stream)

    def test_short_or_empty_secrets_are_ignored(self) -> None:
        redactor = Redactor()
        redactor.add_secret(None)
        redactor.add_secret("  ")
        redactor.add_secret("ab")
        assert redactor.redact("texto con ab dentro") == "texto con ab dentro"


class TestLoggingIntegration:
    def test_args_are_interpolated_then_redacted(self, capture) -> None:
        logger, stream, _ = capture
        logger.info("intento con token %s del usuario %s", "sk-TRAMPA987654321", "max")
        text = output(stream)
        assert "sk-TRAMPA987654321" not in text
        assert "max" in text

    def test_child_loggers_are_covered(self, capture) -> None:
        logger, stream, _ = capture
        child = logging.getLogger("asuna_prueba.tools.calendar")
        child.info("token del hijo: sk-TRAMPAhijo123456")
        text = output(stream)
        assert "sk-TRAMPAhijo123456" not in text
        assert "asuna_prueba.tools.calendar" in text

    def test_exceptions_are_redacted(self, capture) -> None:
        logger, stream, _ = capture
        try:
            raise ValueError("fallo con token sk-TRAMPAexc999999 en la llamada")
        except ValueError:
            logger.exception("error procesando")
        text = output(stream)
        assert "Traceback" in text
        assert "sk-TRAMPAexc999999" not in text

    def test_original_objects_are_not_mutated(self, capture) -> None:
        logger, stream, _ = capture
        payload = {"api_key": "sk-TRAMPAdict12345"}
        logger.info("payload recibido: %s", payload)
        assert payload == {"api_key": "sk-TRAMPAdict12345"}
        assert "sk-TRAMPAdict12345" not in output(stream)

    def test_malformed_args_still_redact(self, capture) -> None:
        logger, stream, _ = capture
        # Interpolación inválida (%d con str): no debe filtrar el token.
        logger.info("valor %d", "sk-TRAMPAmal123456")
        assert "sk-TRAMPAmal123456" not in output(stream)

    def test_redaction_happens_before_the_handler_writes(self, capture) -> None:
        logger, stream, _ = capture

        seen: list[str] = []

        class SpyHandler(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                seen.append(record.getMessage())

        spy = SpyHandler()
        spy.addFilter(RedactionFilter(Redactor()))
        logger.addHandler(spy)
        logger.info("token %s", "sk-TRAMPAspy1234567")
        assert seen and "sk-TRAMPAspy1234567" not in seen[0]
