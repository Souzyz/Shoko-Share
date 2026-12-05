"""Local PDF/OCR bounds. Models are prepared explicitly, never on PDF import."""
import os
from pathlib import Path
from pydantic import BaseModel, ConfigDict, Field


def default_ocr_model_dir() -> str:
    """Resolve once in configuration; children receive an explicit path."""
    name = "LOCALAPPDATA" if os.name == "nt" else "XDG_CACHE_HOME"
    configured = os.environ.get(name)
    base = Path(configured) if configured and Path(configured).is_absolute() else (
        Path.home() / "AppData" / "Local" if os.name == "nt" else Path.home() / ".cache")
    return str(base / "ASUNA" / "models" / "ocr" / "rapidocr-3.9.2-latin-v5")


class PdfSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    max_file_bytes: int = Field(default=20_000_000, ge=1000, le=30_000_000)
    max_pages: int = Field(default=200, ge=1, le=500)
    max_text_chars: int = Field(default=300_000, ge=1000, le=400_000)
    max_context_chars: int = Field(default=4800, ge=800, le=8000)
    extraction_timeout_s: float = Field(default=30, ge=1, le=60)
    ocr_enabled: bool = True
    ocr_model_dir: str = Field(default_factory=default_ocr_model_dir)
    ocr_max_pages: int = Field(default=20, ge=1, le=100)
    ocr_render_dpi: int = Field(default=144, ge=72, le=216)
    ocr_max_pixels: int = Field(default=4_000_000, ge=250_000, le=8_000_000)
    ocr_min_score: float = Field(default=0.65, ge=0.3, le=0.99)
    worker_memory_mb: int = Field(default=1024, ge=128, le=2048)
