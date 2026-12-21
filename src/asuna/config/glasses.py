"""Entrada de fotos de las gafas (app del iPhone). Apagada sin clave propia."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator

MIN_TOKEN_CHARS = 32


class GlassesSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    # Clave de emparejamiento con el iPhone (`asuna glasses token`). Vive solo
    # en el entorno o `.env`. No es la clave del proveedor ni la maestra.
    token: SecretStr | None = Field(default=None, repr=False)
    # Loopback por defecto: el servicio habla HTTP sin cifrar, así que el
    # iPhone llega a través de un túnel con HTTPS (p. ej. `tailscale serve`).
    host: str = Field(default="127.0.0.1", min_length=1, max_length=255)
    port: int = Field(default=8787, ge=1, le=65535)
    # Hilo propio: comparte la memoria de Shoko, no el historial del escritorio.
    session_id: str = Field(default="gafas", min_length=1, max_length=128)
    max_photo_bytes: int = Field(default=3_000_000, ge=10_000, le=8_000_000)

    @field_validator("token")
    @classmethod
    def _token_fuerte(cls, value: SecretStr | None) -> SecretStr | None:
        if value is None or not value.get_secret_value():
            return None
        raw = value.get_secret_value()
        if len(raw) < MIN_TOKEN_CHARS or not raw.isascii() or any(c.isspace() for c in raw):
            raise ValueError("Clave de las gafas inválida: usa `asuna glasses token`")
        return value
