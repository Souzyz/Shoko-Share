"""Punto de entrada: `python -m asuna <comando>`."""

from __future__ import annotations

import sys

from asuna.interfaces.cli.main import main

if __name__ == "__main__":
    sys.exit(main())
