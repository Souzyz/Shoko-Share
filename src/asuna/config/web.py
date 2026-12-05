"""Public-web research. The default provider needs no search API key."""
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator


class WebSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    enabled: bool = True  # no network at startup
    provider: Literal["public", "tavily"] = "public"
    research_model: Literal["local", "chat"] = "local"
    tavily_api_key: SecretStr | None = Field(default=None, repr=False)
    max_sources: int = Field(default=3, ge=1, le=3)
    max_context_chars: int = Field(default=4800, ge=1000, le=8000)
    timeout_s: float = Field(default=25, ge=3, le=60)
    max_monthly_requests: int = Field(default=200, ge=1, le=10000)

    @field_validator("tavily_api_key")
    @classmethod
    def credential(cls, value: SecretStr | None) -> SecretStr | None:
        if value is not None:
            raw = value.get_secret_value()
            if not raw or not raw.isascii() or any(ord(c) < 33 or ord(c) > 126 for c in raw):
                raise ValueError("Credencial web inválida")
        return value

    @property
    def configured(self) -> bool:
        return self.enabled and (self.provider == "public" or self.tavily_api_key is not None)
