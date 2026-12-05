"""M2-E d · el interruptor y la declaración subordinada de `suggest_link`.

Aceptación de funcionalidad nueva. `memory.suggest_links` viene **apagado**
y solo puede restar: aunque esté encendido, no se declara nada si la
política de herramientas apagó la sugerencia de recuerdos o si la
composición no trae el servicio de enlaces.
"""

# A personal assertion keeps the memory tool eligible while this matrix
# isolates the link switch; greeting-only abstention is tested separately.
from __future__ import annotations

from pathlib import Path

from test_memoria_m2c_aceptacion import Arnes
from test_memoria_m2d_conversacion import conversacion, decir

from asuna.config.settings import MemoryFunctionalSettings


def declaradas(provider) -> tuple[str, ...]:  # noqa: ANN001
    return tuple(t.name for t in provider.captured_requests[-1].tools_declared)


class TestPorDefectoApagado:
    def test_el_ajuste_viene_desactivado(self) -> None:
        assert MemoryFunctionalSettings().suggest_links is False

    async def test_sin_encenderlo_no_se_declara(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            conv, provider = conversacion(h, tmp_path)
            r = await decir(conv, h, "Me gusta el jazz")
            assert declaradas(provider) == ("suggest_memory",)
            assert "suggest_link" not in r.text


class TestSubordinado:
    async def test_encendido_y_con_enlaces_se_declara(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            conv, provider = conversacion(h, tmp_path, sugerir_enlaces=True)
            await decir(conv, h, "Me gusta el jazz")
            assert declaradas(provider) == ("suggest_memory", "suggest_link")

    async def test_la_politica_de_herramientas_manda(self, tmp_path: Path) -> None:
        """`tool_policy = none` deja el turno SIN herramientas declaradas; la
        conversación con el proveedor sigue existiendo."""
        async with Arnes(tmp_path) as h:
            conv, provider = conversacion(
                h, tmp_path, sugerir_enlaces=True, sugerir_recuerdos=False)
            r = await decir(conv, h, "Me gusta el jazz")
            assert declaradas(provider) == ()
            assert r.llm_called and provider.call_count == 1

    async def test_sin_servicio_de_enlaces_no_se_declara(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            conv, provider = conversacion(
                h, tmp_path, sugerir_enlaces=True, enlaces=False)
            await decir(conv, h, "Me gusta el jazz")
            assert declaradas(provider) == ("suggest_memory",)


class TestBloqueDeCapacidades:
    async def test_el_bloque_anuncia_exactamente_lo_declarado(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            conv, provider = conversacion(h, tmp_path, sugerir_enlaces=True)
            await decir(conv, h, "Me gusta el jazz")
            sistema = provider.captured_requests[-1].system
            assert "- `suggest_memory`," in sistema
            assert "- `suggest_link`, y solo como PROPUESTA entre dos recuerdos" in sistema
            assert "confirmación explícita del usuario" in sistema

    async def test_apagado_el_bloque_no_lo_menciona(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            conv, provider = conversacion(h, tmp_path)
            await decir(conv, h, "Me gusta el jazz")
            assert "suggest_link" not in provider.captured_requests[-1].system
