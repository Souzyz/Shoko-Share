"""M2-E f · el silencio alcanza a las respuestas en vuelo.

Aceptación de funcionalidad nueva. El objeto de silencio es **uno por
proceso** (inyectable solo aquí), y la misma puerta protege la comprobación
tardía, la creación de la sugerencia y el establecimiento del silencio: por
eso un rechazo que se consuma mientras el proveedor respondía no puede
colarse entre la comprobación y la propuesta.

La puerta nunca se sostiene durante la inferencia; es un único candado que no
anida con ningún otro.
"""

from __future__ import annotations

import asyncio
import uuid
from pathlib import Path

import pytest

from test_memoria_m2c_aceptacion import Arnes
from test_memoria_m2d_conversacion import conversacion, decir, estado
from test_memoria_m2e_sugerencia import PREGUNTA, par, respuesta, sugerir

from asuna.core.memory.capability import MemoryCapability
from asuna.core.memory.silencio import SILENCIO_DEL_PROCESO, SilencioDeSugerencias


class TestElObjetoEsDelProceso:
    def test_hay_una_instancia_compartida(self) -> None:
        from asuna.core.memory import silencio as modulo

        assert isinstance(modulo.SILENCIO_DEL_PROCESO, SilencioDeSugerencias)

    async def test_dos_capacidades_construidas_de_verdad_comparten_estado(
        self, tmp_path: Path
    ) -> None:
        """CAMBIO DECLARADO (correctivo de M2-E). Antes esto creaba dos
        objetos con `__new__` y les ASIGNABA a mano el mismo singleton, así
        que comprobaba la asignación de la prueba, no los constructores. Ahora
        se construyen de verdad, sin inyectar nada, y el efecto se observa por
        la entrada pública. La composición productiva (`build_memory_stack`)
        se comprueba en `test_memoria_m2e_correctivo.py`."""
        async with Arnes(tmp_path) as h:
            uno = MemoryCapability(h.memorias, "max", links=h.enlaces)
            otro = MemoryCapability(h.memorias, "max", links=h.enlaces)
            sesion = "s-" + uuid.uuid4().hex   # no contamina otras pruebas
            assert uno.sugerencias_silenciadas(sesion) is False
            assert otro.sugerencias_silenciadas(sesion) is False
            await SILENCIO_DEL_PROCESO.silenciar("max", sesion)
            assert uno.sugerencias_silenciadas(sesion) is True
            assert otro.sugerencias_silenciadas(sesion) is True


class TestRechazoYSilencio:
    async def test_rechazar_una_sugerencia_silencia_la_sesion(
        self, tmp_path: Path
    ) -> None:
        async with Arnes(tmp_path) as h:
            a, b = await par(h)
            silencio = SilencioDeSugerencias()
            conv, provider = conversacion(
                h, tmp_path, sugerir_enlaces=True, silencio=silencio,
                guion=[respuesta("Suena duro.", sugerir(a, b)),
                       respuesta("Vale.", sugerir(a, b))])
            await decir(conv, h, PREGUNTA)
            await decir(conv, h, "no")
            assert silencio.silenciada("max", "s1")

            r = await decir(conv, h, PREGUNTA)
            assert r.text == "Vale."          # ni una sugerencia más
            assert (await estado(h))[1] == 0
            declaradas = tuple(
                t.name for t in provider.captured_requests[-1].tools_declared)
            assert "suggest_link" not in declaradas

    async def test_rechazar_un_enlace_pedido_no_silencia(self, tmp_path: Path) -> None:
        """La procedencia sale del sobre autenticado de la propuesta borrada."""
        async with Arnes(tmp_path) as h:
            a, b = await par(h)
            silencio = SilencioDeSugerencias()
            conv, _ = conversacion(
                h, tmp_path, sugerir_enlaces=True, silencio=silencio,
                guion=[respuesta("Vale.")])
            await h.enlaces.propose("s1", a, b)   # petición explícita
            r = await decir(conv, h, "no")
            assert "no los relaciono" in r.text
            assert silencio.silenciada("max", "s1") is False

    async def test_las_ordenes_explicitas_siguen_funcionando(
        self, tmp_path: Path
    ) -> None:
        async with Arnes(tmp_path) as h:
            a, b = await par(h)
            silencio = SilencioDeSugerencias()
            await silencio.silenciar("max", "s1")
            conv, _ = conversacion(
                h, tmp_path, sugerir_enlaces=True, silencio=silencio,
                guion=[respuesta("Vale.")])
            r = await decir(
                conv, h, "Relaciona lo de cambie de turno con lo de concentrarme")
            assert "¿Los relaciono?" in r.text
            assert (await estado(h))[1] == 1

    async def test_otra_sesion_y_otro_propietario_no_se_ven_afectados(
        self, tmp_path: Path
    ) -> None:
        async with Arnes(tmp_path) as h:
            silencio = SilencioDeSugerencias()
            await silencio.silenciar("max", "s1")
            assert silencio.silenciada("max", "s2") is False
            assert silencio.silenciada("otra", "s1") is False


class TestRespuestaEnVuelo:
    async def test_un_rechazo_durante_la_inferencia_detiene_la_sugerencia(
        self, tmp_path: Path
    ) -> None:
        """Alcance ACOTADO: silencia con la entrada directa del silencio, así
        que demuestra la COMPROBACIÓN TARDÍA, no el rechazo entero. El rechazo
        real en vuelo —por su ruta conversacional, desde otro servicio del
        mismo proceso— está en `test_memoria_m2e_correctivo.py`
        (`TestEntradasRealesDelSilencio`)."""
        async with Arnes(tmp_path) as h:
            a, b = await par(h)
            silencio = SilencioDeSugerencias()
            conv, _ = conversacion(
                h, tmp_path, sugerir_enlaces=True, silencio=silencio,
                guion=[respuesta("Suena duro.", sugerir(a, b))])
            original = conv._gateway.complete
            hecho = {"n": 0}

            async def responder(*args: object, **kw: object):  # noqa: ANN202
                r = await original(*args, **kw)
                if not hecho["n"]:
                    hecho["n"] += 1
                    await silencio.silenciar("max", "s1")   # rechazo en otro turno
                return r

            conv._gateway.complete = responder
            try:
                r = await decir(conv, h, PREGUNTA)
            finally:
                conv._gateway.complete = original
            assert hecho["n"] == 1
            assert r.text == "Suena duro."
            assert (await estado(h))[1] == 0   # ni propuesta ni evento

    async def test_la_puerta_no_se_sostiene_durante_la_inferencia(
        self, tmp_path: Path
    ) -> None:
        """Mientras el proveedor responde, otro turno puede tomar la puerta:
        si se sostuviera, esto se quedaría colgado."""
        async with Arnes(tmp_path) as h:
            a, b = await par(h)
            silencio = SilencioDeSugerencias()
            conv, _ = conversacion(
                h, tmp_path, sugerir_enlaces=True, silencio=silencio,
                guion=[respuesta("Suena duro.", sugerir(a, b))])
            original = conv._gateway.complete

            async def responder(*args: object, **kw: object):  # noqa: ANN202
                r = await original(*args, **kw)
                async with asyncio.timeout(2):
                    async with silencio.puerta("max", "s1"):
                        pass          # la puerta está libre durante la inferencia
                return r

            conv._gateway.complete = responder
            try:
                await decir(conv, h, PREGUNTA)
            finally:
                conv._gateway.complete = original
            assert (await estado(h))[1] == 1   # y la sugerencia sí se propuso


class TestRechazoQuePierde:
    async def test_si_la_propuesta_fue_sustituida_no_se_atribuye_el_rechazo(
        self, tmp_path: Path
    ) -> None:
        """Si entre leer y borrar la fila desaparece, no se atribuye el
        rechazo a la que se leyó antes ni se silencia nada."""
        async with Arnes(tmp_path) as h:
            a, b = await par(h)
            silencio = SilencioDeSugerencias()
            await h.enlaces.propose(
                "s1", a, b,
                provenance=__import__(
                    "asuna.core.memory.models", fromlist=["ProvenanceKind"]
                ).ProvenanceKind.LLM_SUGGESTED)
            original = h.enlaces._links.delete_proposal

            async def perder(*args: object, **kw: object) -> bool:
                return False

            h.enlaces._links.delete_proposal = perder
            try:
                rechazada, procedencia = await h.enlaces.reject_detallado("s1")
            finally:
                h.enlaces._links.delete_proposal = original
            assert rechazada is False and procedencia is None
            assert silencio.silenciada("max", "s1") is False

    async def test_una_carga_que_no_abre_no_afirma_procedencia(
        self, tmp_path: Path
    ) -> None:
        async with Arnes(tmp_path) as h:
            a, b = await par(h)
            out = await h.enlaces.propose("s1", a, b)
            await h.db.execute(
                "UPDATE memory_links SET payload_ciphertext = ? WHERE id = ?",
                (b"carga que no abre", out.link_id))
            rechazada, procedencia = await h.enlaces.reject_detallado("s1")
            assert rechazada is True and procedencia is None


class TestCancelacion:
    async def test_cancelar_antes_de_reservar_no_deja_nada(
        self, tmp_path: Path
    ) -> None:
        """Cancelación de la tarea, distinta del «no» del usuario. Alcance
        ACOTADO: cancela en el PROVEEDOR, antes de crear nada. La cancelación
        durante el RECHAZO —con la transacción ya confirmada— está en
        `test_memoria_m2e_correctivo.py`
        (`TestCancelacionTrasElBorradoConfirmado`)."""
        async with Arnes(tmp_path) as h:
            a, b = await par(h)
            silencio = SilencioDeSugerencias()
            conv, _ = conversacion(
                h, tmp_path, sugerir_enlaces=True, silencio=silencio,
                guion=[respuesta("Suena duro.", sugerir(a, b))])
            original = conv._gateway.complete

            async def responder(*args: object, **kw: object):  # noqa: ANN202
                await original(*args, **kw)
                raise asyncio.CancelledError

            conv._gateway.complete = responder
            try:
                with pytest.raises(asyncio.CancelledError):
                    await decir(conv, h, PREGUNTA)
            finally:
                conv._gateway.complete = original
            assert await estado(h) == (0, 0, 0, 0)
            assert silencio.silenciada("max", "s1") is False


class TestRechazoQueNoBorra:
    async def test_si_el_borrado_pierde_se_dice_y_no_se_silencia(
        self, tmp_path: Path
    ) -> None:
        """La propuesta existía al mirar lo pendiente pero desapareció antes
        de borrarla: no se responde «va, no los relaciono» y no se silencia
        nada. Es el reverso conversacional del rechazo que pierde."""
        async with Arnes(tmp_path) as h:
            a, b = await par(h)
            silencio = SilencioDeSugerencias()
            conv, _ = conversacion(
                h, tmp_path, sugerir_enlaces=True, silencio=silencio,
                guion=[respuesta("Vale.")])
            await h.enlaces.propose(
                "s1", a, b,
                provenance=__import__(
                    "asuna.core.memory.models", fromlist=["ProvenanceKind"]
                ).ProvenanceKind.LLM_SUGGESTED)
            original = h.enlaces._links.delete_proposal

            async def perder(*args: object, **kw: object) -> bool:
                return False

            h.enlaces._links.delete_proposal = perder
            try:
                r = await decir(conv, h, "no")
            finally:
                h.enlaces._links.delete_proposal = original
            assert r.text == "No hay ninguna propuesta pendiente."
            assert silencio.silenciada("max", "s1") is False
