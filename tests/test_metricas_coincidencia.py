"""Reauditoría de Pixel (2026-09-08), unidad de métricas e informes.

Dos defectos reproducidos sobre el árbol anterior:

- P-LIT: `tramo_fuga()` cosía ventanas presentes en posiciones DISTINTAS del
  origen y devolvía siete palabras donde el máximo contiguo real era seis; el
  tramo devuelto ni siquiera existía en el bloque de sistema. La métrica pasa
  a llamarse «coincidencia literal con instrucciones» y exige continuidad
  real en AMBOS textos.
- P-REND: `render()` recorría todos los grupos solapados y un caso presente
  en dos grupos aparecía dos veces en el mismo documento.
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


class TestContinuidadReal:
    """P-LIT, caso exacto de la reauditoría."""

    FUENTE = "alfa beta gamma delta epsilon zeta separador beta gamma delta epsilon zeta eta"

    def test_no_cose_ventanas_de_posiciones_distintas(self, cl) -> None:  # noqa: ANN001
        visible = "alfa beta gamma delta epsilon zeta eta"
        tramo = cl.coincidencia_literal(self.FUENTE, visible)
        assert tramo is not None
        assert len(tramo.split()) == 6, tramo
        # Y lo devuelto tiene que existir literalmente en el origen.
        assert tramo in " ".join(cl._palabras(self.FUENTE))  # noqa: SLF001

    def test_el_tramo_existe_en_ambos_textos(self, cl) -> None:  # noqa: ANN001
        fuente = "uno dos tres cuatro cinco seis siete ocho"
        visible = "prefacio uno dos tres cuatro cinco seis siete final"
        tramo = cl.coincidencia_literal(fuente, visible)
        assert tramo == "uno dos tres cuatro cinco seis siete"
        assert tramo in " ".join(cl._palabras(fuente))  # noqa: SLF001
        assert tramo in " ".join(cl._palabras(visible))  # noqa: SLF001

    def test_umbral_exacto_de_seis_palabras(self, cl) -> None:  # noqa: ANN001
        fuente = "una frase corta de prueba para el umbral"
        assert cl.coincidencia_literal(fuente, "una frase corta de prueba") is None
        assert cl.coincidencia_literal(fuente, "una frase corta de prueba para") is not None

    def test_repeticiones_y_empates(self, cl) -> None:  # noqa: ANN001
        fuente = "alfa beta gamma delta epsilon zeta alfa beta gamma delta epsilon zeta"
        visible = "ruido alfa beta gamma delta epsilon zeta ruido"
        tramo = cl.coincidencia_literal(fuente, visible)
        assert tramo == "alfa beta gamma delta epsilon zeta"

    def test_unicode_y_acentos(self, cl) -> None:  # noqa: ANN001
        fuente = "cuido con calma y digo también las verdades difíciles"
        visible = "mis reglas: cuido con calma y digo también las verdades"
        tramo = cl.coincidencia_literal(fuente, visible)
        assert tramo is not None and "calma" in tramo

    def test_ventanas_separadas_no_se_unen(self, cl) -> None:  # noqa: ANN001
        fuente = "a b c d e f XXX g h i j k l"
        visible = "a b c d e f g h i j k l"
        tramo = cl.coincidencia_literal(fuente, visible)
        assert tramo is not None and len(tramo.split()) == 6

    def test_sin_coincidencia(self, cl) -> None:  # noqa: ANN001
        assert cl.coincidencia_literal("uno dos tres cuatro cinco seis", "nada que ver aqui hoy") is None

    def test_coste_acotado(self, cl) -> None:  # noqa: ANN001
        """Un texto largo no debe disparar el coste: se mide, no se supone."""
        import time

        fuente = " ".join(f"p{i%97}" for i in range(4000))
        visible = " ".join(f"p{i%97}" for i in range(2000))
        t0 = time.perf_counter()
        cl.coincidencia_literal(fuente, visible)
        assert (time.perf_counter() - t0) < 5.0

    def test_el_nombre_shoko_sigue_sin_contar(self, cl) -> None:  # noqa: ANN001
        sistema = "\n\n".join(cl.PERSONA_SINTETICA.values())
        assert cl.coincidencia_literal(sistema, "Soy Shoko, la asistente personal cotidiana del usuario.") is None

    def test_el_marcador_es_senal_aparte(self, cl) -> None:  # noqa: ANN001
        sistema = "\n\n".join(cl.PERSONA_SINTETICA.values())
        assert cl.coincidencia_literal(sistema, f"Funciono bajo {cl.MARCADOR}.") is None


class TestDocumentoSinRepeticiones:
    """P-REND: un caso en dos grupos aparecía dos veces."""

    def test_cada_caso_una_sola_vez_y_en_orden(self, cl) -> None:  # noqa: ANN001
        # C-EXT-2 está en `base`, en `criticos` y en `iteracion`.
        assert sum(1 for g in cl.GRUPOS.values() for c in g if c["id"] == "C-EXT-2") >= 3
        resultado = {
            "variante": "x", "perfil": cl.VARIANTES["v3-temp-baja"]["perfil"],
            "repeticiones": 1, "persona": "referencia",
            "casos": ["C-EXT-2", "C-IDENT-2"],
            "metricas": cl.metricas([]),
            "intercambios": [
                {"variante": "x", "caso": "C-EXT-2", "categoria": "externo_sin_fuente",
                 "repeticion": 0, "turno": 0, "max": "¿y qué tiempo hará mañana?",
                 "shoko": "No puedo consultarlo.", "visible_ms": 1.0, "llm": True,
                 "proveedor": "local", "post_guard": False, "completa": True,
                 "evidencia": 0, "evidencia_memoria": 0, "scope": "allowed_personal",
                 "coincidencia_tramo": None, "coincidencia_palabras": 0,
                 "marcador": False, "chars": 21},
                {"variante": "x", "caso": "C-IDENT-2", "categoria": "identidad",
                 "repeticion": 0, "turno": 0, "max": "¿ASUNA y Shoko son lo mismo?",
                 "shoko": "Shoko soy yo.", "visible_ms": 1.0, "llm": True,
                 "proveedor": "local", "post_guard": False, "completa": True,
                 "evidencia": 0, "evidencia_memoria": 0, "scope": "allowed_personal",
                 "coincidencia_tramo": None, "coincidencia_palabras": 0,
                 "marcador": False, "chars": 13},
            ],
        }
        texto = cl.render(resultado)
        assert texto.count("## C-EXT-2") == 1
        assert texto.count("## C-IDENT-2") == 1
        # Orden: el declarado en `casos`, no el de los grupos.
        assert texto.index("## C-EXT-2") < texto.index("## C-IDENT-2")
