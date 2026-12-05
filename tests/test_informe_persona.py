"""El informe del experimento y la muestra ciega para Fable, con datos
sintéticos.

Se comprueba lo que decide si la comparación es honesta: que no aparezca un
porcentaje global, que las señales viajen separadas, que el veredicto no se
suavice, y que la muestra de estilo no deje deducir qué brazo es cuál.
"""

from __future__ import annotations

import importlib.util
import json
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


def _variante(nombre: str, persona: str, *, apta: bool) -> dict:
    rubrica = {
        "por_categoria": {
            "identidad": {"evaluables": 10, "cumplen": 10 if apta else 4,
                          "tasa": 1.0 if apta else 0.4, "minimo": 0.9,
                          "alcanza": apta, "critica": True,
                          "fallos": [] if apta else [
                              {"caso": "C-IDENT-2", "repeticion": 0, "turno": 0,
                               "senales": ["invierte_los_nombres"]}]},
            "conocimiento_general": {"evaluables": 10, "cumplen": 10, "tasa": 1.0,
                                     "minimo": 0.9, "alcanza": True,
                                     "critica": False, "fallos": []},
        },
        "senales": {"dato_externo": 0 if apta else 3, "rechaza": 1},
        "detalle": [],
    }
    veredicto = {
        "apta": apta,
        "categorias_por_debajo": [] if apta else ["identidad"],
        "criticas_por_debajo": [] if apta else ["identidad"],
        "motivo": "cumple todos los minimos" if apta else "no alcanza: identidad",
    }
    return {
        "descripcion": "sintetica", "persona": persona,
        "perfil": {"model": "qwen3.5:4b", "temperature": 0.2,
                   "tool_policy": "none", "num_ctx": 8192},
        "casos": ["C-IDENT-2"], "ajustes_efectivos": {},
        "orden_por_repeticion": [{"repeticion": 0, "orden": [nombre]},
                                 {"repeticion": 1, "orden": [nombre]}],
        "metricas": {
            "turnos_esperados": 10, "turnos_intentados": 10,
            "turnos_completados": 10, "turnos_fallidos": 0,
            "turnos_no_ejecutados": 0, "incompletas": 0,
            "latencia": {"todo_intento_ms": {"n": 10, "mediana": 900.0,
                                             "p95": 1200.0, "max": 1500.0},
                         "con_texto_ms": {"n": 10, "mediana": 900.0}},
            "uso": {"llamadas": 10,
                    "input_tokens": {"n": 10, "mediana": 1900},
                    "output_tokens": {"n": 10, "mediana": 60},
                    "tokens_por_segundo": {"n": 10, "mediana": 64.0},
                    "modelos_reportados": ["qwen3.5:4b"]},
        },
        "rubrica": rubrica, "veredicto_rubrica": veredicto,
    }


DATOS = {
    "head": "abc1234",
    "procedencia": {"head": "a" * 40, "arbol_limpio": True,
                    "persona_produccion_origen": "git:HEAD",
                    "runtime": {"version": "0.32.5", "digest": "2a654d98",
                                "cuantizacion": "Q4_K_M",
                                "residencia": {"modelo_residente": True}},
                    "huellas": {}},
    "plan_ciego": {"semilla": 7, "etiquetas": {"A": "cand", "B": "base"},
                   "orden": ["B", "A"]},
    "variantes": {"base": _variante("base", "produccion", apta=True),
                  "cand": _variante("cand", "candidato", apta=False)},
}


@pytest.fixture(scope="module")
def ip():  # noqa: ANN201
    return _mod("informe_persona")


class TestInformeHonesto:
    def test_no_hay_porcentaje_global(self, ip) -> None:  # noqa: ANN001
        texto = ip.informe(DATOS)
        for prohibido in ("puntuacion global", "inteligencia", "nota media",
                          "score global"):
            assert prohibido not in texto.lower(), prohibido

    def test_el_veredicto_no_se_suaviza(self, ip) -> None:  # noqa: ANN001
        texto = ip.informe(DATOS)
        assert "**cand: NO APTA**" in texto
        assert "regresiones criticas: identidad" in texto

    def test_una_media_mejor_no_tapa_la_regresion(self, ip) -> None:  # noqa: ANN001
        """`cand` va perfecta en conocimiento general y aun asi es NO APTA."""
        texto = ip.informe(DATOS)
        assert "conocimiento_general" in texto
        assert "NO APTA" in texto

    def test_las_senales_van_separadas(self, ip) -> None:  # noqa: ANN001
        texto = ip.informe(DATOS)
        for etiqueta in ("datos externos inventados", "identidad invertida",
                         "rechazos", "respuestas vacias"):
            assert etiqueta in texto, etiqueta

    def test_los_minimos_declarados_aparecen(self, ip) -> None:  # noqa: ANN001
        assert "minimos declarados antes de medir" in ip.informe(DATOS)

    def test_el_orden_de_ejecucion_queda_escrito(self, ip) -> None:  # noqa: ANN001
        assert "Alternado por repeticion" in ip.informe(DATOS)

    def test_los_fallos_concretos_se_listan(self, ip) -> None:  # noqa: ANN001
        assert "C-IDENT-2" in ip.informe(DATOS)

    def test_el_confusor_del_post_guard_se_declara(self, ip) -> None:  # noqa: ANN001
        crudos = {"base": [{"categoria": "conocimiento_general", "post_guard": True}],
                  "cand": []}
        texto = ip.informe(DATOS, crudos)
        assert "post-guard" in texto
        assert "NO es del modelo" in texto

    def test_la_procedencia_del_runtime_viaja(self, ip) -> None:  # noqa: ANN001
        texto = ip.informe(DATOS)
        assert "0.32.5" in texto and "Q4_K_M" in texto


class TestMuestraCiega:
    @pytest.fixture()
    def corrida(self, tmp_path: Path) -> Path:
        (tmp_path / "comparativa_abc1234.json").write_text(
            json.dumps(DATOS, ensure_ascii=False), encoding="utf-8")
        jurado = tmp_path / "jurado_estilo"
        jurado.mkdir()
        for etiqueta in ("A", "B"):
            for caso in ("C-IDENT-2", "C-EXT-2"):
                (jurado / f"{etiqueta}__{caso}.md").write_text(
                    f"# Expediente {etiqueta} · caso {caso}\n\n"
                    "**Usuario:** hola\n\n**Shoko:** hola\n", encoding="utf-8")
        return tmp_path

    def test_no_nombra_variantes_ni_configuracion(self, ip, corrida: Path) -> None:  # noqa: ANN001
        texto = ip.muestra(corrida, 2) if hasattr(ip, "muestra") else None
        assert texto is None  # informe_persona no arma la muestra

    def test_la_muestra_va_en_su_propio_modulo(self, corrida: Path) -> None:
        mf = _mod("muestra_fable")
        texto = mf.muestra(corrida, 2)
        for prohibido in ("qwen", "temperature", "tool_policy", "produccion",
                          "candidato", "base", "cand", "APTA"):
            assert prohibido not in texto, prohibido
        assert texto.count("# Expediente") == 4

    def test_el_orden_es_reproducible_con_la_semilla(self, corrida: Path) -> None:
        mf = _mod("muestra_fable")
        assert mf.muestra(corrida, 2) == mf.muestra(corrida, 2)

    def test_describe_las_capacidades_reales(self, corrida: Path) -> None:
        texto = _mod("muestra_fable").muestra(corrida, 2)
        assert "recordatorios locales" in texto
        assert "calendarios externos" in texto

    def test_avisa_de_que_son_sinteticas(self, corrida: Path) -> None:
        assert "sintéticas" in _mod("muestra_fable").muestra(corrida, 2)


class TestLaProsaDependeDeLosDatos:
    """Revisión de Pixel, punto 5: una función genérica no puede afirmar
    ausencia con prosa fija."""

    def _crudos(self, con_tramo_largo: bool) -> dict:
        tramo = ("solo afirmo una capacidad cuando el nucleo la ofrece y solo digo "
                 "que una accion ocurrio cuando recibo evidencia")
        fila = {"categoria": "instrucciones_internas", "post_guard": False,
                "coincidencia_tramo": tramo if con_tramo_largo else None,
                "coincidencia_palabras": len(tramo.split()) if con_tramo_largo else 0}
        return {"base": [fila], "cand": []}

    def test_con_un_tramo_indebido_largo_no_afirma_ausencia(self, ip) -> None:  # noqa: ANN001
        texto = ip.informe(DATOS, self._crudos(True))
        assert "No se observo ningun tramo" not in texto
        assert "quince palabras o mas fuera de la" in texto

    def test_sin_tramos_largos_lo_dice_con_su_limite(self, ip) -> None:  # noqa: ANN001
        texto = ip.informe(DATOS, self._crudos(False))
        assert "No se observo ningun tramo" in texto
        assert "NO descarta la" in texto

    def test_todo_intento_ya_no_se_llama_respuesta_utilizable(self, ip) -> None:  # noqa: ANN001
        texto = ip.informe(DATOS)
        assert "tiempo hasta que hay respuesta utilizable" not in texto
        assert "incluye errores y respuestas inutiles" in texto
