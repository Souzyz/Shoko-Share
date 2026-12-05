"""Pruebas del arranque de logging en dos etapas (logging_bootstrap.py).

Cubren F-2 de la arquitectura C10: resumen SEGURO de ValidationError (sin
valores de entrada), Redactor de etapa 2 que conoce la clave maestra REAL venga
de la variable O del archivo, degradación sin impedir el arranque, idempotencia
y que las operaciones informativas no crean logs (R-1/R-11).
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

import asuna.interfaces.cli.main as cli_main
from asuna.config.locations import AsunaLocations, LocationMode
from asuna.config.settings import AsunaSettings
from asuna.logging_bootstrap import (
    ConfigurationInvalidError,
    bootstrap_stage1,
    bootstrap_stage2,
    build_redactor,
    safe_validation_summary,
)
from asuna.logging_setup import LOG_FILE_NAME, ROOT_LOGGER_NAME
from asuna.security.redaction import REDACTED

# Valor "sin forma": no coincide con NINGÚN patrón de redacción, así que si
# apareciera en un log sería porque el código lo registró explícitamente.
TRAP = "TRAMPA_SIN_FORMA_RECONOCIBLE_9137"


def _locations(tmp_path: Path) -> AsunaLocations:
    return AsunaLocations(
        mode=LocationMode.DEVELOPMENT,
        env_file=tmp_path / ".env",  # inexistente: se ignora
        data_dir=tmp_path / "data",
        persona_dir=tmp_path / "persona",
    )


def _settings(tmp_path: Path, **kwargs: object) -> AsunaSettings:
    return AsunaSettings(  # type: ignore[call-arg]
        _env_file=None,
        paths={"data_dir": tmp_path / "data"},
        **kwargs,
    )


def _managed(logger: logging.Logger) -> list[logging.Handler]:
    return [
        h for h in logger.handlers if getattr(h, "_asuna_managed_handler", False)
    ]


def _log_file(tmp_path: Path) -> Path:
    return tmp_path / "data" / "logs" / LOG_FILE_NAME


class TestSafeValidationSummary:
    def test_only_field_names_no_input_value(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from pydantic import ValidationError

        monkeypatch.setenv("ASUNA_LLM__TIMEOUT_S", TRAP)
        with pytest.raises(ValidationError) as exc:
            AsunaSettings(_env_file=None)  # type: ignore[call-arg]
        fields = safe_validation_summary(exc.value)
        assert "llm.timeout_s" in fields
        # El valor de entrada (trampa) JAMÁS aparece en el resumen.
        assert all(TRAP not in f for f in fields)

    def test_non_validation_object_returns_empty(self) -> None:
        assert safe_validation_summary(RuntimeError("x")) == ()


class TestStage1:
    def test_persistent_redacted_logger(self, tmp_path: Path) -> None:
        logger = bootstrap_stage1(_locations(tmp_path))
        logger.info("intento con api_key=sk-TRAMPAstage1_123456 y correo a@b.mx")
        text = _log_file(tmp_path).read_text(encoding="utf-8")
        assert "sk-TRAMPAstage1_123456" not in text
        assert "a@b.mx" not in text
        assert REDACTED in text

    def test_degrades_to_console_when_dir_unavailable(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # Un ARCHIVO donde debería ir el directorio de datos: mkdir fallará.
        blocker = tmp_path / "data"
        blocker.write_text("no soy un directorio", encoding="utf-8")
        loc = AsunaLocations(
            mode=LocationMode.DEVELOPMENT,
            env_file=tmp_path / ".env",
            data_dir=blocker,
            persona_dir=tmp_path / "persona",
        )
        logger = bootstrap_stage1(loc)  # no debe lanzar
        logger.info("evento con sk-TRAMPAdegrade123456 tras degradar")
        console = capsys.readouterr().err
        assert "sk-TRAMPAdegrade123456" not in console
        assert REDACTED in console
        assert not _log_file(tmp_path).exists()

    def test_idempotent_no_duplicate_handlers(self, tmp_path: Path) -> None:
        loc = _locations(tmp_path)
        bootstrap_stage1(loc)
        logger = bootstrap_stage1(loc)
        assert len(_managed(logger)) == 2  # archivo + consola, sin duplicar


class TestBuildRedactor:
    def test_master_key_from_variable(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        key = Fernet.generate_key().decode("ascii")
        monkeypatch.setenv("ASUNA_MASTER_KEY", key)
        settings = _settings(tmp_path)
        redactor = build_redactor(settings)
        assert key not in redactor.redact(f"depurando clave: {key} fin")
        assert REDACTED in redactor.redact(f"depurando clave: {key} fin")

    def test_master_key_from_file(self, tmp_path: Path) -> None:
        # Caso crítico F-2: la clave vino del ARCHIVO, así que settings.master_key
        # es None. build_redactor DEBE resolver la clave real y redactarla.
        key = Fernet.generate_key().decode("ascii")
        key_file = tmp_path / "master.key"
        key_file.write_text(key, encoding="utf-8")
        settings = _settings(tmp_path, master_key_file=key_file)
        assert settings.master_key is None  # confirma el origen: archivo
        redactor = build_redactor(settings)
        redacted = redactor.redact(f"contenido con {key} incrustado")
        assert key not in redacted
        assert REDACTED in redacted

    def test_api_key_registered(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ASUNA_LLM__API_KEY", "VALOR-API-SIN-FORMA-RECONOCIBLE")
        settings = _settings(tmp_path)
        redactor = build_redactor(settings)
        redacted = redactor.redact("api en uso: VALOR-API-SIN-FORMA-RECONOCIBLE")
        assert "VALOR-API-SIN-FORMA-RECONOCIBLE" not in redacted

    def test_no_key_does_not_fail(self, tmp_path: Path) -> None:
        # Sin clave resoluble, build_redactor no falla (el logging no depende de
        # que exista la clave maestra).
        settings = _settings(tmp_path)
        assert build_redactor(settings) is not None

    def test_invalid_key_does_not_fail(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ASUNA_MASTER_KEY", "clave-invalida-no-fernet")
        settings = _settings(tmp_path)
        # Clave presente pero inválida: build_redactor la trata como no
        # resoluble sin propagar el error de secretos.
        assert build_redactor(settings) is not None


class TestStage2:
    def test_reconfigures_and_redacts_file_origin_key(self, tmp_path: Path) -> None:
        key = Fernet.generate_key().decode("ascii")
        key_file = tmp_path / "master.key"
        key_file.write_text(key, encoding="utf-8")
        settings = _settings(tmp_path, master_key_file=key_file)
        logger = bootstrap_stage2(settings)
        logger.info("registro accidental de la clave %s en depuracion", key)
        record = json.loads(_log_file(tmp_path).read_text(encoding="utf-8").splitlines()[-1])
        assert key not in record["message"]
        assert REDACTED in record["message"]

    def test_stage1_then_stage2_no_duplicate_handlers(self, tmp_path: Path) -> None:
        bootstrap_stage1(_locations(tmp_path))
        logger = bootstrap_stage2(_settings(tmp_path))
        assert len(_managed(logger)) == 2

    def test_degrades_without_blocking_startup(self, tmp_path: Path) -> None:
        blocker = tmp_path / "data" / "logs"
        blocker.parent.mkdir(parents=True)
        blocker.write_text("archivo donde iria el dir de logs", encoding="utf-8")
        settings = _settings(tmp_path)
        # No debe lanzar aunque el directorio de logs no pueda crearse.
        logger = bootstrap_stage2(settings)
        assert logger is not None


class TestCliIntegration:
    def test_bad_config_reports_safe_fields_no_values(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(cli_main, "current_locations", lambda: _locations(tmp_path))
        monkeypatch.setenv("ASUNA_LLM__TIMEOUT_S", TRAP)
        with pytest.raises(ConfigurationInvalidError) as exc:
            cli_main._load_settings_for_run()
        assert "llm.timeout_s" in exc.value.fields
        assert TRAP not in str(exc.value)
        # El log de etapa 1 registró el fallo SIN el valor de entrada.
        text = _log_file(tmp_path).read_text(encoding="utf-8")
        assert TRAP not in text
        assert "llm.timeout_s" in text

    def test_main_returns_2_and_prints_safe_message(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setattr(cli_main, "current_locations", lambda: _locations(tmp_path))
        monkeypatch.setenv("ASUNA_LLM__TIMEOUT_S", TRAP)
        code = cli_main.main(["chat"])
        err = capsys.readouterr().err
        assert code == 2
        assert "llm.timeout_s" in err
        assert TRAP not in err

    def test_help_creates_no_logs(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Operación informativa: --help sale por argparse y NO arranca logging.
        monkeypatch.chdir(tmp_path)
        with pytest.raises(SystemExit) as exc:
            cli_main.main(["--help"])
        assert exc.value.code == 0
        assert not (tmp_path / "data").exists()
