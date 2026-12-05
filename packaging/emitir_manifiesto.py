"""Manifiesto del build de ASUNA (C10.6, auditoría). Registra QUÉ se
construyó y CON QUÉ, sin rutas privadas: commit, versión, Python,
dependencias exactas del venv de build, hashes de los ejecutables y hashes
de los assets canónicos y derivados. Se escribe junto al build (fuera del
repositorio).

Uso (build.ps1 lo ejecuta con el python del venv de build):

    python packaging/emitir_manifiesto.py --dist <onedir> --salida <json>
"""

from __future__ import annotations

import argparse
import hashlib
import json
import platform
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent

EJECUTABLES = ("ASUNA.exe", "asuna-consola.exe")

# Assets registrados en el manifiesto, por ruta RELATIVA al repositorio.
ASSETS = (
    "packaging/iconos/asuna_icono_normal_1254.png",
    "packaging/iconos/asuna_icono_atencion_1254.png",
    "packaging/iconos/asuna_icono_sin_conexion_1254.png",
    "src/asuna/interfaces/desktop/assets/asuna.ico",
)
ASSETS_DERIVADOS_DIR = "src/asuna/interfaces/desktop/assets/iconos"


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def construir_manifiesto(
    *,
    commit: str,
    version: str,
    python_version: str,
    dependencias: list[str],
    dist: Path,
    repo: Path,
) -> dict:
    """Construye el manifiesto como dict JSON-serializable. Solo rutas
    RELATIVAS: jamás rutas absolutas de la máquina."""
    ejecutables = {}
    for nombre in EJECUTABLES:
        exe = dist / nombre
        ejecutables[nombre] = {
            "bytes": exe.stat().st_size,
            "sha256": _sha256(exe),
        }
    assets = {}
    for relativa in ASSETS:
        assets[relativa] = _sha256(repo / relativa)
    derivados_dir = repo / ASSETS_DERIVADOS_DIR
    for png in sorted(derivados_dir.glob("*.png")):
        assets[f"{ASSETS_DERIVADOS_DIR}/{png.name}"] = _sha256(png)
    return {
        "commit": commit,
        "version": version,
        "python": python_version,
        "plataforma": platform.system().lower(),
        "dependencias": sorted(
            linea.strip()
            for linea in dependencias
            if linea.strip()
            and not linea.strip().startswith("#")
            and not linea.strip().lower().startswith(("asuna @", "asuna=="))
        ),
        "ejecutables": ejecutables,
        "assets": assets,
        "honestidad": (
            "Resolución cerrada + entradas idénticas + equivalencia funcional; "
            "PyInstaller no garantiza bytes idénticos entre corridas."
        ),
    }


def _commit_actual() -> str:
    return subprocess.run(
        ["git", "-C", str(REPO), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    ).stdout.strip()


def _version_del_repo() -> str:
    import re

    text = (REPO / "src" / "asuna" / "__init__.py").read_text(encoding="utf-8")
    match = re.search(r'__version__\s*=\s*"([^"]+)"', text)
    if match is None:
        raise RuntimeError("No se encontró __version__.")
    return match.group(1)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dist", required=True)
    parser.add_argument("--salida", required=True)
    args = parser.parse_args(argv)

    freeze = subprocess.run(
        [sys.executable, "-m", "pip", "freeze", "--all"],
        capture_output=True,
        text=True,
        check=True,
        timeout=300,
    ).stdout.splitlines()

    manifiesto = construir_manifiesto(
        commit=_commit_actual(),
        version=_version_del_repo(),
        python_version=platform.python_version(),
        dependencias=freeze,
        dist=Path(args.dist),
        repo=REPO,
    )
    salida = Path(args.salida)
    salida.parent.mkdir(parents=True, exist_ok=True)
    salida.write_text(
        json.dumps(manifiesto, indent=2, sort_keys=True, ensure_ascii=False)
        + "\n",
        encoding="utf-8",
    )
    print(f"Manifiesto escrito: {salida.name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
