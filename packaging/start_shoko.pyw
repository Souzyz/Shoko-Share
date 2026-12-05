"""Entrada estable de la app personal; carga siempre el código de este proyecto."""
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from asuna.interfaces.desktop.personal_app import main

if __name__ == "__main__":
    raise SystemExit(main())
