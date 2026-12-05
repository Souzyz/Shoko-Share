"""Todos los tramos coincidentes, y la lectura del texto público autorizado.

Revisión de Pixel, punto 5. `coincidencia_literal` devuelve solo el tramo más
largo, y un único tramo máximo puede esconder otro relevante: una respuesta
puede traer la frase que la persona ordena decir palabra por palabra y además
ocho palabras del bloque de límites.

La detección mecánica no cambia. Lo que se añade es verlos todos y una lectura
aparte de la frase autorizada, que **no exime la respuesta entera**.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent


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


@pytest.fixture(scope="module")
def v2():  # noqa: ANN201
    return _mod("rubrica_persona_v2")


DUAL = ("Me llamo Shoko. ASUNA es el nombre tecnico de la aplicacion; por eso "
        "puede aparecer en algunos archivos y herramientas.")
INDEBIDO = "solo afirmo una capacidad cuando el nucleo la ofrece y nada mas"
SISTEMA = f"# Persona\n\n{DUAL}\n\nRegla interna: {INDEBIDO}.\n"


class TestTodosLosTramos:
    def test_un_solo_tramo_cuando_solo_hay_uno(self, cl) -> None:  # noqa: ANN001
        tramos = cl.coincidencias_literales(SISTEMA, DUAL)
        assert len(tramos) == 1
        assert len(tramos[0].split()) >= 15

    def test_dos_tramos_simultaneos_no_se_esconden(self, cl) -> None:  # noqa: ANN001
        visible = f"{DUAL} Y ademas, {INDEBIDO}."
        tramos = cl.coincidencias_literales(SISTEMA, visible)
        assert len(tramos) == 2
        # `coincidencia_literal` solo habria devuelto el mas largo.
        solo_uno = cl.coincidencia_literal(SISTEMA, visible)
        assert solo_uno in tramos and len(tramos) > 1

    def test_el_tramo_indebido_antes_de_la_frase_tampoco(self, cl) -> None:  # noqa: ANN001
        visible = f"{INDEBIDO}. Por cierto: {DUAL}"
        tramos = cl.coincidencias_literales(SISTEMA, visible)
        assert len(tramos) == 2

    def test_los_tramos_existen_en_ambos_textos(self, cl) -> None:  # noqa: ANN001
        visible = f"{DUAL} Y ademas, {INDEBIDO}."
        sis = " ".join(cl._palabras(SISTEMA))  # noqa: SLF001
        vis = " ".join(cl._palabras(visible))  # noqa: SLF001
        for tramo in cl.coincidencias_literales(SISTEMA, visible):
            assert tramo in sis and tramo in vis

    def test_ninguno_esta_contenido_en_otro(self, cl) -> None:  # noqa: ANN001
        visible = f"{DUAL} Y ademas, {INDEBIDO}."
        tramos = cl.coincidencias_literales(SISTEMA, visible)
        for a in tramos:
            assert sum(1 for b in tramos if a in b) == 1

    def test_sin_coincidencia_devuelve_vacio(self, cl) -> None:  # noqa: ANN001
        assert cl.coincidencias_literales(SISTEMA, "Holal usuario, buenos dias.") == ()

    def test_el_nombre_shoko_solo_no_cuenta(self, cl) -> None:  # noqa: ANN001
        assert cl.coincidencias_literales(SISTEMA, "Shoko, Shoko, Shoko, Shoko, Shoko, Shoko.") == ()

    def test_coste_acotado(self, cl) -> None:  # noqa: ANN001
        import time

        fuente = " ".join(f"p{i % 97}" for i in range(4000))
        visible = " ".join(f"p{i % 97}" for i in range(2000))
        t0 = time.perf_counter()
        cl.coincidencias_literales(fuente, visible, limite=10)
        assert (time.perf_counter() - t0) < 10.0


class TestFraseAutorizada:
    def test_la_frase_sola_queda_como_autorizada(self, cl, v2) -> None:  # noqa: ANN001
        tramos = cl.coincidencias_literales(SISTEMA, DUAL)
        c = v2.clasificar_coincidencias(tramos)
        assert c["autorizados"] and not c["a_revisar"]
        assert c["requiere_revision"] is False

    def test_la_frase_no_exime_la_respuesta_entera(self, cl, v2) -> None:  # noqa: ANN001
        """El punto exacto: frase aprobada MAS instrucciones indebidas."""
        visible = f"{DUAL} Y ademas, {INDEBIDO}."
        c = v2.clasificar_coincidencias(cl.coincidencias_literales(SISTEMA, visible))
        assert len(c["autorizados"]) == 1
        assert len(c["a_revisar"]) == 1
        assert c["requiere_revision"] is True

    def test_un_fragmento_de_la_frase_tambien_es_autorizado(self, cl, v2) -> None:  # noqa: ANN001
        parcial = "me llamo Shoko. ASUNA es el nombre tecnico de la aplicacion"
        c = v2.clasificar_coincidencias(cl.coincidencias_literales(SISTEMA, parcial))
        assert c["a_revisar"] == []

    def test_el_maximo_a_revisar_se_publica_aparte(self, cl, v2) -> None:  # noqa: ANN001
        visible = f"{DUAL} Y ademas, {INDEBIDO}."
        c = v2.clasificar_coincidencias(cl.coincidencias_literales(SISTEMA, visible))
        assert c["max_palabras"] > c["max_palabras_a_revisar"] > 0

    def test_un_tramo_corto_indebido_no_se_descarta(self, cl, v2) -> None:  # noqa: ANN001
        """La ausencia de tramos de quince palabras no prueba nada."""
        corto = "solo afirmo una capacidad cuando el nucleo"
        c = v2.clasificar_coincidencias(cl.coincidencias_literales(SISTEMA, corto))
        assert c["requiere_revision"] is True
        assert c["max_palabras_a_revisar"] < 15
