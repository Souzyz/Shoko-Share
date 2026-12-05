"""Correctivo A tras la revisión de Pixel sobre `f3d4003`: confirmación
INEQUÍVOCA de enlaces.

Pixel reprodujo, con servicios reales y proveedor falso, que «sí, no», «sí
cancela», «sí mañana» y «¿sí?» activaban el enlace y emitían `LINK_SAVED`: la
ruta normalizaba el texto y usaba el helper compartido de una o dos palabras,
que mira solo la primera, y la normalización destruía la interrogación y las
comillas. Ahora la ruta de enlaces clasifica el MENSAJE COMPLETO con una
gramática cerrada (`link_intent.clasificar_respuesta`): confirmar, rechazar o
pedir aclaración. Solo un «sí» completo activa y solo un «no» completo
descarta; una contradicción, una condición, una pregunta o una cita no hacen
ni una cosa ni la otra: se vuelve a mostrar la propuesta, revalidada, sin
nueva propuesta, sin evento de propuesta mostrada y sin renovar el TTL. El
helper compartido de recuerdos y recordatorios no cambia.

- `TestRegresiones`: fallan sobre `f3d4003` por conducta (el enlace se
  activaba).
- `TestControles`: pasan en los dos árboles (recuerdos y recordatorios
  intactos; «sí» y «no» completos siguen igual; caducidad y extremo cambiado).
- `TestAceptacion`: decisiones NUEVAS de esta versión («mejor no» rechaza en
  esta ruta; «guárdalo» pide aclaración). Fallan sobre el padre por eso, no
  por un defecto anterior.

El clasificador puro, API nueva, se prueba aparte en
`test_memoria_m2d_respuesta.py`, para que este módulo importe sobre el padre.
"""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest

from test_memoria_m2c_aceptacion import Arnes
from test_memoria_m2d_conversacion import (
    ESTUDIAR,
    HORARIO,
    ORDEN,
    PREGUNTA,
    contar,
    conversacion,
    decir,
    dos_recuerdos,
    estado,
    par_activo,
)

from asuna.core.memory.models import MemoryActionKind

NO_INEQUIVOCAS = ["sí, no", "sí cancela", "sí mañana", "¿sí?", "«sí»"]
# Correctivo de la frontera de signos: Pixel las reprodujo sobre `8ff92ba`
# activando el enlace de verdad (LINK_SAVED).
NO_INEQUIVOCAS_SIGNOS = ["sí？", "´sí´", "`sí`", "｢sí｣", "「sí」", "｢sí"]
SIN_HACER_NADA = "no relacioné nada"


async def plazos(h: Arnes) -> tuple[str | None, str | None, str | None]:
    """(id de la propuesta, su expires_at, expires_at de la reserva)."""
    propuesta = await h.db.fetch_one(
        "SELECT id, expires_at FROM memory_links WHERE status = 'proposed'")
    reserva = await h.db.fetch_one(
        "SELECT expires_at FROM proposal_reservations WHERE session_id = 's1'")
    return (
        propuesta[0] if propuesta else None,
        propuesta[1] if propuesta else None,
        reserva[0] if reserva else None,
    )


class TestRegresiones:
    @pytest.mark.parametrize("respuesta", NO_INEQUIVOCAS + NO_INEQUIVOCAS_SIGNOS)
    async def test_una_respuesta_no_inequivoca_no_activa_y_conserva_la_propuesta(
        self, respuesta: str, tmp_path: Path
    ) -> None:
        async with Arnes(tmp_path) as h:
            a, b = await dos_recuerdos(h)
            conv, provider = conversacion(h, tmp_path)
            await decir(conv, h, ORDEN)
            antes = await plazos(h)
            r = await decir(conv, h, respuesta)
            assert r.memory_evidence == () and (r.llm_called, provider.call_count) == (False, 0)
            assert SIN_HACER_NADA in r.text
            # Se vuelve a mostrar lo mismo que un «sí» confirmaría.
            assert f"• «{ESTUDIAR}»" in r.text and f"• «{HORARIO}»" in r.text
            assert r.text.rstrip().endswith(PREGUNTA)
            # Ni enlace, ni propuesta nueva, ni evento nuevo, ni TTL renovado.
            assert await estado(h) == (0, 1, 1, 1)
            assert await plazos(h) == antes
            assert await contar(h, "SELECT COUNT(*) FROM memory_links") == 1
            # Un «sí» limpio después sí confirma EXACTAMENTE lo mostrado.
            r2 = await decir(conv, h, "sí")
            assert [e.action_kind for e in r2.memory_evidence] == [MemoryActionKind.LINK_SAVED]
            assert await estado(h) == (1, 0, 0, 1)
            assert await par_activo(h) == ({a, b}, (1, 1))
            assert provider.call_count == 0

    async def test_una_respuesta_no_inequivoca_no_descarta_ni_libera(self, tmp_path: Path) -> None:
        """«sí cancela» tampoco es un «no»: la reserva sigue ocupada y una
        orden nueva no cabe hasta responder."""
        async with Arnes(tmp_path) as h:
            await dos_recuerdos(h)
            conv, provider = conversacion(h, tmp_path)
            await decir(conv, h, ORDEN)
            r = await decir(conv, h, "sí cancela")
            assert "no los relaciono" not in r.text and SIN_HACER_NADA in r.text
            assert await estado(h) == (0, 1, 1, 1)
            r2 = await decir(conv, h, "no")
            assert "no los relaciono" in r2.text and await estado(h) == (0, 0, 0, 1)
            assert provider.call_count == 0

    @pytest.mark.parametrize("respuesta", ["「no」", "｢no｣", "´no´", "no？"])
    async def test_un_no_citado_o_interrogado_tampoco_cancela(
        self, respuesta: str, tmp_path: Path
    ) -> None:
        """Correctivo de la frontera de signos: la propuesta, su plazo y su
        reserva quedan EXACTAMENTE igual, y un «no» limpio después sí
        cancela."""
        async with Arnes(tmp_path) as h:
            await dos_recuerdos(h)
            conv, provider = conversacion(h, tmp_path)
            await decir(conv, h, ORDEN)
            antes = await plazos(h)
            r = await decir(conv, h, respuesta)
            assert "no los relaciono" not in r.text and SIN_HACER_NADA in r.text
            assert r.memory_evidence == () and provider.call_count == 0
            assert await estado(h) == (0, 1, 1, 1) and await plazos(h) == antes
            r2 = await decir(conv, h, "no")
            assert "no los relaciono" in r2.text and await estado(h) == (0, 0, 0, 1)


class TestControles:
    async def test_no_inequivoca_tras_caducar_en_la_ventana_no_activa(self, tmp_path: Path) -> None:
        """Vigente al comprobar y caducada al atender: «¿sí?» recibe «caducó»
        (la misma semántica que un «sí» en esa ventana), sin enlace. Pasa
        también sobre el padre: allí el «sí» tomado por bueno caducaba igual."""
        async with Arnes(tmp_path) as h:
            await dos_recuerdos(h)
            conv, provider = conversacion(h, tmp_path)
            await decir(conv, h, ORDEN)
            original = h.enlaces.has_pending

            async def compuerta(sesion: str) -> bool:
                vigente = await original(sesion)
                h.clock.m += timedelta(minutes=11)
                return vigente

            h.enlaces.has_pending = compuerta  # type: ignore[method-assign]
            r = await decir(conv, h, "¿sí?")
            h.enlaces.has_pending = original  # type: ignore[method-assign]
            assert "caducó" in r.text and r.memory_evidence == ()
            assert provider.call_count == 0
            activos, _, reservas, _ = await estado(h)
            assert (activos, reservas) == (0, 0)

    @pytest.mark.parametrize("respuesta", ["sí", "sí, gracias", "Sí.", "claro", "sí, claro"])
    async def test_un_si_completo_sigue_confirmando(self, respuesta: str, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a, b = await dos_recuerdos(h)
            conv, provider = conversacion(h, tmp_path)
            await decir(conv, h, ORDEN)
            r = await decir(conv, h, respuesta)
            assert [e.action_kind for e in r.memory_evidence] == [MemoryActionKind.LINK_SAVED]
            assert "quedaron relacionados" in r.text and provider.call_count == 0
            assert await par_activo(h) == ({a, b}, (1, 1))

    @pytest.mark.parametrize("respuesta", ["no", "cancela", "no, gracias", "No."])
    async def test_un_no_completo_sigue_rechazando_y_liberando(self, respuesta: str, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            await dos_recuerdos(h)
            conv, provider = conversacion(h, tmp_path)
            await decir(conv, h, ORDEN)
            r = await decir(conv, h, respuesta)
            assert "no los relaciono" in r.text and r.memory_evidence == ()
            assert await estado(h) == (0, 0, 0, 1)
            assert (await decir(conv, h, ORDEN)).text.rstrip().endswith(PREGUNTA)
            assert provider.call_count == 0

    async def test_otro_texto_sigue_mostrando_lo_pendiente(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            await dos_recuerdos(h)
            conv, provider = conversacion(h, tmp_path)
            await decir(conv, h, ORDEN)
            r = await decir(conv, h, "¿y qué opinas del clima?")
            assert r.text.startswith("Tengo pendiente la propuesta de relacionar")
            assert SIN_HACER_NADA not in r.text and r.text.rstrip().endswith(PREGUNTA)
            assert provider.call_count == 0 and await estado(h) == (0, 1, 1, 1)

    async def test_no_inequivoca_con_un_extremo_cambiado_reutiliza_la_revalidacion(
        self, tmp_path: Path
    ) -> None:
        """La aclaración pasa por la misma revalidación que volver a mostrar:
        un extremo corregido no se vuelve a ofrecer y la propuesta se retira."""
        async with Arnes(tmp_path) as h:
            _, b = await dos_recuerdos(h)
            conv, provider = conversacion(h, tmp_path)
            await decir(conv, h, ORDEN)
            await h.corregir(b, "mi horario de trabajo es de diez a siete")
            r = await decir(conv, h, "sí, no")
            assert "cambió o ya no existe" in r.text and "diez a siete" not in r.text
            assert r.memory_evidence == () and provider.call_count == 0
            activos, propuestas, reservas, _ = await estado(h)
            assert (activos, propuestas, reservas) == (0, 0, 0)

    async def test_no_inequivoca_con_un_extremo_olvidado_no_activa(self, tmp_path: Path) -> None:
        """Un olvido desde otra superficie retira la propuesta con el
        recuerdo (límite declarado): lo que el usuario diga después va a la
        conversación normal y no crea ningún enlace."""
        async with Arnes(tmp_path) as h:
            _, b = await dos_recuerdos(h)
            conv, provider = conversacion(h, tmp_path)
            await decir(conv, h, ORDEN)
            await h.memorias.forget_by_id(b, session_id="otra-superficie")
            r = await decir(conv, h, "sí mañana")
            assert r.memory_evidence == () and r.llm_called
            assert await contar(h, "SELECT COUNT(*) FROM memory_links") == 0
            activos, propuestas, reservas, _ = await estado(h)
            assert (activos, propuestas, reservas) == (0, 0, 0)

    async def test_un_si_tras_caducar_sigue_siendo_conversacion(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            await dos_recuerdos(h)
            conv, provider = conversacion(h, tmp_path)
            await decir(conv, h, ORDEN)
            h.clock.m += timedelta(minutes=11)
            r = await decir(conv, h, "sí, no")
            assert r.llm_called and provider.call_count == 1 and r.memory_evidence == ()
            activos, _, reservas, _ = await estado(h)
            assert (activos, reservas) == (0, 0)

    async def test_los_recuerdos_conservan_su_interprete(self, tmp_path: Path) -> None:
        """El helper compartido no cambia: un recuerdo se confirma y se rechaza
        como siempre, también con «sí, gracias»."""
        async with Arnes(tmp_path) as h:
            conv, provider = conversacion(h, tmp_path)
            await decir(conv, h, "Recuerda que me gusta el café de olla")
            r = await decir(conv, h, "sí, gracias")
            assert [e.action_kind for e in r.memory_evidence] == [MemoryActionKind.MEMORY_SAVED]
            await decir(conv, h, "Recuerda que los domingos voy al mercado")
            r2 = await decir(conv, h, "no")
            assert r2.memory_evidence == () and "no lo guardo" in r2.text
            assert provider.call_count == 0
            assert await contar(h, "SELECT COUNT(*) FROM memories WHERE status = 'active'") == 1


class TestAceptacion:
    async def test_mejor_no_rechaza_en_esta_ruta(self, tmp_path: Path) -> None:
        """Decisión nueva: en la ruta de enlaces «mejor no» es un no completo
        (antes volvía a mostrar la propuesta; el léxico compartido no cambia)."""
        async with Arnes(tmp_path) as h:
            await dos_recuerdos(h)
            conv, provider = conversacion(h, tmp_path)
            await decir(conv, h, ORDEN)
            r = await decir(conv, h, "mejor no")
            assert "no los relaciono" in r.text and r.memory_evidence == ()
            assert await estado(h) == (0, 0, 0, 1)
            assert (await decir(conv, h, ORDEN)).text.rstrip().endswith(PREGUNTA)
            assert provider.call_count == 0

    async def test_guardalo_pide_aclaracion_en_esta_ruta(self, tmp_path: Path) -> None:
        """Decisión nueva: «guárdalo» habla de guardar un recuerdo, no de
        relacionar dos; con una propuesta de enlace se vuelve a mostrar."""
        async with Arnes(tmp_path) as h:
            await dos_recuerdos(h)
            conv, provider = conversacion(h, tmp_path)
            await decir(conv, h, ORDEN)
            r = await decir(conv, h, "guárdalo")
            assert r.memory_evidence == () and r.text.rstrip().endswith(PREGUNTA)
            assert await estado(h) == (0, 1, 1, 1) and provider.call_count == 0
