"""Pruebas de la configuración central (AsunaSettings)."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import SecretStr, ValidationError

import asuna.config.settings as settings_module
from asuna.config.settings import DEFAULTS_FILE, AsunaSettings


def make_settings(**kwargs: object) -> AsunaSettings:
    """Construye settings sin leer un `.env` real del directorio de trabajo."""
    kwargs.setdefault("_env_file", None)
    return AsunaSettings(**kwargs)  # type: ignore[arg-type]


class TestDefaults:
    def test_defaults_file_is_packaged(self) -> None:
        assert DEFAULTS_FILE.is_file()

    def test_normative_ttls(self) -> None:
        settings = make_settings()
        assert settings.ttl.working_memory_hours == 36
        assert settings.ttl.daily_memory_days == 10
        assert settings.ttl.pending_action_minutes == 10
        assert settings.ttl.calendar_cache_minutes == 30

    def test_timezone_and_llm_defaults(self) -> None:
        settings = make_settings()
        assert settings.timezone == "America/Mexico_City"
        assert settings.llm.provider == "fake"
        assert settings.llm.api_key is None
        assert settings.llm.timeout_s == 30.0

    def test_budget_defaults(self) -> None:
        settings = make_settings()
        assert settings.budget.monthly_limit_mxn == 400.0
        assert settings.budget.daily_limit_mxn == 40.0  # la décima parte del mes
        assert settings.budget.warn_ratio == 0.8

    def test_paths_are_pathlib_and_derived(self) -> None:
        settings = make_settings()
        assert isinstance(settings.paths.data_dir, Path)
        assert settings.paths.data_dir == Path("data")
        assert settings.paths.db_file == Path("data") / "asuna.db"
        assert settings.paths.log_dir == Path("data") / "logs"

    def test_master_key_absent_by_default(self) -> None:
        settings = make_settings()
        assert settings.master_key is None
        assert settings.master_key_file is None


class TestPrecedence:
    def test_env_overrides_yaml_nested(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ASUNA_TTL__WORKING_MEMORY_HOURS", "48")
        assert make_settings().ttl.working_memory_hours == 48

    def test_env_overrides_yaml_top_level(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ASUNA_TIMEZONE", "UTC")
        assert make_settings().timezone == "UTC"

    def test_dotenv_overrides_yaml(self, tmp_path: Path) -> None:
        env_file = tmp_path / ".env"
        env_file.write_text("ASUNA_LLM__PROVIDER=openai\n", encoding="utf-8")
        settings = AsunaSettings(_env_file=env_file)  # type: ignore[call-arg]
        assert settings.llm.provider == "openai"

    def test_env_overrides_dotenv(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        env_file = tmp_path / ".env"
        env_file.write_text("ASUNA_TIMEZONE=UTC\n", encoding="utf-8")
        monkeypatch.setenv("ASUNA_TIMEZONE", "America/Monterrey")
        settings = AsunaSettings(_env_file=env_file)  # type: ignore[call-arg]
        assert settings.timezone == "America/Monterrey"

    def test_partial_env_override_keeps_yaml_siblings(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ASUNA_TTL__DAILY_MEMORY_DAYS", "7")
        settings = make_settings()
        assert settings.ttl.daily_memory_days == 7
        # Los hermanos del mismo grupo conservan el valor de defaults.yaml.
        assert settings.ttl.working_memory_hours == 36

    def test_yaml_overrides_field_default(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        custom = tmp_path / "defaults.yaml"
        custom.write_text("timezone: America/Cancun\n", encoding="utf-8")
        monkeypatch.setattr(settings_module, "DEFAULTS_FILE", custom)
        assert make_settings().timezone == "America/Cancun"


class TestValidation:
    def test_unknown_yaml_key_is_rejected(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        custom = tmp_path / "defaults.yaml"
        custom.write_text("clave_inventada: 1\n", encoding="utf-8")
        monkeypatch.setattr(settings_module, "DEFAULTS_FILE", custom)
        with pytest.raises(Exception, match="clave_inventada"):
            make_settings()

    def test_typo_inside_ttl_group_is_rejected(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        custom = tmp_path / "defaults.yaml"
        custom.write_text(
            "ttl:\n  working_memory_hourz: 36\n", encoding="utf-8"
        )
        monkeypatch.setattr(settings_module, "DEFAULTS_FILE", custom)
        with pytest.raises(ValidationError, match="working_memory_hourz"):
            make_settings()

    def test_typo_inside_logging_group_is_rejected(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        custom = tmp_path / "defaults.yaml"
        custom.write_text("logging:\n  max_bites: 100\n", encoding="utf-8")
        monkeypatch.setattr(settings_module, "DEFAULTS_FILE", custom)
        with pytest.raises(ValidationError, match="max_bites"):
            make_settings()

    def test_invalid_provider_is_rejected(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ASUNA_LLM__PROVIDER", "kimi")
        with pytest.raises(ValidationError):
            make_settings()

    def test_non_positive_ttl_is_rejected(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ASUNA_TTL__WORKING_MEMORY_HOURS", "0")
        with pytest.raises(ValidationError):
            make_settings()

    def test_malformed_yaml_fails_loudly(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        custom = tmp_path / "defaults.yaml"
        custom.write_text("ttl:\n  - 36\n", encoding="utf-8")
        monkeypatch.setattr(settings_module, "DEFAULTS_FILE", custom)
        with pytest.raises(Exception, match="listas"):
            make_settings()


class TestBlock3BSettings:
    def test_scheduler_and_notifications_defaults(self) -> None:
        settings = make_settings()
        assert settings.scheduler.lease_seconds == 120
        assert settings.scheduler.max_attempts == 5
        assert settings.scheduler.poll_cap_s == 60.0
        assert settings.notifications.backend == "auto"
        # Decisión 2: privacidad por defecto.
        assert settings.notifications.show_content is False

    def test_notifications_backend_is_validated(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ASUNA_NOTIFICATIONS__BACKEND", "palomas")
        with pytest.raises(ValidationError):
            make_settings()

    def test_show_content_opt_in_via_env(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ASUNA_NOTIFICATIONS__SHOW_CONTENT", "true")
        assert make_settings().notifications.show_content is True

    def test_identity_and_memory_defaults(self) -> None:
        settings = make_settings()
        assert settings.identity.owner_id == "max"
        mem = settings.memory_functional
        assert mem.proposal_ttl_minutes == 10
        assert mem.exclusion_days == 90
        assert mem.max_proposals_per_hour == 2
        assert mem.review_days == 90
        assert mem.max_retrieved == 6
        assert mem.max_retrieval_chars == 1500

    def test_owner_id_overridable_but_typed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ASUNA_IDENTITY__OWNER_ID", "otro")
        assert make_settings().identity.owner_id == "otro"


class TestSecrets:
    def test_master_key_loads_as_secret(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ASUNA_MASTER_KEY", "clave-de-prueba")
        settings = make_settings()
        assert isinstance(settings.master_key, SecretStr)
        assert settings.master_key.get_secret_value() == "clave-de-prueba"

    def test_secrets_do_not_leak_in_repr(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ASUNA_MASTER_KEY", "clave-de-prueba")
        monkeypatch.setenv("ASUNA_LLM__API_KEY", "sk-secreto-de-prueba")
        settings = make_settings()
        rendered = repr(settings) + str(settings) + repr(settings.llm)
        assert "clave-de-prueba" not in rendered
        assert "sk-secreto-de-prueba" not in rendered
