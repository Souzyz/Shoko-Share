"""M2-E correctivo · las reproducciones de Pixel sobre `d918f74`.

Cada prueba de reproducción FALLA por conducta en el árbol entregado y pasa
con el correctivo; los controles pasan en los dos. Servicios reales, SQLite
desechable, datos ficticios y proveedor con guion.

Nada de esto mide si el 4B elige relaciones pertinentes: mide seguridad del
producto.
"""

# Source contract: the preference must actually be stated by the user.
# Drinking coffee once does not support inventing a lasting preference.
from __future__ import annotations

import asyncio
import sqlite3
import threading
import uuid
from pathlib import Path

import pytest

from test_memoria_m2c_aceptacion import Arnes, tras
from test_memoria_m2d_conversacion import (
    conversacion,
    contar,
    decir,
    estado,
    referencia,
)
from test_memoria_m2e_lote import eventos, memoria, propuestas
from test_memoria_m2e_sugerencia import PREGUNTA, par, respuesta, sugerir

from asuna.core.memory.models import ProvenanceKind
from asuna.core.memory.silencio import SilencioDeSugerencias
from asuna.llm.models import ToolCallRequest
from asuna.storage.db import Database

# ---------------------------------------------------------------------------
# 1 · la revisión del recuerdo RELACIONADO
# ---------------------------------------------------------------------------

CONSULTA = "hoy volvi a escuchar jazz toda la tarde"
A = "me gusta el jazz del sabado"
B = "la tienda de discos de la esquina"
C = "el club de jazz cierra en agosto"


async def trio(h: Arnes) -> tuple[str, str, str, str]:
    """A y C se recuperan DIRECTAMENTE por «jazz»; B no lleva esa palabra y
    solo entra en la petición por el enlace A↔B que ya existe."""
    a = await h.recuerdo(A, minutos=3)
    b = await h.recuerdo(B, minutos=2)
    c = await h.recuerdo(C, minutos=1)
    return a, b, c, await h.enlace(a, b)


async def eventos_de(h: Arnes, sesion: str = "s1") -> int:
    return await contar(
        h, "SELECT COUNT(*) FROM proposal_shown_events WHERE session_id = ?",
        (sesion,))


async def otro_enlace(h: Arnes, conocido: str):  # noqa: ANN201
    """La carga sellada del único enlace activo que no es el conocido."""
    fila = await h.db.fetch_one(
        "SELECT id, owner_id, status, endpoint_low, endpoint_high,"
        " payload_ciphertext FROM memory_links"
        " WHERE status = 'active' AND id != ?", (conocido,))
    return h.enlaces.open_payload(fila)


class TestRevisionDelRelacionado:
    """`RelatedMemory` heredaba `row_version` sin rellenarlo: quedaba `None`,
    el relacionado no entraba en la lista blanca del turno y no podía ser
    extremo de una sugerencia aunque fuese válido y estable."""

    async def test_un_relacionado_estable_puede_proponerse(
        self, tmp_path: Path
    ) -> None:
        async with Arnes(tmp_path) as h:
            a, b, c, _ab = await trio(h)
            conv, provider = conversacion(
                h, tmp_path, sugerir_enlaces=True,
                guion=[respuesta("Ya veo.", sugerir(b, c))])
            r = await decir(conv, h, CONSULTA)

            # B y C están de verdad en la petición, B como relacionado de A.
            bloque = referencia(provider)
            assert f"id={b} via=relacionado_con:{a}" in bloque
            assert f"id={c} clase=" in bloque
            # Y el par B↔C, que todavía no existe, se propone.
            assert "Se me ocurre que estos dos podrían ir juntos" in r.text
            assert f"• «{B}»" in r.text and f"• «{C}»" in r.text
            assert (await estado(h))[:2] == (1, 1)   # A↔B activo, B↔C propuesto

    async def test_la_revision_es_la_leida_no_un_valor_por_defecto(
        self, tmp_path: Path
    ) -> None:
        """B está en su revisión 2 cuando entra como relacionado: el enlace
        sella esa, no un 1 inventado."""
        async with Arnes(tmp_path) as h:
            a = await h.recuerdo(A, minutos=3)
            b = await h.recuerdo(B, minutos=2)
            c = await h.recuerdo(C, minutos=1)
            await h.corregir(b, "la tienda de discos de la esquina abre temprano")
            assert await h.version(b) == 2
            ab = await h.enlace(a, b)        # sella la revisión vigente de B

            conv, _ = conversacion(
                h, tmp_path, sugerir_enlaces=True,
                guion=[respuesta("Ya veo.", sugerir(b, c))])
            r = await decir(conv, h, CONSULTA)
            assert "Se me ocurre que estos dos podrían ir juntos" in r.text

            await decir(conv, h, "sí")
            carga = await otro_enlace(h, ab)
            assert {carga.a_id: carga.a_version, carga.b_id: carga.b_version} == {
                b: 2, c: 1}

    @pytest.mark.parametrize("cambio", ["correccion", "olvido", "sensibilidad"])
    async def test_un_relacionado_cambiado_no_deja_propuesta_ni_evento(
        self, tmp_path: Path, cambio: str
    ) -> None:
        """El cambio ocurre DESPUÉS de componer la petición y antes de
        resolver la sugerencia: se descarta en silencio, sin recapturar la
        versión nueva ni buscar el extremo de otro modo."""
        async with Arnes(tmp_path) as h:
            _a, b, c, _ab = await trio(h)
            conv, _ = conversacion(
                h, tmp_path, sugerir_enlaces=True,
                guion=[respuesta("Ya veo.", sugerir(b, c))])

            async def cambiar() -> None:
                if cambio == "correccion":
                    await h.corregir(b, "la tienda de discos ya no esta")
                elif cambio == "olvido":
                    await h.memorias.forget_by_id(b)
                else:
                    await h.db.execute(
                        "UPDATE memories SET sensitivity = 'private' WHERE id = ?",
                        (b,))

            tras(conv._gateway, "complete", cambiar)   # noqa: SLF001
            r = await decir(conv, h, CONSULTA)

            assert r.text == "Ya veo."
            assert "Se me ocurre" not in r.text
            assert (await estado(h))[1] == 0
            assert await eventos_de(h) == 0

    async def test_control_dos_directos_siguen_proponiendose(
        self, tmp_path: Path
    ) -> None:
        """Control heredado: con los dos extremos directos nada cambia."""
        async with Arnes(tmp_path) as h:
            a, _b, c, _ab = await trio(h)
            conv, _ = conversacion(
                h, tmp_path, sugerir_enlaces=True,
                guion=[respuesta("Ya veo.", sugerir(a, c))])
            r = await decir(conv, h, CONSULTA)
            assert "Se me ocurre que estos dos podrían ir juntos" in r.text
            assert (await estado(h))[1] == 1


# ---------------------------------------------------------------------------
# 2 · cancelación después del rechazo YA confirmado en SQLite
# ---------------------------------------------------------------------------


class Compuerta:
    """Retiene el resultado del trabajo REAL de la base justo DESPUÉS de que
    su transacción confirmó, para que la cancelación caiga exactamente en la
    frontera donde el efecto ya ocurrió y el llamador aún no lo sabe."""

    def __init__(self, h: Arnes, metodo: str = "delete_proposal") -> None:
        self._h = h
        self._repo = h.enlaces._links          # noqa: SLF001
        self._metodo = metodo
        self.confirmado = threading.Event()
        self.soltar = threading.Event()
        self._armada = False
        self._run = h.db.run
        self._original = getattr(self._repo, metodo)

    def __enter__(self) -> "Compuerta":
        async def run_vigilado(fn):  # noqa: ANN001, ANN202
            def envuelto(conn):  # noqa: ANN001, ANN202
                resultado = fn(conn)      # transacción real: COMMIT hecho
                if self._armada:
                    self._armada = False
                    self.confirmado.set()
                    self.soltar.wait(5)   # el hilo retiene el resultado
                return resultado

            return await self._run(envuelto)

        async def armar(*args: object, **kwargs: object):  # noqa: ANN202
            self._armada = True
            try:
                return await self._original(*args, **kwargs)
            finally:
                self._armada = False

        self._h.db.run = run_vigilado
        setattr(self._repo, self._metodo, armar)
        return self

    def __exit__(self, *exc: object) -> None:
        self.soltar.set()
        self._h.db.run = self._run
        setattr(self._repo, self._metodo, self._original)

    async def esperar_commit(self) -> None:
        await asyncio.to_thread(self.confirmado.wait, 5)
        assert self.confirmado.is_set(), "la transacción del borrado no confirmó"


async def sugerencia_pendiente(h: Arnes, conv, silencio) -> None:  # noqa: ANN001
    """Un turno real deja una propuesta de enlace SUGERIDA por el modelo."""
    r = await decir(conv, h, PREGUNTA)
    assert "Se me ocurre que estos dos podrían ir juntos" in r.text
    assert (await estado(h))[1] == 1
    assert silencio.silenciada("max", "s1") is False


def vivas() -> int:
    return len([t for t in asyncio.all_tasks() if not t.done()])


class TestCancelacionTrasElBorradoConfirmado:
    """El borrado confirma en SQLite y la cancelación llega antes de que el
    resultado vuelva al llamador: el silencio se perdía y el turno siguiente
    volvía a proponer."""

    async def test_el_silencio_no_se_pierde_y_la_cancelacion_se_conserva(
        self, tmp_path: Path
    ) -> None:
        async with Arnes(tmp_path) as h:
            a, b = await par(h)
            silencio = SilencioDeSugerencias()
            conv, _ = conversacion(
                h, tmp_path, sugerir_enlaces=True, silencio=silencio,
                guion=[respuesta("Suena duro.", sugerir(a, b)),
                       respuesta("Vale.", sugerir(a, b))])
            await sugerencia_pendiente(h, conv, silencio)
            antes = vivas()

            with Compuerta(h) as compuerta:
                tarea = asyncio.ensure_future(decir(conv, h, "no"))
                await compuerta.esperar_commit()
                tarea.cancel()                 # el efecto YA está consumado
                # NO se suelta el hilo todavía: mientras el trabajo sigue en
                # vuelo, el turno tiene que seguir vivo. Si aquí terminase, la
                # cancelación se habría entregado dejando el trabajo por
                # detrás, que es justo lo que no vale.
                for _ in range(50):
                    await asyncio.sleep(0)
                assert not tarea.done(), "soltó la cancelación y abandonó el trabajo"
                compuerta.soltar.set()
                with pytest.raises(asyncio.CancelledError):
                    await tarea

            # El borrado se consumó de verdad…
            assert (await estado(h))[1] == 0
            # …así que el silencio tiene que quedar registrado.
            assert silencio.silenciada("max", "s1") is True
            # Sin tareas huérfanas y con la puerta libre.
            assert vivas() == antes
            async with asyncio.timeout(2):
                async with silencio.puerta("max", "s1") as permitido:
                    assert permitido is False

    async def test_el_turno_siguiente_ya_no_propone(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a, b = await par(h)
            silencio = SilencioDeSugerencias()
            conv, provider = conversacion(
                h, tmp_path, sugerir_enlaces=True, silencio=silencio,
                guion=[respuesta("Suena duro.", sugerir(a, b)),
                       respuesta("Vale.", sugerir(a, b))])
            await sugerencia_pendiente(h, conv, silencio)

            with Compuerta(h) as compuerta:
                tarea = asyncio.ensure_future(decir(conv, h, "no"))
                await compuerta.esperar_commit()
                tarea.cancel()
                compuerta.soltar.set()
                with pytest.raises(asyncio.CancelledError):
                    await tarea

            r = await decir(conv, h, PREGUNTA)
            assert r.text == "Vale."
            assert (await estado(h))[1] == 0
            declaradas = tuple(
                t.name for t in provider.captured_requests[-1].tools_declared)
            assert "suggest_link" not in declaradas

    async def test_control_cancelar_antes_del_efecto_no_borra_ni_silencia(
        self, tmp_path: Path
    ) -> None:
        """La otra frontera, que sigue siendo cancelable: la LECTURA previa.
        Si la cancelación llega antes de despachar la transacción no hay
        efecto que registrar y no se silencia nada. (Una vez despachada, el
        llamador ya no la abandona; esa espera la acota la propia transacción
        de SQLite con su `busy_timeout`.)"""
        async with Arnes(tmp_path) as h:
            a, b = await par(h)
            silencio = SilencioDeSugerencias()
            conv, _ = conversacion(
                h, tmp_path, sugerir_enlaces=True, silencio=silencio,
                guion=[respuesta("Suena duro.", sugerir(a, b))])
            await sugerencia_pendiente(h, conv, silencio)

            repo = h.enlaces._links            # noqa: SLF001
            original = repo.find_proposal_by_session
            entro = asyncio.Event()
            nunca = asyncio.Event()

            async def antes_del_efecto(*args: object, **kw: object):  # noqa: ANN202
                entro.set()
                await nunca.wait()             # aquí cae la cancelación
                return await original(*args, **kw)

            repo.find_proposal_by_session = antes_del_efecto
            try:
                tarea = asyncio.ensure_future(decir(conv, h, "no"))
                await asyncio.wait_for(entro.wait(), 5)
                tarea.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await tarea
            finally:
                repo.find_proposal_by_session = original

            assert (await estado(h))[1] == 1   # la propuesta sigue viva
            assert silencio.silenciada("max", "s1") is False
            async with asyncio.timeout(2):
                async with silencio.puerta("max", "s1") as permitido:
                    assert permitido is True

    async def test_control_un_error_de_la_base_no_se_oculta(
        self, tmp_path: Path
    ) -> None:
        """Un fallo no se convierte en «rechazado»: sale de la capacidad y la
        puerta queda libre. (Que la conversación lo degrade después a una
        respuesta local segura es su frontera de siempre, no de M2-E.)"""
        async with Arnes(tmp_path) as h:
            a, b = await par(h)
            silencio = SilencioDeSugerencias()
            conv, _ = conversacion(
                h, tmp_path, sugerir_enlaces=True, silencio=silencio,
                guion=[respuesta("Suena duro.", sugerir(a, b))])
            await sugerencia_pendiente(h, conv, silencio)

            repo = h.enlaces._links            # noqa: SLF001
            original = repo.delete_proposal

            async def romper(*args: object, **kw: object) -> bool:
                raise sqlite3.OperationalError("disco lleno")

            repo.delete_proposal = romper
            try:
                with pytest.raises(sqlite3.OperationalError):
                    await conv._memories.handle_followup("s1", "no")  # noqa: SLF001
            finally:
                repo.delete_proposal = original
            assert silencio.silenciada("max", "s1") is False
            assert (await estado(h))[1] == 1
            async with asyncio.timeout(2):
                async with silencio.puerta("max", "s1"):
                    pass

    async def test_control_la_cancelacion_gana_pero_el_fallo_no_se_oculta(
        self, tmp_path: Path
    ) -> None:
        """Si el trabajo inabandonable falla Y ya había cancelación, sale la
        `CancelledError` (lo que pidió el llamador y lo que salía antes), con
        el fallo encadenado como causa: no se sustituye ni se esconde."""
        async with Arnes(tmp_path) as h:
            a, b = await par(h)
            silencio = SilencioDeSugerencias()
            conv, _ = conversacion(
                h, tmp_path, sugerir_enlaces=True, silencio=silencio,
                guion=[respuesta("Suena duro.", sugerir(a, b))])
            await sugerencia_pendiente(h, conv, silencio)

            repo = h.enlaces._links            # noqa: SLF001
            original = repo.delete_proposal
            entro = asyncio.Event()
            ya_cancelado = asyncio.Event()

            async def fallar_tarde(*args: object, **kw: object) -> bool:
                entro.set()
                await ya_cancelado.wait()      # el fallo llega DESPUÉS
                raise sqlite3.OperationalError("disco lleno")

            repo.delete_proposal = fallar_tarde
            try:
                tarea = asyncio.ensure_future(decir(conv, h, "no"))
                await asyncio.wait_for(entro.wait(), 5)
                tarea.cancel()
                ya_cancelado.set()
                with pytest.raises(asyncio.CancelledError) as capturada:
                    await tarea
            finally:
                repo.delete_proposal = original
            assert isinstance(capturada.value.__cause__, sqlite3.OperationalError)
            assert silencio.silenciada("max", "s1") is False
            async with asyncio.timeout(2):
                async with silencio.puerta("max", "s1"):
                    pass

    async def test_control_un_recuerdo_activado_nunca_queda_sin_revision(
        self, tmp_path: Path
    ) -> None:
        """`RetrievedMemory` exige `row_version >= 1` y la DDL admite 0: la
        activación hace +1, así que un recuerdo ACTIVO siempre trae revisión.
        Vale para los directos y ahora también para los relacionados."""
        async with Arnes(tmp_path) as h:
            conv, _ = conversacion(
                h, tmp_path, guion=[respuesta("Claro.", memoria())])
            await decir(conv, h, "me gusta el cafe de olla")
            await decir(conv, h, "sí")
            fila = await h.db.fetch_one(
                "SELECT status, row_version FROM memories")
            assert fila["status"] == "active" and fila["row_version"] >= 1

    async def test_control_el_rechazo_que_pierde_la_carrera_de_verdad(
        self, tmp_path: Path
    ) -> None:
        """Sin fingir el resultado con un booleano: otra conexión real borra
        la fila entre leerla y borrarla."""
        async with Arnes(tmp_path) as h:
            a, b = await par(h)
            silencio = SilencioDeSugerencias()
            conv, _ = conversacion(
                h, tmp_path, sugerir_enlaces=True, silencio=silencio,
                guion=[respuesta("Suena duro.", sugerir(a, b))])
            await sugerencia_pendiente(h, conv, silencio)

            otra = Database(h.path)
            try:
                async def borrar_por_fuera() -> None:
                    await otra.execute(
                        "DELETE FROM memory_links WHERE status = 'proposed'")

                tras(h.enlaces._links,             # noqa: SLF001
                     "find_proposal_by_session", borrar_por_fuera)
                r = await decir(conv, h, "no")
            finally:
                await otra.close()

            assert r.text == "No hay ninguna propuesta pendiente."
            assert silencio.silenciada("max", "s1") is False


# ---------------------------------------------------------------------------
# 3 · `clase` de `suggest_memory` tiene que ser válida para el esquema
# ---------------------------------------------------------------------------


class TestClaseDeSuggestMemory:
    """Endurecimiento **aprobado**: la regla es «argumentos válidos», no solo
    «content válido». En el padre 42, `null`, `true` e «inventada» creaban
    propuesta y evento."""

    @pytest.mark.parametrize(
        "valor", [42, None, True, "inventada", "", ["preference"], "commitment"])
    async def test_una_clase_invalida_descarta_el_lote_entero(
        self, tmp_path: Path, valor: object
    ) -> None:
        """«commitment» existe en `MemoryClass` pero NO en el vocabulario que
        esta herramienta declara: fuera del vocabulario declarado, fuera."""
        async with Arnes(tmp_path) as h:
            conv, _ = conversacion(
                h, tmp_path,
                guion=[respuesta("Claro.", memoria(clase=valor))])
            r = await decir(conv, h, "me gusta el cafe de olla")
            assert r.text == "Claro."          # el texto normal se conserva
            assert await propuestas(h) == 0
            assert await eventos(h) == 0
            assert await contar(
                h, "SELECT COUNT(*) FROM proposal_reservations") == 0

    @pytest.mark.parametrize(
        "valor", ["preference", "person", "routine", "practical_fact"])
    async def test_las_clases_legitimas_se_conservan(
        self, tmp_path: Path, valor: str
    ) -> None:
        async with Arnes(tmp_path) as h:
            conv, _ = conversacion(
                h, tmp_path,
                guion=[respuesta("Claro.", memoria(clase=valor))])
            await decir(conv, h, "me gusta el cafe de olla")
            assert await propuestas(h) == 1
            fila = await h.db.fetch_one(
                "SELECT class FROM memories WHERE status = 'proposed'")
            assert fila[0] == valor

    async def test_sin_clase_la_sugerencia_sigue_valiendo(
        self, tmp_path: Path
    ) -> None:
        async with Arnes(tmp_path) as h:
            conv, _ = conversacion(
                h, tmp_path, guion=[respuesta("Claro.", memoria())])
            r = await decir(conv, h, "me gusta el cafe de olla")
            assert "¿quieres que recuerde esto?" in r.text
            assert await propuestas(h) == 1

    def test_el_vocabulario_es_el_canonico_y_no_una_segunda_lista(self) -> None:
        from asuna.core.memory.capability import (
            SUGGESTABLE_CLASSES,
            SUGGEST_MEMORY_TOOL,
        )
        from asuna.core.memory.models import MemoryClass

        assert all(isinstance(c, MemoryClass) for c in SUGGESTABLE_CLASSES)
        assert set(SUGGESTABLE_CLASSES) <= set(MemoryClass)
        # El esquema declarado se DERIVA de él: no hay dos listas que puedan
        # divergir.
        assert (
            SUGGEST_MEMORY_TOOL.params_schema["properties"]["clase"]["enum"]
            == [c.value for c in SUGGESTABLE_CLASSES]
        )

    def test_los_esquemas_declaran_lo_que_la_validacion_exige(self) -> None:
        """La validación descarta el lote por un campo de más; el esquema lo
        dice."""
        from asuna.core.memory.capability import (
            SUGGEST_LINK_TOOL,
            SUGGEST_MEMORY_TOOL,
        )

        for herramienta in (SUGGEST_MEMORY_TOOL, SUGGEST_LINK_TOOL):
            assert herramienta.params_schema["additionalProperties"] is False


# ---------------------------------------------------------------------------
# 4 · las representaciones de los datos nuevos
# ---------------------------------------------------------------------------

MARCA = "MARCADOR-PRIVADO-XYZ"


class TestRepresentaciones:
    """Exposición por `repr()`/`str()` de los tipos que M2-E introdujo. No se
    demostró fuga a logs: no hay ningún logger que reciba estos objetos."""

    def test_la_sugerencia_no_publica_el_contenido_ni_los_ids(self) -> None:
        from asuna.core.conversation import _Sugerencia

        recuerdo = _Sugerencia("suggest_memory", memoria=(MARCA, "preference"))
        enlace = _Sugerencia("suggest_link", enlace=(MARCA + "A", MARCA + "B"))
        for objeto in (recuerdo, enlace):
            assert MARCA not in repr(objeto)
            assert MARCA not in str(objeto)
            assert MARCA not in f"{objeto}"
        # La representación sigue sirviendo para diagnosticar: dice el tipo de
        # operación, no sus datos.
        assert "suggest_memory" in repr(recuerdo)
        assert "suggest_link" in repr(enlace)

    def test_la_sugerencia_validada_de_verdad_tampoco(self) -> None:
        """No es solo el constructor: el objeto que produce el resolutor de
        lotes con una salida real del proveedor."""
        from asuna.core.conversation import ConversationService

        respuesta_del_modelo = respuesta(
            "Claro.",
            ToolCallRequest(
                tool_name="suggest_memory",
                params={"content": MARCA, "clase": "preference"}))
        sugerencia = ConversationService._resolve_tool_batch(   # noqa: SLF001
            respuesta_del_modelo, ("suggest_memory",))
        assert sugerencia is not None
        assert MARCA not in repr(sugerencia)

    def test_las_selecciones_no_publican_revisiones_ni_el_bloque(self) -> None:
        from asuna.core.context_assembler import MemorySelection, ReferenceSelection

        recuerdos = MemorySelection(
            text=f"<recuerdos>{MARCA}</recuerdos>", included_ids=(MARCA + "1",),
            related_ids=(MARCA + "1",), revisions=((MARCA + "1", 7),))
        referencia_ = ReferenceSelection(
            text=f"<datos_de_referencia>{MARCA}</datos_de_referencia>",
            summary_included=True, working_ids=(), working_valid_total=0,
            memory_ids=(MARCA + "1",), related_memory_ids=(),
            revisions=((MARCA + "1", 7),))
        for objeto in (recuerdos, referencia_):
            assert MARCA not in repr(objeto)
            assert MARCA not in str(objeto)
        # Diagnóstico útil sin datos: cuántos entraron.
        assert "1" in repr(recuerdos)

    async def test_el_recorrido_de_registro_no_imprime_los_valores(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Un turno completo con sugerencia fallida: el registro no lleva ni
        el contenido sugerido ni las revisiones."""
        import logging

        async with Arnes(tmp_path) as h:
            a, b = await par(h)
            conv, _ = conversacion(
                h, tmp_path, sugerir_enlaces=True,
                guion=[respuesta("Ya.", sugerir(a, b))])
            with caplog.at_level(logging.DEBUG):
                await decir(conv, h, PREGUNTA)
            registro = "\n".join(r.getMessage() for r in caplog.records)
            assert "_Sugerencia(" not in registro
            assert "MemorySelection(" not in registro
            assert "ReferenceSelection(" not in registro
            assert "revisions=" not in registro


# ---------------------------------------------------------------------------
# 5 · controles que recorren las entradas reales
# ---------------------------------------------------------------------------


class TestEntradasRealesDelSilencio:
    """Sustituye tres sobreafirmaciones: silenciar a mano no es rechazar,
    asignar el singleton a mano no es compartirlo, y cancelar en el proveedor
    no es cancelar durante el rechazo (eso está en la sección 2)."""

    @pytest.mark.parametrize("procedencia, silenciada, propuestas_al_final", [
        (ProvenanceKind.LLM_SUGGESTED, True, 0),
        (ProvenanceKind.EXPLICIT_REQUEST, False, 1),
    ])
    async def test_un_rechazo_REAL_en_vuelo_detiene_solo_lo_sugerido(
        self, tmp_path: Path, procedencia: ProvenanceKind,
        silenciada: bool, propuestas_al_final: int,
    ) -> None:
        """El rechazo ocurre por su ENTRADA PÚBLICA, en otro servicio del
        mismo proceso, mientras el primero espera al proveedor. Rechazar algo
        que el usuario pidió no silencia: entonces la sugerencia sí se crea, y esa es
        la diferencia que hace el control."""
        async with Arnes(tmp_path) as h:
            a, b = await par(h)
            silencio = SilencioDeSugerencias()
            conv, _ = conversacion(
                h, tmp_path, sugerir_enlaces=True, silencio=silencio,
                guion=[respuesta("Suena duro.", sugerir(a, b))])
            otro, _ = conversacion(
                h, tmp_path, sugerir_enlaces=True, silencio=silencio,
                guion=[respuesta("No hace falta.")])
            visto: dict[str, str] = {}

            async def rechazar_de_verdad() -> None:
                # La propuesta nace mientras el proveedor responde; el rechazo
                # va por la ruta conversacional real, no por `silenciar`.
                await h.enlaces.propose("s1", a, b, provenance=procedencia)
                r = await decir(otro, h, "no")
                visto["texto"] = r.text

            tras(conv._gateway, "complete", rechazar_de_verdad)  # noqa: SLF001
            r = await decir(conv, h, PREGUNTA)

            assert "no los relaciono" in visto["texto"]
            assert silencio.silenciada("max", "s1") is silenciada
            assert (await estado(h))[1] == propuestas_al_final
            if silenciada:
                assert r.text == "Suena duro."     # la sugerencia no se coló
            else:
                assert "Se me ocurre que estos dos podrían ir juntos" in r.text

    async def test_dos_capacidades_construidas_de_verdad_comparten_el_silencio(
        self, tmp_path: Path
    ) -> None:
        """Sin asignar el singleton a mano: dos composiciones productivas."""
        from asuna.app import build_memory_stack
        from asuna.config.settings import AsunaSettings
        from asuna.core.memory.silencio import SILENCIO_DEL_PROCESO
        from asuna.security.secrets import generate_master_key
        from asuna.storage.migrations_runner import apply_migrations

        settings = AsunaSettings(**{  # type: ignore[arg-type]
            "_env_file": None, "master_key": generate_master_key(),
            "paths": {"data_dir": tmp_path / "data", "persona_dir": tmp_path},
        })
        db = Database(settings.paths.db_file)
        try:
            await apply_migrations(db)
            uno = build_memory_stack(settings, db)
            otro = build_memory_stack(settings, db)
            assert uno is not None and otro is not None
            sesion = "s-" + uuid.uuid4().hex     # sin tocar otras pruebas
            # Por la entrada pública, no por el atributo.
            assert uno.capability.sugerencias_silenciadas(sesion) is False
            assert otro.capability.sugerencias_silenciadas(sesion) is False
            await SILENCIO_DEL_PROCESO.silenciar(
                settings.identity.owner_id, sesion)
            assert uno.capability.sugerencias_silenciadas(sesion) is True
            assert otro.capability.sugerencias_silenciadas(sesion) is True
        finally:
            await db.close()

    def test_la_composicion_productiva_no_inyecta_su_propio_silencio(
        self,
    ) -> None:
        """Si alguien pasara un objeto por instancia, la garantía anterior
        dejaría de valer sin que ninguna prueba lo notase."""
        import inspect

        from asuna.app import build_memory_stack

        fuente = inspect.getsource(build_memory_stack)
        assert "MemoryCapability(" in fuente
        assert "silencio" not in fuente
