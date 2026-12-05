"""M2-E b · el lote de herramientas se resuelve antes de producir efectos.

Regla única para el flujo de sugerencias: **a lo sumo una llamada**,
declarada en esa misma petición y con argumentos válidos. Cualquier otra
forma descarta el lote ENTERO, antes de crear propuestas, reservas o
eventos: no se ejecuta una y se descarta la otra después.

Clasificación:

- `TestCambioDeliberado`: endurecimiento **aprobado** de la ruta antigua de
  `suggest_memory`. En el padre estos lotes SÍ proponían; ahora se
  descartan. Falla en el padre por conducta.
- `TestConductaConservada`: una `suggest_memory` legítima y sola sigue
  funcionando igual. Pasa en los dos árboles.
- El resto es aceptación de la regla nueva.
"""

# Source contract: the preference must actually be stated by the user.
# Drinking coffee once does not support inventing a lasting preference.
from __future__ import annotations

from pathlib import Path

import pytest

from test_memoria_m2c_aceptacion import Arnes
from test_memoria_m2d_conversacion import conversacion, decir

from asuna.llm.models import LLMResponse, ToolCallRequest, UsageMetadata

CAFE = "me gusta el cafe de olla"


def respuesta(texto: str, *llamadas: ToolCallRequest) -> LLMResponse:
    return LLMResponse(
        text=texto, provider="fake", usage=UsageMetadata(), latency_ms=1,
        complete=True, tool_calls=tuple(llamadas))


def memoria(content: str = CAFE, **extra: object) -> ToolCallRequest:
    return ToolCallRequest(tool_name="suggest_memory", params={"content": content, **extra})


def enlace(a: str = "a" * 32, b: str = "b" * 32, **extra: object) -> ToolCallRequest:
    return ToolCallRequest(tool_name="suggest_link", params={"a_id": a, "b_id": b, **extra})


async def propuestas(h: Arnes) -> int:
    fila = await h.db.fetch_one(
        "SELECT COUNT(*) FROM memories WHERE status = 'proposed'")
    return int(fila[0])


async def eventos(h: Arnes) -> int:
    fila = await h.db.fetch_one("SELECT COUNT(*) FROM proposal_shown_events")
    return int(fila[0])


class TestConductaConservada:
    """Pasa en los dos árboles: no se rompe lo que ya funcionaba."""

    async def test_una_suggest_memory_sola_y_legitima(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            conv, _ = conversacion(h, tmp_path, guion=[respuesta("Claro.", memoria())])
            r = await decir(conv, h, "me gusta el cafe de olla")
            assert "¿quieres que recuerde esto?" in r.text.lower()
            assert await propuestas(h) == 1 and await eventos(h) == 1

    async def test_sin_llamadas_no_pasa_nada(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            conv, _ = conversacion(h, tmp_path, guion=[respuesta("Claro.")])
            r = await decir(conv, h, "hola")
            assert r.text == "Claro."
            assert await propuestas(h) == 0 and await eventos(h) == 0


class TestCambioDeliberado:
    """Endurecimiento aprobado: en el padre estos lotes proponían."""

    @pytest.mark.parametrize("llamadas, nombre", [
        ((memoria(), enlace()), "memoria_y_enlace"),
        ((enlace(), memoria()), "enlace_y_memoria"),
        ((memoria(), memoria("otra cosa distinta")), "dos_memorias"),
        ((memoria(), ToolCallRequest(tool_name="inventada", params={})), "con_desconocida"),
    ])
    async def test_un_lote_multiple_se_descarta_entero(
        self, llamadas: tuple, nombre: str, tmp_path: Path
    ) -> None:
        async with Arnes(tmp_path) as h:
            conv, _ = conversacion(h, tmp_path, guion=[respuesta("Claro.", *llamadas)])
            r = await decir(conv, h, "me gusta el cafe de olla")
            # El texto normal se conserva; ninguna propuesta, ningún evento.
            assert r.text == "Claro."
            assert await propuestas(h) == 0 and await eventos(h) == 0


class TestArgumentosYNombres:
    @pytest.mark.parametrize("llamada", [
        ToolCallRequest(tool_name="suggest_memory", params={}),                    # falta content
        ToolCallRequest(tool_name="suggest_memory", params={"content": ""}),       # vacío
        ToolCallRequest(tool_name="suggest_memory", params={"content": 42}),       # tipo
        ToolCallRequest(tool_name="suggest_memory", params={"content": CAFE, "extra": 1}),
        ToolCallRequest(tool_name="inventada", params={"content": CAFE}),
        ToolCallRequest(tool_name="suggest_link", params={"a_id": "x", "b_id": "y"}),
    ])
    async def test_lo_invalido_o_no_declarado_no_propone(
        self, llamada: ToolCallRequest, tmp_path: Path
    ) -> None:
        """`suggest_link` entra aquí a propósito: en este turno NO se declara,
        y no basta con que el nombre exista en el código."""
        async with Arnes(tmp_path) as h:
            conv, _ = conversacion(h, tmp_path, guion=[respuesta("Claro.", llamada)])
            r = await decir(conv, h, "me gusta el cafe de olla")
            assert r.text == "Claro."
            assert await propuestas(h) == 0 and await eventos(h) == 0

    async def test_la_clase_invalida_descarta_el_lote(self, tmp_path: Path) -> None:
        """CAMBIO DECLARADO (correctivo de M2-E). Esta prueba fijaba que un
        `clase` inventado «se ignora, como hasta ahora» y la propuesta se
        creaba igual. Eso contradecía la regla aprobada —argumentos válidos
        para el esquema, no solo `content` válido—: `clase` está declarada con
        un vocabulario cerrado, así que un valor fuera de él es un argumento
        inválido y descarta el lote entero. La matriz completa (tipos, `null`,
        vocabulario y clases legítimas) está en
        `test_memoria_m2e_correctivo.py::TestClaseDeSuggestMemory`."""
        async with Arnes(tmp_path) as h:
            conv, _ = conversacion(
                h, tmp_path,
                guion=[respuesta("Claro.", memoria(clase="inventada"))])
            r = await decir(conv, h, "me gusta el cafe de olla")
            assert r.text == "Claro."
            assert await propuestas(h) == 0 and await eventos(h) == 0


class TestNoDeclaradaAunqueValida:
    """Si la herramienta no se declaró en ESTA petición, no basta con que el
    nombre exista y los argumentos sean válidos: el lote se descarta."""

    async def test_suggest_link_valida_pero_no_declarada(self, tmp_path: Path) -> None:
        from test_memoria_m2e_sugerencia import PREGUNTA, par, sugerir

        async with Arnes(tmp_path) as h:
            a, b = await par(h)
            # Interruptor apagado: `suggest_link` NO se declara este turno,
            # aunque el par sí estaría en la lista blanca.
            conv, provider = conversacion(
                h, tmp_path, guion=[respuesta("Suena duro.", sugerir(a, b))])
            r = await decir(conv, h, PREGUNTA)
            assert "suggest_link" not in tuple(
                t.name for t in provider.captured_requests[-1].tools_declared)
            assert r.text == "Suena duro."
            fila = await h.db.fetch_one("SELECT COUNT(*) FROM memory_links")
            assert int(fila[0]) == 0 and await eventos(h) == 0

    async def test_declarada_y_valida_si_propone(self, tmp_path: Path) -> None:
        """Control: el mismo par, con la herramienta declarada, sí propone."""
        from test_memoria_m2e_sugerencia import PREGUNTA, par, sugerir

        async with Arnes(tmp_path) as h:
            a, b = await par(h)
            conv, _ = conversacion(
                h, tmp_path, sugerir_enlaces=True,
                guion=[respuesta("Suena duro.", sugerir(a, b))])
            await decir(conv, h, PREGUNTA)
            fila = await h.db.fetch_one("SELECT COUNT(*) FROM memory_links")
            assert int(fila[0]) == 1
