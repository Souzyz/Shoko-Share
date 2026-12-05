"""Verifica que el venv de build coincide EXACTAMENTE con el lock (C10.6).

Un entorno contaminado (paquetes de más), incompleto (de menos) o con
versiones distintas se RECHAZA: el build reproducible promete resolución
cerrada y entradas idénticas, no un venv "parecido". El paquete `asuna` (el
sujeto del build) es la única línea que se ignora.

Uso (build.ps1 lo ejecuta con el python del venv de build):

    python packaging/verificar_entorno_build.py --lock packaging/build-lock-win-py312.txt
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path


def _canonico(nombre: str) -> str:
    """Nombre de paquete canónico (PEP 503 simplificado): minúsculas y `_`/`.`
    colapsados a `-`, para que `PySide6_Addons` y `pyside6-addons` coincidan."""
    return nombre.strip().lower().replace("_", "-").replace(".", "-")


def normalizar(lineas: list[str]) -> dict[str, str]:
    """Convierte líneas `Nombre==Version` en {nombre_canonico: version}.
    Ignora comentarios, vacíos y al propio `asuna` (sujeto del build)."""
    resultado: dict[str, str] = {}
    for cruda in lineas:
        linea = cruda.strip()
        if not linea or linea.startswith("#"):
            continue
        if linea.lower().startswith(("asuna @", "asuna==", "-e ")):
            continue
        if "==" not in linea:
            raise ValueError(f"Línea sin pin exacto: {linea!r}")
        nombre, version = linea.split("==", 1)
        resultado[_canonico(nombre)] = version.strip()
    return resultado


def comparar(freeze_lineas: list[str], lock_lineas: list[str]) -> list[str]:
    """Discrepancias entre el entorno real y el lock. Vacío = coincide EXACTO.

    - FALTA: el lock lo exige y el entorno no lo tiene.
    - SOBRA: el entorno tiene un paquete que el lock no conoce (contaminado).
    - VERSION: mismo paquete, versión distinta.
    """
    entorno = normalizar(freeze_lineas)
    lock = normalizar(lock_lineas)
    problemas: list[str] = []
    for nombre, version in sorted(lock.items()):
        if nombre not in entorno:
            problemas.append(f"FALTA {nombre}=={version}")
        elif entorno[nombre] != version:
            problemas.append(
                f"VERSION {nombre}: entorno {entorno[nombre]} != lock {version}"
            )
    for nombre, version in sorted(entorno.items()):
        if nombre not in lock:
            problemas.append(f"SOBRA {nombre}=={version} (entorno contaminado)")
    return problemas


def _freeze_actual() -> list[str]:
    salida = subprocess.run(
        [sys.executable, "-m", "pip", "freeze", "--all"],
        capture_output=True,
        text=True,
        check=True,
        timeout=300,
    ).stdout
    return salida.splitlines()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--lock", required=True)
    args = parser.parse_args(argv)
    lock_lineas = Path(args.lock).read_text(encoding="utf-8").splitlines()
    problemas = comparar(_freeze_actual(), lock_lineas)
    if problemas:
        print("Entorno de build NO coincide con el lock:")
        for problema in problemas:
            print(f"- {problema}")
        return 1
    print("Entorno de build EXACTO al lock.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
