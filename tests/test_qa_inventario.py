"""El índice `qa/README.md` describe todos los archivos de `qa/` y solo esos.

`qa/` mezcla instrumentos que la suite carga por ruta con diagnósticos manuales
que necesitan Windows o servicios reales. El índice es lo que los distingue; esta
prueba impide que se desactualice sin que nadie lo note. No ejecuta ningún script.
"""

from __future__ import annotations

import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
QA = REPO / "qa"


def _archivos_de_qa() -> list[str]:
    return sorted(
        p.name for p in QA.iterdir() if p.is_file() and p.suffix in {".py", ".json"}
    )


def _archivos_indexados() -> list[str]:
    texto = (QA / "README.md").read_text(encoding="utf-8")
    return re.findall(r"^\| `([^`]+)` \|", texto, flags=re.MULTILINE)


def test_todo_archivo_de_qa_figura_en_el_indice() -> None:
    faltan = sorted(set(_archivos_de_qa()) - set(_archivos_indexados()))
    assert not faltan, f"faltan en qa/README.md: {faltan}"


def test_el_indice_no_lista_archivos_inexistentes() -> None:
    sobran = sorted(set(_archivos_indexados()) - set(_archivos_de_qa()))
    assert not sobran, f"qa/README.md lista archivos que no existen: {sobran}"


def test_el_indice_no_repite_archivos() -> None:
    indexados = _archivos_indexados()
    repetidos = sorted({n for n in indexados if indexados.count(n) > 1})
    assert not repetidos, f"repetidos en qa/README.md: {repetidos}"
