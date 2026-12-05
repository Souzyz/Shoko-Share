"""Configuración de logs de ASUNA: estructurados, rotativos y redactados.

Solo biblioteca estándar. Dos handlers: consola (formato humano breve) y
archivo local rotativo en `data/logs/asuna.log` con líneas JSON (una por
evento: marca de tiempo UTC, nivel, logger, mensaje y excepción si la hay).
Tamaño máximo y número de respaldos vienen de Settings.

El filtro de redacción (`security/redaction.py`) se instala en TODOS los
handlers, de modo que ningún registro —propio o de loggers hijos— se escribe
sin pasar por él. Los secretos presentes en Settings (clave maestra, clave
del proveedor LLM) se registran como secretos conocidos del redactor.

`setup_logging` es idempotente: llamarla de nuevo reemplaza los handlers que
ella misma instaló, sin duplicar handlers ni mensajes.
"""

from __future__ import annotations

import json
import logging
import sys
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler

from asuna.config.settings import AsunaSettings
from asuna.security.redaction import RedactionFilter, Redactor

ROOT_LOGGER_NAME = "asuna"
LOG_FILE_NAME = "asuna.log"

_MANAGED_TAG = "_asuna_managed_handler"


class JsonLineFormatter(logging.Formatter):
    """Una línea JSON por evento, con marca de tiempo en UTC."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, object] = {
            "ts": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        if record.exc_info and not record.exc_text:
            record.exc_text = self.formatException(record.exc_info)
        if record.exc_text:
            payload["exception"] = record.exc_text
        if record.stack_info:
            payload["stack"] = record.stack_info
        return json.dumps(payload, ensure_ascii=False)


def setup_logging(
    settings: AsunaSettings, redactor: Redactor | None = None
) -> logging.Logger:
    """Configura y devuelve el logger raíz `asuna`. Idempotente."""
    if redactor is None:
        redactor = Redactor()
    if settings.master_key is not None:
        redactor.add_secret(settings.master_key.get_secret_value())
    if settings.llm.api_key is not None:
        redactor.add_secret(settings.llm.api_key.get_secret_value())
    redaction_filter = RedactionFilter(redactor)

    logger = logging.getLogger(ROOT_LOGGER_NAME)
    logger.setLevel(settings.logging.level)
    logger.propagate = False

    # Idempotencia: retirar y cerrar los handlers instalados por esta función
    # en llamadas anteriores, sin tocar handlers ajenos.
    for handler in list(logger.handlers):
        if getattr(handler, _MANAGED_TAG, False):
            logger.removeHandler(handler)
            handler.close()

    # Política: ningún handler del logger `asuna` escribe sin pasar por la
    # redacción. En cada reconfiguración, todo handler que permanece pierde
    # cualquier RedactionFilter anterior (con secretos viejos) y recibe
    # exactamente el filtro del Redactor actual; quien instale un handler
    # después de esta llamada debe volver a ejecutar setup_logging.
    for handler in logger.handlers:
        for existing_filter in list(handler.filters):
            if isinstance(existing_filter, RedactionFilter):
                handler.removeFilter(existing_filter)
        handler.addFilter(redaction_filter)

    log_dir = settings.paths.log_dir
    log_dir.mkdir(parents=True, exist_ok=True)

    file_handler = RotatingFileHandler(
        log_dir / LOG_FILE_NAME,
        maxBytes=settings.logging.max_bytes,
        backupCount=settings.logging.backup_count,
        encoding="utf-8",
    )
    file_handler.setFormatter(JsonLineFormatter())

    console_handler = logging.StreamHandler(sys.stderr)
    console_handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s")
    )

    for handler in (file_handler, console_handler):
        handler.addFilter(redaction_filter)
        setattr(handler, _MANAGED_TAG, True)
        logger.addHandler(handler)

    return logger
