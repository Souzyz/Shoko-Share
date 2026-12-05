from pydantic import BaseModel, ConfigDict, Field


class AgendaSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool = True
    max_bytes: int = Field(default=2_000_000, ge=1024, le=5_000_000)
    timeout_seconds: float = Field(default=15, ge=1, le=60)
    max_components: int = Field(default=2000, ge=1, le=5000)
    max_events: int = Field(default=3000, ge=1, le=10000)
    max_recurrence_steps: int = Field(default=50000, ge=100, le=100000)
    parse_timeout_seconds: float = Field(default=4, ge=.1, le=10)
    history_days: int = Field(default=7, ge=0, le=30)
    horizon_days: int = Field(default=90, ge=1, le=366)
    stale_after_minutes: int = Field(default=30, ge=1, le=1440)
