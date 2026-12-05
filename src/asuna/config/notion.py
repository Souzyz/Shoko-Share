from pydantic import BaseModel, ConfigDict, Field


class NotionSettings(BaseModel):
    model_config = ConfigDict(extra='forbid')
    enabled: bool = True
    callback_port: int = Field(default=8767, ge=1024, le=65535)
    authorization_timeout_s: int = Field(default=300, ge=30, le=600)
    request_timeout_s: int = Field(default=45, ge=10, le=120)
    max_note_chars: int = Field(default=24000, ge=1000, le=50000)
