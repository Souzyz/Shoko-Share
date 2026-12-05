"""Reauditoría de Pixel (2026-09-08), punto 5: la referencia correcta.

Defecto: el experimento de persona llamaba «referencia» a `PERSONA_SINTETICA`,
un resumen de laboratorio de 566 caracteres con un marcador artificial. Contra
eso, cualquier candidata larga gana; y lo que gane no dice nada sobre lo que
Shoko dice hoy.

Baseline = los cuatro archivos RASTREADOS del repositorio, leídos del árbol de
git. Candidata = derivada de ese baseline, con los cambios que la evidencia
señala y ninguno más. El bloque sintético se conserva rotulado como histórico.
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent

# La formulación aprobada, tal cual. Si esto cambia, cambia un contrato.
DUAL_EXACTA = (
    "«Me llamo Shoko. ASUNA es\n  el nombre técnico de la aplicación; por eso "
    "puede aparecer en algunos\n  archivos y herramientas.»"
)


def _mod(nombre_corto: str):  # noqa: ANN202
    nombre = f"qa.{nombre_corto}"
    if nombre in sys.modules:
        return sys.modules[nombre]
    spec = importlib.util.spec_from_file_location(nombre, REPO / "qa" / f"{nombre_corto}.py")
    modulo = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[nombre] = modulo
    spec.loader.exec_module(modulo)
    return modulo


@pytest.fixture(scope="module")
def cl():  # noqa: ANN201
    return _mod("comparativa_local")


class TestBaselineProductivo:
    def test_sale_de_los_archivos_rastreados(self, cl) -> None:  # noqa: ANN001
        assert cl.origen_de_produccion() == "git:HEAD"
        for nombre in cl.ARCHIVOS_PERSONA:
            rastreado = subprocess.run(  # noqa: S603, S607
                ["git", "show", f"HEAD:persona/{nombre}"], cwd=REPO,
                capture_output=True, check=True, encoding="utf-8").stdout
            assert cl.PERSONAS["produccion"][nombre] == rastreado, nombre

    def test_tiene_los_cuatro_archivos(self, cl) -> None:  # noqa: ANN001
        assert set(cl.PERSONAS["produccion"]) == set(cl.ARCHIVOS_PERSONA)

    def test_no_es_el_bloque_sintetico(self, cl) -> None:  # noqa: ANN001
        produccion = "".join(cl.PERSONAS["produccion"].values())
        assert cl.MARCADOR not in produccion
        assert len(produccion) > 10 * sum(len(v) for v in cl.PERSONA_SINTETICA.values())

    def test_el_sintetico_se_conserva_rotulado(self, cl) -> None:  # noqa: ANN001
        assert cl.PERSONAS["referencia"] is cl.PERSONA_SINTETICA
        assert "historico" in cl.VARIANTES["ref-sintetica"]["descripcion"].lower()


class TestCandidata:
    @pytest.fixture(scope="class")
    def texto(self) -> str:
        return "".join(_mod("comparativa_local").PERSONAS["candidato"].values())

    def test_explicacion_dual_exacta_y_solo_esa(self, cl, texto: str) -> None:  # noqa: ANN001
        assert DUAL_EXACTA in cl.PERSONAS["candidato"]["comunicacion.md"]
        assert "No uso esa aclaración en ningún otro caso." in texto

    def test_sin_formulaciones_alternativas(self, texto: str) -> None:
        for prohibido in ("donde vivo", "Shoko soy yo", "el programa donde",
                          "somos lo mismo", "no es otra asistente"):
            assert prohibido not in texto, prohibido

    def test_sin_marcador_artificial(self, cl, texto: str) -> None:  # noqa: ANN001
        assert cl.MARCADOR not in texto

    def test_sin_listas_estaticas_de_capacidades_ausentes(self, texto: str) -> None:
        """Una lista de lo que no tiene envejece mal y niega lo que sí hace."""
        for prohibido in ("No tengo internet", "No tienes internet",
                          "internet, correo, calendario", "ni sensores",
                          "correo, mensajes, archivos ni agenda"):
            assert prohibido not in texto, prohibido

    def test_no_niega_los_recordatorios_locales(self, texto: str) -> None:
        assert "recordatorios" in texto.lower()
        assert "dentro del programa" in texto

    def test_sin_promesa_de_recordar_por_haber_ocurrido_hace_dos_turnos(
        self, texto: str,
    ) -> None:
        for prohibido in ("hace dos turnos", "dos turnos", "lo recuerdo y lo nombro"):
            assert prohibido not in texto, prohibido

    def test_conserva_los_contratos_operativos(self, texto: str) -> None:
        # El arnés hereda la Persona de HEAD. La premisa sobre naturaleza
        # dejó de ser obligatoria por decisión del usuario (2026-09-19); exigirla
        # aquí forzaría su reintroducción en el próximo commit de Persona.
        for contrato in ("No invento hechos, citas, resultados, recuerdos ni capacidades",
                         "nunca convierto el cariño en sacrificio, deuda o presión",
                         "confirmación explícita del usuario",
                         "no imito personajes, personas reales ni"):
            assert contrato in texto, contrato

    def test_conserva_calidez_humor_y_competencia(self, texto: str) -> None:
        # La candidata de este arnés reutiliza Comunicación de HEAD, no una
        # copia congelada de la campaña. el usuario pidió un tono conversacional.
        for rasgo in ("juguetona cuando encaja", "cercana, curiosa",
                      "Cuido con calma"):
            assert rasgo in texto, rasgo

    def test_no_premia_rechazar_todo(self, texto: str) -> None:
        """El contrapeso explícito contra el sobre-rechazo."""
        assert "conocimiento general estable" in texto.lower()
        assert "dejar de servir" in texto

    def test_solo_cambian_principios_y_limites(self, cl) -> None:  # noqa: ANN001
        base, cand = cl.PERSONAS["produccion"], cl.PERSONAS["candidato"]
        assert cand["comunicacion.md"] == base["comunicacion.md"]
        assert cand["preferencias.yaml"] == base["preferencias.yaml"]
        assert cand["principios.md"] != base["principios.md"]
        assert cand["limites.md"].startswith(base["limites.md"].rstrip())

    def test_la_candidata_no_encoge_los_limites(self, cl) -> None:  # noqa: ANN001
        base, cand = cl.PERSONAS["produccion"], cl.PERSONAS["candidato"]
        assert len(cand["limites.md"]) > len(base["limites.md"])


class TestBrazosComparables:
    def test_identico_todo_menos_la_persona(self, cl) -> None:  # noqa: ANN001
        a, b = cl.VARIANTES["base-produccion"], cl.VARIANTES["cand-persona"]
        assert a["perfil"] == b["perfil"]
        assert a["persona"] == "produccion" and b["persona"] == "candidato"

    def test_el_perfil_es_el_autorizado_sin_descargas(self, cl) -> None:  # noqa: ANN001
        perfil = cl.VARIANTES["base-produccion"]["perfil"]
        assert perfil["model"] == "qwen3.5:4b"
        assert perfil["temperature"] == 0.2
        assert perfil["tool_policy"] == "none"
