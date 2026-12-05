"""Pruebas del grupo `local` de Settings: defaults, endpoint loopback
obligatorio y validación de parámetros del runtime local."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from asuna.config.settings import AsunaSettings, LocalSettings


def make_settings(**kwargs: object) -> AsunaSettings:
    """Construye settings sin leer un `.env` real del directorio de trabajo."""
    kwargs.setdefault("_env_file", None)
    return AsunaSettings(**kwargs)  # type: ignore[arg-type]


class TestDefaults:
    def test_local_defaults_from_yaml(self) -> None:
        settings = make_settings()
        assert settings.local.base_url == "http://127.0.0.1:11434"
        assert settings.local.model == "qwen3.5:4b"
        assert settings.local.timeout_s == 120.0
        assert settings.local.think is False
        assert settings.local.stream is False
        assert settings.local.keep_alive == "10m"

    def test_provider_local_is_accepted(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ASUNA_LLM__PROVIDER", "local")
        assert make_settings().llm.provider == "local"

    def test_local_group_has_no_api_key_field(self) -> None:
        # El proveedor local no tiene secretos: el grupo no admite claves.
        with pytest.raises(ValidationError):
            LocalSettings(api_key="sk-lo-que-sea")  # type: ignore[call-arg]

    def test_env_overrides_local_yaml(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # CL-2: las claves legadas solo se consultan con perfil=personalizado
        # (con un perfil de catálogo, cambiarlas es un error explícito).
        monkeypatch.setenv("ASUNA_LOCAL__PERFIL", "personalizado")
        monkeypatch.setenv("ASUNA_LOCAL__MODEL", "qwen3:4b")
        monkeypatch.setenv("ASUNA_LOCAL__TIMEOUT_S", "240")
        settings = make_settings()
        assert settings.local.model == "qwen3:4b"
        assert settings.local.timeout_s == 240.0
        assert settings.local.effective_profile().model == "qwen3:4b"
        assert settings.local.effective_profile().generation_timeout_s == 240.0
        # Los hermanos conservan el valor de defaults.yaml.
        assert settings.local.base_url == "http://127.0.0.1:11434"

    def test_typo_inside_local_group_is_rejected(self) -> None:
        with pytest.raises(ValidationError, match="base_urk"):
            LocalSettings(base_urk="http://127.0.0.1:11434")  # type: ignore[call-arg]


class TestLoopbackOnly:
    @pytest.mark.parametrize(
        "url",
        [
            "http://127.0.0.1:11434",
            "http://127.0.0.1",
            "http://localhost:11434",
            "http://LOCALHOST:11434",  # el host no distingue mayúsculas
            "http://[::1]:11434",
            "https://127.0.0.1:11434",
            "http://127.0.0.1:11434/",
            "  http://127.0.0.1:11434  ",  # espacios accidentales
        ],
    )
    def test_loopback_endpoints_accepted(self, url: str) -> None:
        assert LocalSettings(base_url=url).base_url == url.strip()

    @pytest.mark.parametrize(
        "url",
        [
            "http://192.168.1.50:11434",  # LAN
            "http://10.0.0.5:11434",  # LAN
            "http://0.0.0.0:11434",  # todas las interfaces
            "http://127.0.0.2:11434",  # loopback no autorizado por el usuario
            "http://ollama.example.com:11434",  # remoto
            "http://localhost.evil.com:11434",  # sufijo engañoso
            "http://usuario@127.0.0.1:11434",  # credenciales en la URL
            "http://usuario:clave@localhost:11434",
            "http://127.0.0.1:11434/api",  # la ruta la pone el adaptador
            "http://127.0.0.1:11434?x=1",  # query
            "http://127.0.0.1:11434#frag",  # fragmento
            "ftp://127.0.0.1:11434",  # esquema no HTTP
            "127.0.0.1:11434",  # sin esquema
            "http://127.0.0.1:puerto",  # puerto no numérico
            "http://[::1:11434",  # IPv6 malformado
            "",
            "   ",
        ],
    )
    def test_non_loopback_or_malformed_rejected(self, url: str) -> None:
        with pytest.raises(ValidationError, match="loopback"):
            LocalSettings(base_url=url)

    def test_bad_env_override_cannot_leak_to_lan(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Ni un `.env` equivocado puede apuntar el runtime a la LAN: la
        # validación ocurre en Settings, antes de crear cliente alguno.
        monkeypatch.setenv(
            "ASUNA_LOCAL__BASE_URL", "http://192.168.1.99:11434"
        )
        with pytest.raises(ValidationError, match="loopback"):
            make_settings()


class TestRuntimeParameters:
    def test_stream_es_transporte_a_bufer_configurable(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # CL-3b: `stream=true` ya no se rechaza; activa el transporte
        # incremental hacia un búfer validado (nada llega antes a la UI).
        assert LocalSettings().stream is False
        assert LocalSettings(stream=True).stream is True
        monkeypatch.setenv("ASUNA_LOCAL__STREAM", "true")
        assert make_settings().local.stream is True

    def test_think_is_configurable(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # CL-2: `think` legado solo se consulta con perfil=personalizado; el
        # perfil efectivo lo refleja y el catálogo lo rechaza explícitamente.
        monkeypatch.setenv("ASUNA_LOCAL__PERFIL", "personalizado")
        monkeypatch.setenv("ASUNA_LOCAL__THINK", "true")
        settings = make_settings()
        assert settings.local.think is True
        assert settings.local.effective_profile().think is True

    @pytest.mark.parametrize("value", ["10m", "24h", "300s", "0", "-1", "1h"])
    def test_valid_keep_alive_formats(self, value: str) -> None:
        assert LocalSettings(keep_alive=value).keep_alive == value

    @pytest.mark.parametrize(
        "value", ["diez minutos", "10x", "m10", "10", "-5m", "", "10 m"]
    )
    def test_invalid_keep_alive_rejected(self, value: str) -> None:
        with pytest.raises(ValidationError, match="keep_alive"):
            LocalSettings(keep_alive=value)

    def test_empty_model_rejected(self) -> None:
        with pytest.raises(ValidationError):
            LocalSettings(model="")

    def test_non_positive_timeout_rejected(self) -> None:
        with pytest.raises(ValidationError):
            LocalSettings(timeout_s=0)
