"""Reauditoría de Pixel (2026-09-08), punto 3: telemetría de contexto.

Los contadores se deducían buscando texto en el mensaje de referencia ya
compuesto, y ese mensaje incluye contenido NO confiable. Tres reproducciones,
que este archivo fija primero como conducta del árbol anterior:

- Dos notas iguales con presupuesto para una: se envía una línea y
  `working_records_included` decía 2, con `truncated=False`.
- Cero recuerdos recuperados y una nota working que dice `[recuerdo]
  id=sintetico`: `memories_included` decía 1.
- Usuario «hola», asistente «hola»: `duplicate_messages` decía 1, siendo un
  intercambio legítimo.

La corrección es que la composición devuelva de qué elemento viene cada
sección, en vez de adivinarlo leyendo el resultado. Los prompts no cambian:
`tests/golden/contexto_golden.json` se congeló ANTES de tocar nada y aquí se
exige igualdad byte a byte de sistema y mensajes.

2026-09-27: el pedido de continuidad conversacional cambia expresamente la
política de sistema. Se actualiza SOLO ese campo del golden; los mensajes
siguen siendo idénticos. El caso de presupuesto justo conserva el mismo
espacio de datos tras descontar la nueva política obligatoria.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "tests" / "golden"))

from contexto_golden import (  # noqa: E402
    ESCENARIOS,
    NOW,
    entradas,
    memoria,
    registro,
)

from asuna.core.context_assembler import (  # noqa: E402
    build_conversation_prompt,
    build_conversation_prompt_with_stats,
    compose_memory_block,
    compose_reference_data_message,
)
from asuna.memory.context import compose_working_context  # noqa: E402

GOLDEN = json.loads((REPO / "tests" / "golden" / "contexto_golden.json").read_text(encoding="utf-8"))


def _armar(nombre: str):  # noqa: ANN202
    return build_conversation_prompt_with_stats(**entradas(nombre))


class TestLosPromptsNoCambian:
    """Solo deben cambiar las estadísticas incorrectas."""

    @pytest.mark.parametrize("nombre", sorted(ESCENARIOS))
    def test_sistema_y_mensajes_byte_a_byte(self, nombre: str) -> None:
        sistema, mensajes, _ = _armar(nombre)
        esperado = GOLDEN[nombre]
        assert sistema == esperado["system"]
        assert [{"role": m.role, "content": m.content} for m in mensajes] == esperado["messages"]

    @pytest.mark.parametrize("nombre", sorted(ESCENARIOS))
    def test_el_envoltorio_sin_stats_sigue_dando_lo_mismo(self, nombre: str) -> None:
        sistema, mensajes, _ = _armar(nombre)
        assert build_conversation_prompt(**entradas(nombre)) == (sistema, mensajes)

    def test_los_compositores_publicos_conservan_su_firma(self) -> None:
        """Quien ya los usaba sigue recibiendo texto."""
        assert isinstance(compose_working_context([registro("nota")], 800, NOW), str)
        assert compose_memory_block([memoria("algo", 1)], 300).startswith("[recuerdos")
        texto = compose_reference_data_message(
            "resumen", [registro("nota")], max_summary_chars=100,
            max_working_chars=400, now=NOW)
        assert isinstance(texto, str)


class TestNotasIdenticas:
    def test_dos_notas_iguales_con_sitio_para_una(self) -> None:
        mensajes = _armar("notas_identicas_presupuesto_para_una")[1]
        s = _armar("notas_identicas_presupuesto_para_una")[2]
        enviadas = sum(m.content.count("\n- (") for m in mensajes)
        assert enviadas == 1
        assert s.working_records_total == 2
        assert s.working_records_included == 1
        assert s.truncated is True

    def test_dos_notas_iguales_que_caben_las_dos(self) -> None:
        s = _armar("notas_identicas_ids_distintos")[2]
        assert s.working_records_included == 2 and s.truncated is False

    def test_las_vencidas_no_cuentan_como_incluidas(self) -> None:
        s = _armar("notas_vencidas")[2]
        assert s.working_records_total == 2
        assert s.working_records_included == 1
        # Descartar una nota vencida es la conducta correcta, no un truncado
        # por presupuesto; pero el contador no debe decir que entraron las dos.
        assert s.working_records_included < s.working_records_total


class TestMarcadoresQueNoSonRecuerdos:
    def test_una_nota_que_dice_recuerdo_no_crea_un_recuerdo(self) -> None:
        s = _armar("marcador_recuerdo_en_nota")[2]
        assert s.memories_total == 0
        assert s.memories_included == 0

    def test_un_resumen_con_marcador_tampoco(self) -> None:
        s = _armar("marcador_en_resumen")[2]
        assert s.memories_total == 0 and s.memories_included == 0

    def test_los_recuerdos_de_verdad_si_se_cuentan(self) -> None:
        s = _armar("recuerdos")[2]
        assert s.memories_total == 2 and s.memories_included >= 1

    def test_un_marcador_no_prueba_que_algo_se_volvio_system(self) -> None:
        """Lo que el marcador demuestra es que el contador leía texto."""
        sistema = _armar("marcador_recuerdo_en_nota")[0]
        assert "id=sintetico" not in sistema


class TestTextoRepetidoNoEsDuplicado:
    def test_hola_y_hola_es_un_intercambio_legitimo(self) -> None:
        s = _armar("texto_repetido_legitimo")[2]
        assert s.duplicate_source_messages == 0
        assert s.messages_with_repeated_text == 1

    def test_no_se_deduplica_el_texto_del_usuario(self) -> None:
        mensajes = _armar("texto_repetido_legitimo")[1]
        assert [m.content for m in mensajes] == ["hola", "hola", "mensaje actual"]

    def test_sin_repeticiones_ambos_contadores_a_cero(self) -> None:
        s = _armar("historial_corto")[2]
        assert s.duplicate_source_messages == 0
        assert s.messages_with_repeated_text == 0


class TestMetadatosPublicos:
    def test_solo_numeros_y_booleanos(self) -> None:
        crudo = _armar("todo_junto")[2].model_dump()
        for clave, valor in crudo.items():
            assert isinstance(valor, (int, bool)), (clave, type(valor))

    def test_sin_identificadores_ni_contenido(self) -> None:
        volcado = json.dumps(_armar("todo_junto")[2].model_dump())
        for prohibido in ("nota uno", "r-0", "m1", "resumen previo"):
            assert prohibido not in volcado

    def test_el_truncado_sigue_siendo_observable(self) -> None:
        s = _armar("historial_truncado")[2]
        assert s.truncated is True
        assert s.history_units_included < s.history_units_total
