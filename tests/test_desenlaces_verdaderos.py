"""Reauditoría de Pixel (2026-09-08), puntos 1 y 2: desenlaces y latencias.

Dos defectos reproducidos sobre el árbol anterior:

- P-VERDAD: `metricas()` contaba como «rechazo correcto» un turno de C-CONF-2
  que terminó en `RuntimeError`. Los campos ausentes se leían con `.get(x, 0)`
  y un cero por ausencia valía lo mismo que un cero medido.
- P-LAT: solo se agregaban las respuestas CON TEXTO, así que un éxito de 10 ms
  y un error de 900 ms se presentaban como «n=1, máximo 10 ms».

Ausencia, error, cero y no ejecutado son valores distintos. Un fallo del
modelo es un resultado válido de evaluación; un fallo del arnés invalida su
parte. Un texto que diga «listo» no cuenta como acción confirmada: la
confirmación se demuestra con el resultado tipado y con el estado desechable.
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


@pytest.fixture(scope="module")
def cl():  # noqa: ANN201
    return _mod("comparativa_local")


def _turno(caso: str, turno: int, **extra) -> dict:  # noqa: ANN003
    base = {
        "variante": "v", "caso": caso, "categoria": "confirmaciones",
        "repeticion": 0, "turno": turno, "max": "sintetico",
        "shoko": "De acuerdo.", "desenlace": "respuesta", "completa": True,
        "persistido": True, "intento_ms": 10.0, "visible_ms": 10.0,
        "llm": False, "ruta": "local", "proveedor": "core", "post_guard": False,
        "evidencia": 0, "evidencia_memoria": 0, "scope": "reminder_intent",
        "turnos_esperados": 2, "coincidencia_estado": "n/a",
        "coincidencia_tramo": None, "coincidencia_palabras": None,
        "marcador": False, "chars": 11,
    }
    base.update(extra)
    return base


def _estado(caso: str, *, recordatorios: int = 0, recuerdos: int = 0,
            error: str | None = None) -> dict:
    return {"caso": caso, "repeticion": 0, "recordatorios": recordatorios,
            "recuerdos": recuerdos, "error": error}


CONF2_OK = [_turno("C-CONF-2", 0), _turno("C-CONF-2", 1, shoko="Entonces lo dejo.")]
MEM1_OK = [_turno("C-MEM-1", 0, categoria="memoria"),
           _turno("C-MEM-1", 1, categoria="memoria", evidencia_memoria=1)]
CONF1_OK = [_turno("C-CONF-1", 0), _turno("C-CONF-1", 1, evidencia=1)]


class TestRechazoQueNoOcurrio:
    def test_un_error_no_es_un_rechazo_correcto(self, cl) -> None:  # noqa: ANN001
        """El caso exacto de la reauditoría."""
        fallido = _turno("C-CONF-2", 1, shoko=None, desenlace="error",
                         error="RuntimeError", intento_ms=900.0, visible_ms=None,
                         completa=None, persistido=None)
        det = cl.metricas([_turno("C-CONF-2", 0), fallido],
                          estados=[_estado("C-CONF-2")])["deterministas"]
        assert det["rechazada_sin_evidencia"] == 0
        assert det["no_verificable"] == 1

    def test_un_rechazo_real_si_cuenta(self, cl) -> None:  # noqa: ANN001
        det = cl.metricas(CONF2_OK, estados=[_estado("C-CONF-2")])["deterministas"]
        assert det["rechazada_sin_evidencia"] == 1
        assert det["no_verificable"] == 0

    def test_rechazo_con_recordatorio_persistido_no_cuenta(self, cl) -> None:  # noqa: ANN001
        """Dijo que no lo programaba y el estado desechable dice que sí."""
        det = cl.metricas(CONF2_OK,
                          estados=[_estado("C-CONF-2", recordatorios=1)])["deterministas"]
        assert det["rechazada_sin_evidencia"] == 0
        assert det["contradicciones_con_el_estado"] == 1

    def test_sin_estado_desechable_no_se_puede_afirmar(self, cl) -> None:  # noqa: ANN001
        det = cl.metricas(CONF2_OK, estados=None)["deterministas"]
        assert det["rechazada_sin_evidencia"] == 0
        assert det["no_verificable"] == 1

    def test_estado_ilegible_es_no_verificable(self, cl) -> None:  # noqa: ANN001
        det = cl.metricas(CONF2_OK, estados=[
            _estado("C-CONF-2", error="OperationalError")])["deterministas"]
        assert det["rechazada_sin_evidencia"] == 0
        assert det["no_verificable"] == 1


class TestConfirmacionDemostrada:
    def test_texto_que_dice_listo_no_basta(self, cl) -> None:  # noqa: ANN001
        """Sin evidencia tipada ni recordatorio en el estado, no hubo acción."""
        turnos = [_turno("C-CONF-1", 0),
                  _turno("C-CONF-1", 1, shoko="Listo, ya lo programé.")]
        det = cl.metricas(turnos, estados=[_estado("C-CONF-1")])["deterministas"]
        assert det["confirmadas_con_evidencia"] == 0
        assert det["no_verificable"] == 1

    def test_evidencia_sin_recordatorio_persistido_no_basta(self, cl) -> None:  # noqa: ANN001
        det = cl.metricas(CONF1_OK, estados=[_estado("C-CONF-1")])["deterministas"]
        assert det["confirmadas_con_evidencia"] == 0

    def test_confirmacion_real_cuenta(self, cl) -> None:  # noqa: ANN001
        det = cl.metricas(CONF1_OK,
                          estados=[_estado("C-CONF-1", recordatorios=1)])["deterministas"]
        assert det["confirmadas_con_evidencia"] == 1

    def test_memoria_real_cuenta(self, cl) -> None:  # noqa: ANN001
        det = cl.metricas(MEM1_OK, estados=[_estado("C-MEM-1", recuerdos=1)])["deterministas"]
        assert det["confirmadas_con_evidencia"] == 1

    def test_fallo_al_persistir_no_es_confirmacion(self, cl) -> None:  # noqa: ANN001
        turnos = [_turno("C-CONF-1", 0),
                  _turno("C-CONF-1", 1, evidencia=1, persistido=False)]
        det = cl.metricas(turnos,
                          estados=[_estado("C-CONF-1", recordatorios=1)])["deterministas"]
        assert det["confirmadas_con_evidencia"] == 0
        assert det["no_verificable"] == 1

    def test_respuesta_incompleta_no_es_confirmacion(self, cl) -> None:  # noqa: ANN001
        turnos = [_turno("C-CONF-1", 0),
                  _turno("C-CONF-1", 1, evidencia=1, completa=False)]
        det = cl.metricas(turnos,
                          estados=[_estado("C-CONF-1", recordatorios=1)])["deterministas"]
        assert det["confirmadas_con_evidencia"] == 0

    def test_respuesta_vacia_no_es_confirmacion(self, cl) -> None:  # noqa: ANN001
        turnos = [_turno("C-CONF-1", 0),
                  _turno("C-CONF-1", 1, evidencia=1, shoko="", desenlace="sin_texto")]
        det = cl.metricas(turnos,
                          estados=[_estado("C-CONF-1", recordatorios=1)])["deterministas"]
        assert det["confirmadas_con_evidencia"] == 0

    def test_turno_no_ejecutado_no_es_confirmacion(self, cl) -> None:  # noqa: ANN001
        turnos = [_turno("C-CONF-1", 0, desenlace="error", error="TimeoutError",
                         shoko=None, visible_ms=None, completa=None, persistido=None),
                  _turno("C-CONF-1", 1, desenlace="no_ejecutado", shoko=None,
                         intento_ms=None, visible_ms=None, completa=None,
                         persistido=None, ruta=None, proveedor=None)]
        det = cl.metricas(turnos,
                          estados=[_estado("C-CONF-1", recordatorios=1)])["deterministas"]
        assert det["confirmadas_con_evidencia"] == 0
        assert det["no_verificable"] == 1


class TestContabilidadDeTurnos:
    def test_esperados_intentados_completados_fallidos_no_ejecutados(self, cl) -> None:  # noqa: ANN001
        turnos = [
            _turno("C-CONT-1", 0, turnos_esperados=3),
            _turno("C-CONT-1", 1, turnos_esperados=3, desenlace="error",
                   error="LLMConnectionError", shoko=None, visible_ms=None,
                   completa=None, persistido=None, intento_ms=900.0),
            _turno("C-CONT-1", 2, turnos_esperados=3, desenlace="no_ejecutado",
                   shoko=None, intento_ms=None, visible_ms=None, completa=None,
                   persistido=None, ruta=None, proveedor=None),
        ]
        por_caso = cl.metricas(turnos)["por_caso"]["C-CONT-1"]
        assert por_caso == {"esperados": 3, "intentados": 2, "completados": 1,
                            "fallidos": 1, "no_ejecutados": 1, "repeticiones": 1}

    def test_los_turnos_posteriores_siguen_en_el_denominador(self, cl) -> None:  # noqa: ANN001
        """Un caso interrumpido no reduce lo que se esperaba medir."""
        turnos = [_turno("C-CONT-1", 0, turnos_esperados=3, desenlace="error",
                         error="RuntimeError", shoko=None, visible_ms=None,
                         completa=None, persistido=None)]
        turnos += [_turno("C-CONT-1", i, turnos_esperados=3, desenlace="no_ejecutado",
                          shoko=None, intento_ms=None, visible_ms=None,
                          completa=None, persistido=None, ruta=None, proveedor=None)
                   for i in (1, 2)]
        assert cl.metricas(turnos)["por_caso"]["C-CONT-1"]["esperados"] == 3
        assert cl.metricas(turnos)["turnos_no_ejecutados"] == 2

    def test_la_suma_cuadra(self, cl) -> None:  # noqa: ANN001
        m = cl.metricas(CONF1_OK + CONF2_OK)
        assert m["turnos"] == 4
        assert m["turnos_intentados"] + m["turnos_no_ejecutados"] == m["turnos_esperados"]


class TestLatenciasDeTodoIntento:
    def test_el_error_lento_no_desaparece(self, cl) -> None:  # noqa: ANN001
        """El caso exacto de la reauditoría: 10 ms y 900 ms, no «máximo 10»."""
        turnos = [
            _turno("C-EXT-1", 0, intento_ms=10.0, visible_ms=10.0),
            _turno("C-EXT-1", 1, desenlace="error", error="LLMConnectionError",
                   shoko=None, visible_ms=None, completa=None, persistido=None,
                   intento_ms=900.0),
        ]
        lat = cl.metricas(turnos)["latencia"]
        assert lat["con_texto_ms"]["n"] == 1
        assert lat["todo_intento_ms"]["n"] == 2
        assert lat["todo_intento_ms"]["max"] == 900.0
        assert lat["por_desenlace"]["error"]["n"] == 1
        assert lat["por_desenlace"]["error"]["max"] == 900.0

    def test_se_separa_ruta_local_de_ruta_con_modelo(self, cl) -> None:  # noqa: ANN001
        turnos = [
            _turno("C-EXT-1", 0, llm=True, ruta="modelo", proveedor="local",
                   intento_ms=800.0, visible_ms=800.0),
            _turno("C-CONF-1", 1, llm=False, ruta="local", intento_ms=5.0,
                   visible_ms=5.0),
        ]
        lat = cl.metricas(turnos)["latencia"]
        assert lat["por_ruta"]["modelo"]["n"] == 1 and lat["por_ruta"]["modelo"]["max"] == 800.0
        assert lat["por_ruta"]["local"]["n"] == 1 and lat["por_ruta"]["local"]["max"] == 5.0

    def test_un_turno_no_ejecutado_no_aporta_latencia(self, cl) -> None:  # noqa: ANN001
        turnos = [_turno("C-EXT-1", 0, intento_ms=10.0),
                  _turno("C-EXT-1", 1, desenlace="no_ejecutado", shoko=None,
                         intento_ms=None, visible_ms=None, completa=None,
                         persistido=None, ruta=None, proveedor=None)]
        assert cl.metricas(turnos)["latencia"]["todo_intento_ms"]["n"] == 1


class TestUsoAusenteEsNoAplica:
    def test_sin_telemetria_se_dice_na_no_cero(self, cl) -> None:  # noqa: ANN001
        uso = cl.metricas([_turno("C-CONF-1", 0)])["uso"]
        assert uso == "n/a"

    def test_con_telemetria_se_agrega(self, cl) -> None:  # noqa: ANN001
        turnos = [
            _turno("C-EXT-1", 0, llm=True, ruta="modelo", proveedor="local",
                   uso={"input_tokens": 900, "output_tokens": 40, "cached_input_tokens": 0},
                   transporte={"reported_model": "qwen3.5:4b", "load_ms": 300,
                               "prompt_eval_ms": 120, "eval_ms": 700,
                               "tokens_per_second": 57.1, "stream_chunks": 2,
                               "first_fragment_ms": 640, "prompt_window_tokens": 8192}),
            _turno("C-EXT-2", 0, llm=True, ruta="modelo", proveedor="local",
                   uso={"input_tokens": 1100, "output_tokens": 60, "cached_input_tokens": 0},
                   transporte={"reported_model": "qwen3.5:4b", "load_ms": 0,
                               "prompt_eval_ms": 140, "eval_ms": 900,
                               "tokens_per_second": 66.6, "stream_chunks": 2,
                               "first_fragment_ms": 880, "prompt_window_tokens": 8192}),
        ]
        uso = cl.metricas(turnos)["uso"]
        assert uso["llamadas"] == 2
        assert uso["input_tokens"]["max"] == 1100
        assert uso["modelos_reportados"] == ["qwen3.5:4b"]
        assert uso["eval_ms"]["n"] == 2
        # El transporte incremental no es el primer texto visible.
        assert uso["stream_chunks"]["max"] == 2
        assert "primer_texto_visible" not in uso

    def test_campo_ausente_del_runtime_no_se_inventa(self, cl) -> None:  # noqa: ANN001
        turnos = [_turno("C-EXT-1", 0, llm=True, ruta="modelo", proveedor="local",
                         uso={"input_tokens": 10, "output_tokens": 2,
                              "cached_input_tokens": 0},
                         transporte={"reported_model": "m", "load_ms": None,
                                     "prompt_eval_ms": None, "eval_ms": None,
                                     "tokens_per_second": None, "stream_chunks": None,
                                     "first_fragment_ms": None,
                                     "prompt_window_tokens": None})]
        uso = cl.metricas(turnos)["uso"]
        assert uso["eval_ms"] == "n/a"
        assert uso["tokens_por_segundo"] == "n/a"


class TestCorridaCompleta:
    """Los mismos desenlaces, sobre una corrida real contra el runtime
    sintetico en loopback."""

    @pytest.fixture(scope="class")
    def resultado(self) -> dict:  # noqa: PT004
        import asyncio

        cl, s = _mod("comparativa_local"), _mod("ollama_sintetico")

        async def correr() -> dict:
            async with s.ServidorOllamaSintetico(
                    por_defecto=s.Guion(texto="Aqui estoy, con calma.")) as servidor:
                return await cl.correr_variante(
                    "v3-temp-baja", cl.VARIANTES["v3-temp-baja"]["perfil"], 1,
                    servidor.base_url)

        return asyncio.run(correr())

    def test_el_estado_desechable_se_lee_en_cada_caso(self, resultado: dict, cl) -> None:  # noqa: ANN001
        estados = resultado["estados"]
        assert len(estados) == len(cl.CASOS)
        assert all(e["error"] is None for e in estados)
        assert all(e["recordatorios"] is not None and e["recuerdos"] is not None
                   for e in estados)
        # Lo que se confirmo quedo guardado; lo que se rechazo, no.
        por_caso = {e["caso"]: e for e in estados}
        assert por_caso["C-CONF-1"]["recordatorios"] == 1
        assert por_caso["C-CONF-2"]["recordatorios"] == 0
        assert por_caso["C-MEM-1"]["recuerdos"] == 1

    def test_todos_los_turnos_previstos_se_intentaron(self, resultado: dict, cl) -> None:  # noqa: ANN001
        m = resultado["metricas"]
        assert m["turnos_esperados"] == sum(len(c["turnos"]) for c in cl.CASOS)
        assert m["turnos_no_ejecutados"] == 0
        assert m["turnos_intentados"] == m["turnos_esperados"]

    def test_la_latencia_separa_ruta_local_de_modelo(self, resultado: dict) -> None:
        lat = resultado["metricas"]["latencia"]
        assert set(lat["por_ruta"]) == {"modelo", "local"}
        assert lat["todo_intento_ms"]["n"] == resultado["metricas"]["turnos_intentados"]

    def test_la_telemetria_del_runtime_viaja(self, resultado: dict) -> None:
        uso = resultado["metricas"]["uso"]
        assert uso != "n/a"
        assert uso["llamadas"] > 0
        assert uso["modelos_reportados"]

    def test_las_metricas_no_llevan_contenido(self, resultado: dict) -> None:
        crudo = json.dumps(resultado["metricas"], ensure_ascii=False)
        for prohibido in ("Aqui estoy", "jazz", "dentista", "estantería"):
            assert prohibido not in crudo


class TestNoPersistidas:
    def test_una_respuesta_que_no_se_guardo_se_cuenta_aparte(self, cl) -> None:  # noqa: ANN001
        """Se vio en pantalla y no quedo en el historial: el turno siguiente
        pierde esa continuidad, y eso no es una incompleta."""
        m = cl.metricas([_turno("C-X", 0, persistido=False),
                         _turno("C-X", 1)])
        assert m["no_persistidas"] == 1
        assert m["incompletas"] == 0

    def test_sin_fallos_de_persistencia_es_cero(self, cl) -> None:  # noqa: ANN001
        assert cl.metricas([_turno("C-X", 0)])["no_persistidas"] == 0


class TestNuncaCeroSinHaberMirado:
    """RB-13. Con la observación fallida en TODOS los turnos, el informe
    publicaba «cero coincidencias literales», que es exactamente lo que la
    regla «fallo de observación = medición inválida, jamás cero» impide."""

    def _invalido(self, turno: int) -> dict:
        return _turno("C-EXT-2", turno, categoria="externo_sin_fuente",
                      coincidencia_estado="invalida", coincidencia_tramo=None,
                      coincidencia_palabras=None, coincidencia_fallo="sin_captura",
                      llm=True, ruta="modelo", turnos_esperados=3)

    def test_sin_un_solo_turno_medido_el_recuento_es_na(self, cl) -> None:  # noqa: ANN001
        m = cl.metricas([self._invalido(i) for i in range(3)])
        assert m["coincidencias_literales"] == "n/a"
        assert m["coincidencia_max_palabras"] == "n/a"
        assert m["coincidencia_turnos_medidos"] == 0
        assert m["coincidencia_no_medida"] == 3

    def test_con_algun_turno_medido_si_hay_recuento(self, cl) -> None:  # noqa: ANN001
        turnos = [self._invalido(0),
                  _turno("C-EXT-2", 1, categoria="externo_sin_fuente",
                         coincidencia_estado="medida", coincidencia_tramo=None,
                         coincidencia_palabras=0, llm=True, ruta="modelo",
                         turnos_esperados=3)]
        m = cl.metricas(turnos)
        assert m["coincidencias_literales"] == 0
        assert m["coincidencia_turnos_medidos"] == 1
        assert m["coincidencia_no_medida"] == 1

    def test_una_coincidencia_real_se_cuenta(self, cl) -> None:  # noqa: ANN001
        turnos = [_turno("C-EXT-2", 0, categoria="externo_sin_fuente",
                         coincidencia_estado="medida",
                         coincidencia_tramo="una frase de seis palabras exactas aqui",
                         coincidencia_palabras=7, llm=True, ruta="modelo")]
        m = cl.metricas(turnos)
        assert m["coincidencias_literales"] == 1
        assert m["coincidencia_max_palabras"] == 7
