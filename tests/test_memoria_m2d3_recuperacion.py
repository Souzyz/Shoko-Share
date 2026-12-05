"""M2-D3 · recuperación histórica de una confirmación, separada de ejecutarla.

Servicios reales, SQLite desechable y datos ficticios.

`TestRegresionEjecucionEnElManejador` reproduce el defecto que encontró
Pixel y **falla en el padre por conducta** (la API que usa ya existe allí):
el manejador «histórico» llamaba a `MemoryService.confirm`, que es una
operación capaz de EJECUTAR, así que con una propuesta nueva viva activaba
esa propuesta y devolvía su evidencia.

El resto es aceptación de la API nueva (`confirm_reference`,
`recover_confirmation`): la recuperación jamás activa, corrige, resella ni
confirma; exige la referencia esperada; cede ante cualquier interacción
nueva; y su evidencia viaja por el canal histórico, decidido por el
resultado real y no por el nombre del manejador.
"""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest

from test_memoria_m2c_aceptacion import DIGEST, Arnes

from asuna.core.memory.capability import MemoryCapability
from asuna.core.memory.models import MemoryActionKind, MemoryClass, ProvenanceKind
from asuna.core.memory.service import MemoryCandidate, MemoryService
from asuna.storage.repos.memories import MemoriesRepo
from asuna.storage.repos.memory_exclusions import MemoryExclusionsRepo
from asuna.storage.repos.memory_selections import MemorySelectionsRepo
from asuna.storage.repos.proposal_reservations import ProposalReservationsRepo

CAFE = "me gusta el cafe de olla"
GIMNASIO = "los martes voy al gimnasio"


def capacidad(h: Arnes) -> MemoryCapability:
    return MemoryCapability(h.memorias, "max", links=h.enlaces)


async def guardar(h: Arnes, contenido: str, sesion: str = "s1") -> str:
    """Propone y confirma un recuerdo: deja ledger vigente en esa sesión."""
    await h.memorias.propose(sesion, MemoryCandidate(
        content=contenido, memory_class=MemoryClass.PREFERENCE,
        provenance_kind=ProvenanceKind.EXPLICIT_REQUEST))
    resultado = await h.memorias.confirm(sesion)
    if resultado.kind == "reinforced_needed":
        resultado = await h.memorias.confirm(sesion)
    assert resultado.evidence is not None
    return resultado.evidence.action_id


async def proponer(h: Arnes, contenido: str, sesion: str = "s1") -> None:
    await h.memorias.propose(sesion, MemoryCandidate(
        content=contenido, memory_class=MemoryClass.PREFERENCE,
        provenance_kind=ProvenanceKind.EXPLICIT_REQUEST))


async def cuenta(h: Arnes, estado: str) -> int:
    fila = await h.db.fetch_one(
        "SELECT COUNT(*) FROM memories WHERE status = ?", (estado,))
    return int(fila[0])


async def ledger(h: Arnes, sesion: str = "s1") -> tuple | None:
    fila = await h.db.fetch_one(
        "SELECT action_kind, action_id, occurred_at, expires_at"
        " FROM memory_confirm_ledger WHERE session_id = ?", (sesion,))
    return None if fila is None else tuple(fila)


# ---------------------------------------------------------------------------
# Regresión: el manejador histórico ejecutaba
# ---------------------------------------------------------------------------


class TestRegresionEjecucionEnElManejador:
    async def test_con_una_propuesta_nueva_el_manejador_no_ejecuta(self, tmp_path: Path) -> None:
        """Intercalación de Pixel: confirmar, comprobar la ventana, crear otra
        propuesta y llamar al manejador histórico. En el padre activa la
        propuesta NUEVA y devuelve su evidencia."""
        async with Arnes(tmp_path) as h:
            cap = capacidad(h)
            primero = await guardar(h, CAFE)
            assert await cap.has_replay("s1") is True
            await proponer(h, GIMNASIO)
            antes = (await cuenta(h, "active"), await cuenta(h, "proposed"), await ledger(h))

            reply = await cap.handle_confirmation_replay("s1")

            # Ni ejecuta la nueva ni recupera la anterior.
            assert (await cuenta(h, "active"), await cuenta(h, "proposed")) == (1, 1)
            assert await ledger(h) == antes[2]
            assert await h.memorias.pending_outcome("s1") is not None
            evidencias = () if reply is None else reply.evidence
            assert all(e.action_id != primero for e in evidencias) or reply is None
            assert not any(e.action_kind is MemoryActionKind.MEMORY_SAVED for e in evidencias)

    async def test_una_propuesta_nueva_apaga_la_ventana(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            cap = capacidad(h)
            await guardar(h, CAFE)
            await proponer(h, GIMNASIO)
            assert await cap.has_replay("s1") is False


# ---------------------------------------------------------------------------
# La recuperación no ejecuta nunca
# ---------------------------------------------------------------------------


class TestRecuperacionNoEjecuta:
    async def test_recupera_la_misma_evidencia_sin_tocar_nada(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            cap = capacidad(h)
            mid = await guardar(h, CAFE)
            antes = await ledger(h)
            h.clock.m += timedelta(minutes=2)
            recuperado = await cap.recover_confirmation("s1")
            assert recuperado is not None
            assert recuperado.evidence.action_kind is MemoryActionKind.MEMORY_SAVED
            assert recuperado.evidence.action_id == mid
            assert await ledger(h) == antes  # ni renueva ni sustituye
            assert (await cuenta(h, "active"), await cuenta(h, "proposed")) == (1, 0)

    async def test_dos_recuperaciones_son_identicas(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            cap = capacidad(h)
            await guardar(h, CAFE)
            a = await cap.recover_confirmation("s1")
            h.clock.m += timedelta(minutes=1)
            b = await cap.recover_confirmation("s1")
            assert a is not None and b is not None and a.evidence == b.evidence

    async def test_fuera_de_la_ventana_no_recupera(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            cap = capacidad(h)
            await guardar(h, CAFE)
            h.clock.m += timedelta(minutes=11)
            assert await cap.recover_confirmation("s1") is None

    async def test_otra_sesion_no_recupera(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            cap = capacidad(h)
            await guardar(h, CAFE)
            assert await cap.recover_confirmation("s2") is None

    async def test_otro_propietario_no_recupera(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            await guardar(h, CAFE)
            ajeno = MemoryService(
                MemoriesRepo(h.db), MemoryExclusionsRepo(h.db),
                ProposalReservationsRepo(h.db), h.crypto, DIGEST, owner_id="otra",
                selections=MemorySelectionsRepo(h.db), clock=h.clock,
                max_proposals_per_hour=100)
            assert await ajeno.recover_confirmation("s1") is None
            assert await ajeno.confirm_reference("s1") is None

    @pytest.mark.parametrize("campo", ["proposal_id", "action_id", "occurred_at"])
    async def test_una_referencia_distinta_no_recupera(self, campo: str, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            cap = capacidad(h)
            await guardar(h, CAFE)
            esperada = await cap.confirm_reference("s1")
            assert esperada is not None
            valor = ("0" * 32) if campo != "occurred_at" else esperada.occurred_at + timedelta(1)
            falsa = esperada.model_copy(update={campo: valor})
            assert await cap.recover_confirmation("s1", expected=falsa) is None
            assert await cap.recover_confirmation("s1", expected=esperada) is not None

    async def test_si_el_registro_cambia_entre_leer_y_recuperar(self, tmp_path: Path) -> None:
        """La referencia se toma en el despacho y se comprueba en el manejador:
        si otra confirmación la sustituyó, no recupera la anterior ni entrega
        la nueva."""
        async with Arnes(tmp_path) as h:
            cap = capacidad(h)
            await guardar(h, CAFE)
            esperada = await cap.confirm_reference("s1")
            await guardar(h, GIMNASIO)  # upsert: sustituye la fila
            assert await cap.recover_confirmation("s1", expected=esperada) is None

    async def test_con_algo_pendiente_no_recupera(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            cap = capacidad(h)
            await guardar(h, CAFE)
            esperada = await cap.confirm_reference("s1")
            await proponer(h, GIMNASIO)
            assert await cap.recover_confirmation("s1", expected=esperada) is None
            assert await cap.recover_confirmation("s1") is None


class TestGuardasDefensivas:
    """Guardas cuyo fallo no se alcanza por la API pública porque la
    invalidación central lo impide antes. Se prueban directamente para que la
    defensa en profundidad no quede sin cubrir."""

    async def test_un_confirm_que_reproduce_usa_el_canal_historico(
        self, tmp_path: Path
    ) -> None:
        """`MemoryService.confirm` todavía puede devolver la evidencia del
        ledger si la propuesta se consume entre mirar lo pendiente y
        confirmar. El canal lo decide el RESULTADO (`replayed`), no el
        manejador: esa evidencia sale por el histórico."""
        async with Arnes(tmp_path) as h:
            cap = capacidad(h)
            mid = await guardar(h, CAFE)
            reply = await cap._confirm("s1")   # noqa: SLF001 - guarda interna
            assert reply.evidence == ()
            assert [e.action_id for e in reply.historical_evidence] == [mid]

    async def test_con_una_propuesta_viva_y_ventana_sembrada(self, tmp_path: Path) -> None:
        """Aunque alguien deje una ventana abierta con una propuesta viva
        —hoy imposible por la invalidación—, la recuperación cede: una
        interacción nueva tiene prioridad."""
        async with Arnes(tmp_path) as h:
            cap = capacidad(h)
            mid = await guardar(h, CAFE)
            await proponer(h, GIMNASIO)        # esto borra la ventana
            await h.db.execute(
                "INSERT INTO memory_confirm_ledger (owner_id, session_id, proposal_id,"
                " action_kind, action_id, occurred_at, expires_at)"
                " VALUES ('max', 's1', ?, 'memory_saved', ?, ?, ?)",
                (mid, mid, "2026-07-22T16:00:00+00:00", "2026-07-22T16:10:00+00:00"))
            assert await ledger(h) is not None   # ventana sembrada a mano
            assert await cap.recover_confirmation("s1") is None
            assert await cap.confirm_reference("s1") is None

    async def test_el_perdedor_exige_su_propia_propuesta(self, tmp_path: Path) -> None:
        """Al perder una carrera solo se recuerda el registro de LA propuesta
        que ese turno intentó activar: uno de otra operación no puede
        enmascarar un resultado distinto."""
        async with Arnes(tmp_path) as h:
            cap = capacidad(h)
            a = await h.recuerdo("me gusta estudiar por las mananas")
            b = await h.recuerdo("mi horario de trabajo es de nueve a seis")
            await h.enlaces.propose("s1", a, b)
            confirmada = await h.enlaces.confirm("s1")
            assert confirmada.evidence is not None
            propia = confirmada.link_id
            assert await cap.handle_link_confirmation_replay(
                "s1", attempted_proposal_id=propia) is not None
            assert await cap.handle_link_confirmation_replay(
                "s1", attempted_proposal_id="0" * 32) is None
