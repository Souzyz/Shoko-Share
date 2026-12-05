"""Voice is opt-in; Fish credentials are never part of LLM configuration."""
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator


class VoiceSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    fish_api_key: SecretStr | None = Field(default=None, repr=False)
    fish_voice_id: str = Field(default="", max_length=128, repr=False)
    # No free tier / preview fallback: those have different privacy guarantees.
    fish_model: Literal["s2.1-pro", "s2-pro", "s1"] = "s2.1-pro"
    fish_latency: Literal["low", "balanced", "normal"] = "low"
    fish_chunk_length: int = Field(default=100, ge=100, le=300)
    # At most this many sequential requests per spoken turn. No retries.
    max_speech_segments: int = Field(default=16, ge=1, le=32)
    speech_prefetch_s: int = Field(default=8, ge=1, le=15)
    max_text_bytes: int = Field(default=4000, ge=100, le=12000)
    max_monthly_text_bytes: int = Field(default=1_000_000, ge=100, le=100_000_000)
    request_timeout_s: float = Field(default=90, ge=5, le=180)
    # Network wait only: playback never spends the request budget. After the
    # first PCM, bound each stalled network read separately as well.
    stream_idle_timeout_s: float = Field(default=20, ge=1, le=90)
    max_audio_s: int = Field(default=120, ge=10, le=180)
    playback_stall_timeout_s: float = Field(default=10, ge=1, le=30)
    # A local directory ONLY. No implicit download on startup or microphone use.
    stt_model_path: Path | None = Field(default=None, repr=False)
    stt_language: Literal["auto", "en", "es", "ja"] = "auto"
    stt_cpu_threads: int = Field(default=4, ge=1, le=8)
    stt_timeout_s: float = Field(default=90, ge=10, le=180)
    max_recording_s: int = Field(default=30, ge=2, le=60)

    @field_validator("fish_voice_id")
    @classmethod
    def identifier(cls, value: str) -> str:
        if value and (not value.isascii() or not all(c.isalnum() or c in "_-" for c in value)):
            raise ValueError("Identificador de voz inválido")
        return value

    @field_validator("fish_api_key")
    @classmethod
    def credential(cls, value: SecretStr | None) -> SecretStr | None:
        if value is not None:
            raw = value.get_secret_value()
            if not raw or not raw.isascii() or any(c.isspace() or ord(c) < 33 for c in raw):
                raise ValueError("Credencial de voz inválida")
        return value

    @property
    def tts_configured(self) -> bool:
        return bool(self.fish_api_key and self.fish_voice_id)
