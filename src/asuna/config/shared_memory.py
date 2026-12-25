"""La memoria compartida entre el iPhone, la Mac, la PC y la Raspberry."""

from __future__ import annotations

from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator

from asuna.security.crypto import InvalidCryptoKeyError, decode_fernet_key_strict


class SharedMemorySettings(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    # Dónde se guarda el respaldo de cada noche. Mejor en otro disco: en el mismo
    # no sirve si el disco se daña. Sin carpeta no hay respaldo.
    backup_dir: Path | None = None
    # La clave de recuperación (`asuna memoria respaldo clave`). Sin ella no se
    # puede abrir un respaldo: se guarda también fuera de la Raspberry.
    backup_key: SecretStr | None = Field(default=None, repr=False)
    # La hora local a partir de la que se hace.
    backup_hour: int = Field(default=4, ge=0, le=23)

    # Solo en la PC: la dirección de la Raspberry y la clave de este aparato.
    server: str | None = None
    key: SecretStr | None = Field(default=None, repr=False)

    @field_validator("backup_key")
    @classmethod
    def _valid_backup_key(cls, value: SecretStr | None) -> SecretStr | None:
        if value is None or not value.get_secret_value():
            return None
        try:
            decode_fernet_key_strict(value.get_secret_value().encode("utf-8"))
        except InvalidCryptoKeyError:
            raise ValueError(
                "Clave de recuperación inválida: usa `asuna memoria respaldo clave`") from None
        return value

    @field_validator("server")
    @classmethod
    def _safe_server(cls, value: str | None) -> str | None:
        """Por la red va siempre con HTTPS; sin él, solo dentro de la misma máquina."""
        if value is None or not value.strip():
            return None
        clean = value.strip().rstrip("/")
        local = ("http://127.0.0.1:", "http://localhost:")
        if not clean.startswith(("https://", *local)) or "@" in clean:
            raise ValueError("La dirección de la Raspberry empieza con https://")
        return clean

    @field_validator("key")
    @classmethod
    def _key_or_none(cls, value: SecretStr | None) -> SecretStr | None:
        return value if value is not None and value.get_secret_value() else None
