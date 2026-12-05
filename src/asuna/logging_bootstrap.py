"""Arranque de logging en DOS ETAPAS, seguro ante fallos de configuración.

Motivación (C10.2): el logging necesita las rutas (dónde escribir) y los
secretos reales (qué redactar), pero construir `AsunaSettings` puede fallar
—y su `ValidationError` puede arrastrar el valor de entrada (`input_value`),
incluido un secreto—. No se puede, por tanto, esperar a tener Settings para
poder registrar con seguridad un fallo de Settings.

Solución:

- **Etapa 1** (`bootstrap_stage1`): tras resolver las ubicaciones (que no
  dependen de Settings), se instala un logger raíz mínimo, redactado y
  persistente en `data/logs`. Su Redactor no conoce aún la clave maestra
  (Settings no ha cargado), pero la redacción por patrón ya cubre claves,
  tokens y correos. Con él se puede registrar de forma segura un fallo de
  Settings: SOLO el tipo de excepción y los NOMBRES de los campos afectados
  (`safe_validation_summary`), jamás `str/repr/traceback` ni el valor de
  entrada.

- **Etapa 2** (`bootstrap_stage2`): con Settings ya cargado, se reconfigura el
  logging con nivel y rotación reales y un Redactor que conoce la clave maestra
  REAL resuelta (venga de la variable `ASUNA_MASTER_KEY` o del archivo
  `ASUNA_MASTER_KEY_FILE`) y la clave de API. Usar `settings.master_key` no
  bastaría: está vacío cuando la clave vino del archivo.

Cualquier fallo del logging (no se puede crear el directorio) DEGRADA a
consola redactada sin impedir el arranque. El logging global JAMÁS se configura
antes de conocer el subcomando: solo lo arrancan las ejecuciones reales.
"""

from __future__ import annotations

import logging
import sys
from logging.handlers import RotatingFileHandler

from asuna.config.locations import AsunaLocations
from asuna.config.settings import AsunaSettings
from asuna.logging_setup import (
    LOG_FILE_NAME,
    ROOT_LOGGER_NAME,
    _MANAGED_TAG,
    JsonLineFormatter,
    setup_logging,
)
from asuna.security.redaction import RedactionFilter, Redactor

# Parámetros de la etapa 1 (aún sin Settings): conservadores y fijos.
_STAGE1_MAX_BYTES = 1_000_000
_STAGE1_BACKUP_COUNT = 5
_CONSOLE_FORMAT = "%(asctime)s %(levelname)s %(name)s %(message)s"


class ConfigurationInvalidError(RuntimeError):
    """La configuración no es válida. Transporta SOLO los nombres saneados de
    los campos afectados, jamás valores, mensajes crudos ni el error original."""

    def __init__(self, fields: tuple[str, ...]) -> None:
        self.fields = fields
        detalle = ", ".join(fields) if fields else "(sin ubicación concreta)"
        super().__init__(f"Configuración inválida. Campos afectados: {detalle}")


def safe_validation_summary(error: object) -> tuple[str, ...]:
    """Resumen SEGURO de un `ValidationError`: solo los nombres de los campos
    (`loc`), saneados y deduplicados. Nunca lee `msg`, `input` ni `ctx`, que
    pueden contener el valor de entrada (un posible secreto)."""
    errors = getattr(error, "errors", None)
    if not callable(errors):
        return ()
    fields: list[str] = []
    for item in errors():
        loc = item.get("loc", ()) if isinstance(item, dict) else ()
        name = ".".join(str(part) for part in loc) if loc else "(raíz)"
        if name not in fields:
            fields.append(name)
    return tuple(fields)


def _clear_managed_handlers(logger: logging.Logger) -> None:
    for handler in list(logger.handlers):
        if getattr(handler, _MANAGED_TAG, False):
            logger.removeHandler(handler)
            handler.close()


def _console_handler(redaction_filter: RedactionFilter) -> logging.StreamHandler:
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter(_CONSOLE_FORMAT))
    handler.addFilter(redaction_filter)
    setattr(handler, _MANAGED_TAG, True)
    return handler


def _degrade_to_console(
    logger: logging.Logger, redactor: Redactor, level: int | str
) -> logging.Logger:
    """Instala SOLO un handler de consola redactado (sin archivo). Se usa cuando
    el directorio de logs no puede crearse: el arranque continúa y los secretos
    siguen redactándose en consola."""
    logger.setLevel(level)
    logger.propagate = False
    _clear_managed_handlers(logger)
    logger.addHandler(_console_handler(RedactionFilter(redactor)))
    logger.warning(
        "No se pudo preparar el log en archivo; se degrada a consola redactada."
    )
    return logger


def bootstrap_stage1(locations: AsunaLocations) -> logging.Logger:
    """Etapa 1: logger raíz mínimo, redactado y persistente en `data/logs`,
    ANTES de construir Settings. Redactor sin secretos conocidos (la redacción
    por patrón cubre claves, tokens y correos). Idempotente. Degrada a consola
    si el directorio no puede crearse."""
    logger = logging.getLogger(ROOT_LOGGER_NAME)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    redactor = Redactor()
    redaction_filter = RedactionFilter(redactor)
    _clear_managed_handlers(logger)

    log_dir = locations.data_dir / "logs"
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        file_handler = RotatingFileHandler(
            log_dir / LOG_FILE_NAME,
            maxBytes=_STAGE1_MAX_BYTES,
            backupCount=_STAGE1_BACKUP_COUNT,
            encoding="utf-8",
        )
    except OSError:
        return _degrade_to_console(logger, redactor, logging.INFO)
    file_handler.setFormatter(JsonLineFormatter())
    file_handler.addFilter(redaction_filter)
    setattr(file_handler, _MANAGED_TAG, True)
    logger.addHandler(file_handler)
    logger.addHandler(_console_handler(redaction_filter))
    return logger


def build_redactor(
    settings: AsunaSettings, master_key: "MasterKey | None" = None
) -> Redactor:
    """Redactor con los secretos REALES resueltos: la clave maestra y la clave
    de API. Con `master_key` FIJADO (arranque Desktop) usa esa clave EXACTA sin
    releer el archivo; sin él (CLI) la resuelve una vez de la variable o el
    archivo. Si la clave no puede resolverse (ausente o inválida), simplemente no
    se registra ese secreto: el arranque de logging nunca falla por eso."""
    from asuna.security.secrets import SecretsError, load_master_key

    redactor = Redactor()
    if master_key is not None:
        key = master_key.material()
    else:
        try:
            key = load_master_key(settings)
        except SecretsError:
            key = None
    if key is not None:
        # La clave validada en bytes ASCII; su forma en texto es lo que podría
        # aparecer en un log.
        redactor.add_secret(key.decode("ascii"))
    if settings.llm.api_key is not None:
        redactor.add_secret(settings.llm.api_key.get_secret_value())
    if settings.voice.fish_api_key is not None:
        redactor.add_secret(settings.voice.fish_api_key.get_secret_value())
    if settings.web.tavily_api_key is not None:
        redactor.add_secret(settings.web.tavily_api_key.get_secret_value())
    return redactor


def bootstrap_stage2(
    settings: AsunaSettings, redactor: Redactor | None = None
) -> logging.Logger:
    """Etapa 2: reconfigura el logging con nivel/rotación reales y un Redactor
    que conoce los secretos REALES resueltos. Degrada a consola redactada si el
    directorio de logs no puede crearse, sin impedir el arranque.

    Con `redactor` explícito (p. ej. el capturado por el lifecycle en el boot)
    NO se vuelve a resolver la clave ni a leer el archivo: se usa esa clave
    EXACTA. Sin él (camino CLI), se resuelve una vez aquí."""
    if redactor is None:
        redactor = build_redactor(settings)
    try:
        settings.paths.log_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        return _degrade_to_console(
            logging.getLogger(ROOT_LOGGER_NAME), redactor, settings.logging.level
        )
    return setup_logging(settings, redactor)
