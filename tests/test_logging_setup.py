"""Pruebas de los logs estructurados, rotativos y redactados."""

from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest

from asuna.config.settings import AsunaSettings
from asuna.logging_setup import LOG_FILE_NAME, ROOT_LOGGER_NAME, setup_logging
from asuna.security.redaction import REDACTED


# El aislamiento del estado global de logging vive en conftest.py
# (fixture autouse isolate_logging_state) y aplica a toda la suite.


def make_settings(tmp_path: Path, **logging_overrides: object) -> AsunaSettings:
    return AsunaSettings(  # type: ignore[call-arg]
        _env_file=None,
        paths={"data_dir": tmp_path / "data"},
        logging={"max_bytes": 2000, "backup_count": 2, **logging_overrides},
    )


def log_file(settings: AsunaSettings) -> Path:
    return settings.paths.log_dir / LOG_FILE_NAME


def managed_handlers(logger: logging.Logger) -> list[logging.Handler]:
    """Handlers instalados por setup_logging (pytest inyecta los suyos)."""
    return [
        handler
        for handler in logger.handlers
        if getattr(handler, "_asuna_managed_handler", False)
    ]


class TestStructureAndDefaults:
    def test_logging_settings_defaults(self) -> None:
        settings = AsunaSettings(_env_file=None)  # type: ignore[call-arg]
        assert settings.logging.level == "INFO"
        assert settings.logging.max_bytes == 1_000_000
        assert settings.logging.backup_count == 5

    def test_file_receives_json_lines(self, tmp_path: Path) -> None:
        settings = make_settings(tmp_path)
        logger = setup_logging(settings)
        logger.info("evento de prueba con acentos: canción")
        record = json.loads(log_file(settings).read_text(encoding="utf-8").splitlines()[-1])
        assert record["level"] == "INFO"
        assert record["logger"] == ROOT_LOGGER_NAME
        assert record["message"] == "evento de prueba con acentos: canción"
        assert record["ts"].endswith("+00:00")

    def test_exceptions_appear_in_json(self, tmp_path: Path) -> None:
        settings = make_settings(tmp_path)
        logger = setup_logging(settings)
        try:
            raise RuntimeError("fallo controlado")
        except RuntimeError:
            logger.exception("algo salió mal")
        record = json.loads(log_file(settings).read_text(encoding="utf-8").splitlines()[-1])
        assert "RuntimeError" in record["exception"]

    def test_console_receives_messages(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        logger = setup_logging(make_settings(tmp_path))
        logger.info("mensaje para consola")
        assert "mensaje para consola" in capsys.readouterr().err


class TestRotation:
    def test_rotates_and_respects_backup_count(self, tmp_path: Path) -> None:
        settings = make_settings(tmp_path)  # max_bytes=2000, backup_count=2
        logger = setup_logging(settings)
        for i in range(200):
            logger.info("mensaje de relleno %03d %s", i, "x" * 80)
        base = log_file(settings)
        rotated = sorted(base.parent.glob(LOG_FILE_NAME + "*"))
        assert base in rotated
        assert base.with_name(LOG_FILE_NAME + ".1") in rotated
        assert len(rotated) <= 1 + settings.logging.backup_count
        assert base.stat().st_size <= settings.logging.max_bytes + 200


class TestRedactionWiring:
    def test_all_handlers_redact(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        settings = make_settings(tmp_path)
        logger = setup_logging(settings)
        logger.info("intento con api_key=sk-TRAMPAlog1234567 y correo max@trampa.mx")
        console = capsys.readouterr().err
        file_text = log_file(settings).read_text(encoding="utf-8")
        for text in (console, file_text):
            assert "sk-TRAMPAlog1234567" not in text
            assert "max@trampa.mx" not in text
            assert REDACTED in text

    def test_child_loggers_are_redacted(self, tmp_path: Path) -> None:
        settings = make_settings(tmp_path)
        setup_logging(settings)
        child = logging.getLogger(ROOT_LOGGER_NAME + ".tools.calendar")
        child.info("token del conector: sk-TRAMPAchild99999")
        file_text = log_file(settings).read_text(encoding="utf-8")
        assert "sk-TRAMPAchild99999" not in file_text
        assert ROOT_LOGGER_NAME + ".tools.calendar" in file_text

    def test_settings_secrets_are_registered(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Secreto que no coincide con ningún patrón: solo puede redactarse
        # porque setup_logging lo registró desde Settings.
        monkeypatch.setenv("ASUNA_MASTER_KEY", "VALOR MAESTRO TRAMPA SIN FORMA")
        settings = make_settings(tmp_path)
        logger = setup_logging(settings)
        logger.info("depurando: VALOR MAESTRO TRAMPA SIN FORMA apareció")
        file_text = log_file(settings).read_text(encoding="utf-8")
        assert "VALOR MAESTRO TRAMPA SIN FORMA" not in file_text
        assert REDACTED in file_text


class TestIdempotence:
    def test_double_setup_does_not_duplicate(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        settings = make_settings(tmp_path)
        setup_logging(settings)
        logger = setup_logging(settings)
        assert len(managed_handlers(logger)) == 2
        logger.info("mensaje unico tras doble configuración")
        console = capsys.readouterr().err
        file_lines = [
            line
            for line in log_file(settings).read_text(encoding="utf-8").splitlines()
            if "mensaje unico" in line
        ]
        assert console.count("mensaje unico") == 1
        assert len(file_lines) == 1

    def test_foreign_handler_installed_before_setup_never_sees_secrets(
        self, tmp_path: Path
    ) -> None:
        import io

        stream = io.StringIO()
        foreign = logging.StreamHandler(stream)
        foreign.setFormatter(logging.Formatter("%(message)s"))
        logger = logging.getLogger(ROOT_LOGGER_NAME)
        logger.addHandler(foreign)

        setup_logging(make_settings(tmp_path))
        logger.info("intento con api_key=sk-TRAMPAajeno123456")

        text = stream.getvalue()
        assert "sk-TRAMPAajeno123456" not in text
        assert REDACTED in text

    def test_reconfiguration_updates_filters_on_foreign_handlers(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import io

        from asuna.security.redaction import RedactionFilter

        stream = io.StringIO()
        foreign = logging.StreamHandler(stream)
        foreign.setFormatter(logging.Formatter("%(message)s"))
        logger = logging.getLogger(ROOT_LOGGER_NAME)
        logger.addHandler(foreign)

        monkeypatch.setenv("ASUNA_MASTER_KEY", "SECRETO ALFA SIN FORMA RECONOCIBLE")
        setup_logging(make_settings(tmp_path))
        monkeypatch.setenv("ASUNA_MASTER_KEY", "SECRETO BETA SIN FORMA RECONOCIBLE")
        setup_logging(make_settings(tmp_path))

        logger.info("valor vigente: SECRETO BETA SIN FORMA RECONOCIBLE")
        text = stream.getvalue()
        assert "SECRETO BETA SIN FORMA RECONOCIBLE" not in text
        assert REDACTED in text
        # Sin filtros acumulados: exactamente un RedactionFilter por handler.
        for handler in logger.handlers:
            redaction_filters = [
                f for f in handler.filters if isinstance(f, RedactionFilter)
            ]
            assert len(redaction_filters) == 1

    def test_foreign_handlers_are_preserved(self, tmp_path: Path) -> None:
        settings = make_settings(tmp_path)
        logger = logging.getLogger(ROOT_LOGGER_NAME)
        foreign = logging.NullHandler()
        logger.addHandler(foreign)
        setup_logging(settings)
        setup_logging(settings)
        assert foreign in logger.handlers
        assert len(managed_handlers(logger)) == 2  # archivo + consola, sin duplicar
        logger.removeHandler(foreign)
