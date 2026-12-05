"""Pruebas del lector de subconjunto YAML propio."""

from __future__ import annotations

from pathlib import Path

import pytest

from asuna.config.simple_yaml import SimpleYamlError, load_simple_yaml


def write(tmp_path: Path, content: str) -> Path:
    path = tmp_path / "sample.yaml"
    path.write_text(content, encoding="utf-8")
    return path


def test_parses_nested_mappings_and_scalar_types(tmp_path: Path) -> None:
    path = write(
        tmp_path,
        "# comentario de línea completa\n"
        "timezone: America/Mexico_City\n"
        "flag_on: true\n"
        "flag_off: false\n"
        "nothing: null\n"
        "also_nothing: ~\n"
        "count: 36\n"
        "negative: -5\n"
        "ratio: 0.8\n"
        "quoted: 'hola: mundo'  # comentario tras comillas\n"
        "double_quoted: \"con # dentro\"\n"
        "inline: valor simple  # comentario en línea\n"
        "url: https://example.test/ruta\n"
        "outer:\n"
        "  inner:\n"
        "    deep_value: 10\n"
        "  sibling: dos\n"
        "after: fin\n",
    )
    data = load_simple_yaml(path)
    assert data["timezone"] == "America/Mexico_City"
    assert data["flag_on"] is True
    assert data["flag_off"] is False
    assert data["nothing"] is None
    assert data["also_nothing"] is None
    assert data["count"] == 36
    assert data["negative"] == -5
    assert data["ratio"] == 0.8
    assert data["quoted"] == "hola: mundo"
    assert data["double_quoted"] == "con # dentro"
    assert data["inline"] == "valor simple"
    assert data["url"] == "https://example.test/ruta"
    assert data["outer"] == {"inner": {"deep_value": 10}, "sibling": "dos"}
    assert data["after"] == "fin"


def test_missing_file_raises_clear_error(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError, match="No existe el archivo"):
        load_simple_yaml(tmp_path / "no_existe.yaml")


@pytest.mark.parametrize(
    ("content", "fragment"),
    [
        ("items:\n  - uno\n", "listas"),
        ("clave: &ancla valor\n", "no soportada"),
        ("clave: *alias\n", "no soportada"),
        ("clave: |\n  texto\n", "no soportada"),
        ("clave: >\n  texto\n", "no soportada"),
        ("clave: {a: 1}\n", "no soportada"),
        ("clave: [1, 2]\n", "no soportada"),
        ("---\nclave: valor\n", "documento"),
        ("clave: 'sin cerrar\n", "comilla sin cerrar"),
        ("clave: 'texto' basura\n", "inesperado"),
        ("a: 1\na: 2\n", "duplicada"),
        ("\tclave: valor\n", "tabuladores"),
        ("solo un texto\n", "no reconocida"),
        ("padre:\nhermano: 1\n", "mapeo vacío"),
        ("padre:\n", "mapeo vacío"),
        ("a:\n    b: 1\n  c: 2\n", "indentación inconsistente"),
    ],
)
def test_unsupported_constructs_fail_loudly(
    tmp_path: Path, content: str, fragment: str
) -> None:
    path = write(tmp_path, content)
    with pytest.raises(SimpleYamlError, match=fragment):
        load_simple_yaml(path)


def test_error_reports_file_and_line(tmp_path: Path) -> None:
    path = write(tmp_path, "bien: 1\nmal: [1]\n")
    with pytest.raises(SimpleYamlError) as excinfo:
        load_simple_yaml(path)
    assert excinfo.value.line_number == 2
    assert str(path) in str(excinfo.value)
