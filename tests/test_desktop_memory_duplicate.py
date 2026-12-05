"""Duplicado al confirmar desde Desktop: resultado tipado de extremo a extremo.

Desde `d33b2d4` el núcleo consume la propuesta duplicada y libera la reserva,
pero `confirm_ref` lanzaba `DuplicateMemoryError`. La fachada no lo traducía
ni avisaba del cambio de propuesta; la Conversación conservaba la tarjeta con
«No pude procesar la confirmación» y la vista Memoria, «Ahora no puedo hacer
cambios en tu memoria», aunque la propuesta ya no existía.

Ahora: `ConfirmResult(kind="duplicate")` → `CommandStatus.DUPLICATE` +
`PROPOSAL_PENDING_CHANGED` → tarjeta retirada y aviso específico, sin afirmar
guardado/corrección y sin contenido. Todo con servicio, base y fachada reales.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

from asuna.config.settings import BudgetSettings
from asuna.core.memory.service import MemoryService
from asuna.core.session import SessionService
from asuna.interfaces.desktop.controllers.conversation import ConversationController
from asuna.interfaces.desktop.controllers.memory import MemoryController, MemoryState
from asuna.interfaces.presentation.events import EventKind
from asuna.interfaces.presentation.facade import MEMORY_UI_SESSION, PresentationFacade
from asuna.interfaces.presentation.results import CommandStatus
from asuna.core.memory.models import Sensitivity
from asuna.llm.budget import BudgetService
from asuna.security.crypto import FieldCrypto
from asuna.security.keyed_digest import KeyedDigest
from asuna.storage.repos.memories import MemoriesRepo
from asuna.storage.repos.memory_exclusions import MemoryExclusionsRepo
from asuna.storage.repos.proposal_reservations import ProposalReservationsRepo
from asuna.storage.repos.session_state import SessionStateRepo
from asuna.storage.repos.usage_costs import UsageCostsRepo
from test_desktop_conversation_controller import FakeView as ConvView, Tracker, drain
from test_desktop_memory_controller import FakeClock, FakeView as MemView, fake_delay
from test_memory_service import KEY, NOW, Clock, candidate, make_db
from test_memory_versioned_correction import make_active

AVISO_CHAT = "Ya tenía un recuerdo igual; no guardé ni cambié nada."
AVISO_MEMORIA = "Ya tienes otro recuerdo igual; este no cambió."
PRIVADO = "café sin azúcar"


class Harness:
    def __init__(self, tmp_path: Path) -> None:
        self.tmp_path = tmp_path

    async def __aenter__(self) -> "Harness":
        self.db = await make_db(self.tmp_path)
        self.clock = Clock(NOW)
        # Cupo holgado: el reintento no debe tropezar con el rate-limit.
        self.svc = MemoryService(
            MemoriesRepo(self.db), MemoryExclusionsRepo(self.db),
            ProposalReservationsRepo(self.db), FieldCrypto(KEY), KeyedDigest(KEY),
            owner_id="max", max_proposals_per_hour=20, clock=self.clock,
        )
        self.facade = PresentationFacade(
            provider_name="fake", conversation=None,
            session=SessionService(SessionStateRepo(self.db)),
            budget=BudgetService(
                UsageCostsRepo(self.db), BudgetSettings(), "America/Mexico_City",
                clock=self.clock,
            ),
            memory_service=self.svc, timezone_name="America/Mexico_City",
            clock=self.clock,
        )
        self.events: list[tuple[EventKind, object]] = []
        for kind in (EventKind.PROPOSAL_PENDING_CHANGED, EventKind.MEMORY_CHANGED):
            self.facade.events.subscribe(
                kind, lambda payload, kind=kind: self.events.append((kind, payload)))
        return self

    async def __aexit__(self, *exc) -> None:  # noqa: ANN002
        await self.db.close()

    async def reservations(self, session_id: str) -> int:
        row = await self.db.fetch_one(
            "SELECT COUNT(*) AS n FROM proposal_reservations WHERE session_id = ?",
            (session_id,))
        return row["n"]

    async def active(self) -> list:
        return await MemoriesRepo(self.db).list_active("max")


# ---------------------------------------------------------------------------
# Fachada real
# ---------------------------------------------------------------------------


class TestFacade:
    async def test_creacion_duplicada_entre_sesiones(self, tmp_path: Path) -> None:
        async with Harness(tmp_path) as h:
            await h.svc.propose("s1", candidate())
            await h.svc.propose("s2", candidate())
            card = await h.facade.get_pending_confirmation("s1")
            assert (await h.facade.confirm_pending_action(
                (await h.facade.get_pending_confirmation("s2")).ref)).status is CommandStatus.OK
            h.events.clear()
            result = await h.facade.confirm_pending_action(card.ref)
            assert result.status is CommandStatus.DUPLICATE
            assert result.tarjeta is None
            assert h.events == [(EventKind.PROPOSAL_PENDING_CHANGED, "s1")]
            assert await h.facade.get_pending_confirmation("s1") is None
            assert await h.reservations("s1") == 0
            assert len(await h.active()) == 1
            # Repetir el clic sobre la tarjeta vieja ya no toca nada.
            assert (await h.facade.confirm_pending_action(card.ref)).status is CommandStatus.STALE

    async def test_correccion_hacia_otro_recuerdo(self, tmp_path: Path) -> None:
        async with Harness(tmp_path) as h:
            await make_active(h.svc, h.db, PRIVADO, Sensitivity.EVERYDAY)
            b = await make_active(h.svc, h.db, "té verde por la tarde", Sensitivity.EVERYDAY)
            before = await MemoriesRepo(h.db).get("max", b)
            await h.svc.propose_correction("s1", b, PRIVADO)
            card = await h.facade.get_pending_confirmation("s1")
            result = await h.facade.confirm_pending_action(card.ref)
            assert result.status is CommandStatus.DUPLICATE
            assert (EventKind.PROPOSAL_PENDING_CHANGED, "s1") in h.events
            assert (EventKind.MEMORY_CHANGED, None) not in h.events
            after = await MemoriesRepo(h.db).get("max", b)
            assert (after.row_version, after.content_ciphertext) == (
                before.row_version, before.content_ciphertext)
            assert await h.reservations("s1") == 0
            assert len(await h.active()) == 2


# ---------------------------------------------------------------------------
# Controlador de Conversación sobre la fachada real
# ---------------------------------------------------------------------------


async def _chat(h: Harness):
    tracker = Tracker()
    view = ConvView()
    ctrl = ConversationController(h.facade, view, tracker.spawn)
    ctrl.start()
    await drain(tracker)
    return ctrl, view, tracker, view.last.session_activa


async def _show_card(h: Harness, tracker, view, session_id: str) -> None:  # noqa: ANN001
    h.facade.events.emit(EventKind.PROPOSAL_PENDING_CHANGED, session_id)
    await drain(tracker)
    assert view.last.confirmacion is not None


class TestConversationController:
    async def test_creacion_duplicada_retira_tarjeta_y_permite_reintentar(
        self, tmp_path: Path
    ) -> None:
        async with Harness(tmp_path) as h:
            ctrl, view, tracker, active = await _chat(h)
            try:
                await h.svc.propose(active, candidate())
                await h.svc.propose("otra", candidate())
                await h.svc.confirm("otra")
                await _show_card(h, tracker, view, active)

                ctrl.confirm()
                await drain(tracker)
                snap = view.last
                assert snap.confirmacion is None
                assert snap.aviso == AVISO_CHAT
                assert PRIVADO not in repr(snap) and PRIVADO not in (snap.aviso or "")
                assert not snap.confirmando
                assert await h.reservations(active) == 0
                assert len(await h.active()) == 1

                # Reintento: la sesión admite otra propuesta y se confirma.
                await h.svc.propose(active, candidate("pan integral"))
                await _show_card(h, tracker, view, active)
                ctrl.confirm()
                await drain(tracker)
                assert view.last.confirmacion is None
                assert view.last.aviso is None
                assert len(await h.active()) == 2
            finally:
                await ctrl.aclose()

    async def test_correccion_duplicada_conserva_el_recuerdo(self, tmp_path: Path) -> None:
        async with Harness(tmp_path) as h:
            ctrl, view, tracker, active = await _chat(h)
            try:
                await make_active(h.svc, h.db, PRIVADO, Sensitivity.EVERYDAY)
                b = await make_active(h.svc, h.db, "té verde por la tarde", Sensitivity.EVERYDAY)
                before = await MemoriesRepo(h.db).get("max", b)
                await h.svc.propose_correction(active, b, PRIVADO)
                await _show_card(h, tracker, view, active)

                ctrl.confirm()
                await drain(tracker)
                assert view.last.confirmacion is None
                assert view.last.aviso == AVISO_CHAT
                after = await MemoriesRepo(h.db).get("max", b)
                assert after.content_ciphertext == before.content_ciphertext
                assert await h.reservations(active) == 0

                # Reintento con otro texto: ahora sí corrige.
                await h.svc.propose_correction(active, b, "té negro por la tarde")
                await _show_card(h, tracker, view, active)
                ctrl.confirm()
                await drain(tracker)
                assert view.last.confirmacion is None
                assert (await MemoriesRepo(h.db).get("max", b)).row_version == before.row_version + 1
            finally:
                await ctrl.aclose()


async def _boom(*_args, **_kwargs):  # noqa: ANN002, ANN003, ANN202
    raise RuntimeError("lectura fallida")


class _ConfirmSpy:
    """Envuelve `confirm_pending_action` de la fachada REAL: cuenta las
    mutaciones y permite intercalar algo justo después del commit."""

    def __init__(self, facade: PresentationFacade, after=None) -> None:  # noqa: ANN001
        self.calls = 0
        self._real = facade.confirm_pending_action
        self._after = after
        facade.confirm_pending_action = self

    async def __call__(self, ref):  # noqa: ANN001, ANN204
        self.calls += 1
        result = await self._real(ref)
        if self._after is not None:
            await self._after()
        return result


async def _duplicate_card(h: Harness, active: str, kind: str) -> str | None:
    """Deja en `active` una propuesta que resultará duplicada al confirmar.
    Devuelve el id del recuerdo corregido (o None en creación)."""
    if kind == "creacion":
        await h.svc.propose(active, candidate())
        await h.svc.propose("otra", candidate())
        await h.svc.confirm("otra")
        return None
    await make_active(h.svc, h.db, PRIVADO, Sensitivity.EVERYDAY)
    b = await make_active(h.svc, h.db, "té verde por la tarde", Sensitivity.EVERYDAY)
    await h.svc.propose_correction(active, b, PRIVADO)
    return b


class TestConversationReadFailures:
    """El refresco posterior puede fallar (historial o tarjeta). La tarjeta
    consumida se retira igualmente, sin repetir la mutación, sin afirmar un
    guardado y sin pisar una propuesta nueva ni otra sesión."""

    async def test_tarjeta_retirada_aunque_falle_la_lectura(
        self, tmp_path: Path, kind: str, fallo: str | None,
    ) -> None:
        async with Harness(tmp_path) as h:
            ctrl, view, tracker, active = await _chat(h)
            try:
                b = await _duplicate_card(h, active, kind)
                before = None if b is None else await MemoriesRepo(h.db).get("max", b)
                activos = len(await h.active())
                await _show_card(h, tracker, view, active)
                spy = _ConfirmSpy(h.facade)
                if fallo is not None:
                    setattr(h.facade, fallo, _boom)

                ctrl.confirm()
                await drain(tracker)
                snap = view.last
                assert snap.confirmacion is None
                assert snap.aviso == AVISO_CHAT
                assert not snap.confirmando
                assert spy.calls == 1
                assert await h.reservations(active) == 0
                assert len(await h.active()) == activos
                if before is not None:
                    after = await MemoriesRepo(h.db).get("max", b)
                    assert after.content_ciphertext == before.content_ciphertext
                # Un segundo «Sí» ya no tiene tarjeta: no repite la mutación.
                ctrl.confirm()
                await drain(tracker)
                assert spy.calls == 1

                # Reintento con la lectura ya sana.
                if fallo is not None:
                    delattr(h.facade, fallo)
                await h.svc.propose(active, candidate("pan integral"))
                await _show_card(h, tracker, view, active)
                ctrl.confirm()
                await drain(tracker)
                assert spy.calls == 2
                assert view.last.confirmacion is None and view.last.aviso is None
                assert len(await h.active()) == activos + 1
            finally:
                await ctrl.aclose()

    async def test_no_borra_una_propuesta_nueva_concurrente(self, tmp_path: Path) -> None:
        """Entre el commit y el refresco llega otra propuesta a la sesión (su
        evento se ignora mientras se confirma). Aunque falle el historial, la
        tarjeta nueva se muestra y es la que confirma el siguiente «Sí»."""
        async with Harness(tmp_path) as h:
            ctrl, view, tracker, active = await _chat(h)
            try:
                await _duplicate_card(h, active, "creacion")
                await _show_card(h, tracker, view, active)
                consumida = ctrl._pending_ref.action_id  # noqa: SLF001

                async def nueva() -> None:
                    await h.svc.propose(active, candidate("pan integral"))
                    h.facade.events.emit(EventKind.PROPOSAL_PENDING_CHANGED, active)

                spy = _ConfirmSpy(h.facade, after=nueva)
                h.facade.get_thread = _boom
                ctrl.confirm()
                await drain(tracker)
                assert view.last.confirmacion is not None
                assert ctrl._pending_ref.action_id != consumida  # noqa: SLF001
                assert view.last.aviso == AVISO_CHAT
                del h.facade.get_thread
                ctrl.confirm()
                await drain(tracker)
                assert spy.calls == 2
                assert len(await h.active()) == 2
            finally:
                await ctrl.aclose()

    async def test_cambio_de_sesion_durante_la_confirmacion(self, tmp_path: Path) -> None:
        """Si el usuario cambia de sesión mientras se confirma, el desenlace tardío no
        toca la tarjeta ni el aviso de la sesión nueva."""
        async with Harness(tmp_path) as h:
            ctrl, view, tracker, active = await _chat(h)
            try:
                await _duplicate_card(h, active, "creacion")
                await h.svc.propose("B", candidate("pan integral"))
                await _show_card(h, tracker, view, active)
                propia_b = (await h.facade.get_pending_confirmation("B")).ref

                async def cambiar() -> None:
                    ctrl.select_session("B")

                _ConfirmSpy(h.facade, after=cambiar)
                h.facade.get_thread = _boom_only(active, h.facade.get_thread)
                ctrl.confirm()
                await drain(tracker)
                assert view.last.session_activa == "B"
                assert ctrl._pending_ref == propia_b  # noqa: SLF001
                assert view.last.aviso != AVISO_CHAT
                assert await h.reservations("B") == 1
            finally:
                await ctrl.aclose()


def _boom_only(session_id: str, real):  # noqa: ANN001, ANN202
    async def get_thread(sid):  # noqa: ANN001, ANN202
        if sid == session_id:
            raise RuntimeError("lectura fallida")
        return await real(sid)
    return get_thread


def pytest_generate_tests(metafunc):  # noqa: ANN001, ANN201
    if metafunc.function.__name__ == "test_tarjeta_retirada_aunque_falle_la_lectura":
        metafunc.parametrize("kind", ["creacion", "correccion"])
        metafunc.parametrize(
            "fallo", [None, "get_thread", "get_pending_confirmation"],
            ids=["sin_fallo", "falla_historial", "falla_tarjeta"])


# ---------------------------------------------------------------------------
# Vista Memoria sobre la fachada real
# ---------------------------------------------------------------------------


async def _until(tracker: Tracker, view: MemView, pred, what: str,
                 timeout: float = 10.0) -> None:
    """Espera a que `pred(view.last)` se cumpla, despertando cuando termina
    alguna tarea de la vista (carga, revelado, propuesta, confirmación). Sin
    esperas fijas: el vigilante de la concesión nunca termina, así que no se
    espera a «todas»; si el estado no llega en `timeout`, falla con el último
    snapshot (repr sin contenido)."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        if view.snapshots and pred(view.last):
            return
        remaining = deadline - loop.time()
        if remaining <= 0:
            last = view.last if view.snapshots else None
            raise AssertionError(f"No se alcanzó «{what}»: {last!r}")
        pending = [t for t in tracker.tasks if not t.done()]
        if pending:
            await asyncio.wait(pending, timeout=remaining,
                               return_when=asyncio.FIRST_COMPLETED)
        else:
            await asyncio.sleep(0)


def _idle(snap) -> bool:  # noqa: ANN001
    return not snap.ocupado and not snap.cargando


class TestMemoryController:
    async def test_correccion_duplicada_desde_la_vista(self, tmp_path: Path) -> None:
        async with Harness(tmp_path) as h:
            await make_active(h.svc, h.db, PRIVADO, Sensitivity.EVERYDAY)
            b = await make_active(h.svc, h.db, "té verde por la tarde", Sensitivity.EVERYDAY)
            before = await MemoriesRepo(h.db).get("max", b)
            view = MemView()
            tracker = Tracker()
            ctrl = MemoryController(
                h.facade, view, tracker.spawn, monotonic=FakeClock(), delay=fake_delay)
            try:
                ctrl.start()
                ctrl.on_shown()
                await _until(tracker, view, lambda v: _idle(v) and v.grupos,
                             "inventario cargado")
                ctrl.reveal(b)
                await _until(tracker, view, lambda v: _idle(v) and v.detalle is not None,
                             "recuerdo revelado")
                assert ctrl.state is MemoryState.REVEALED
                ctrl.begin_correction()
                ctrl.submit_preview(PRIVADO)
                await _until(tracker, view, lambda v: _idle(v) and v.confirmacion is not None,
                             "tarjeta de corrección")

                ctrl.confirm()
                await _until(tracker, view, lambda v: _idle(v) and v.confirmacion is None,
                             "confirmación resuelta")
                snap = view.last
                assert snap.detalle is None and snap.editor is None
                assert snap.aviso == AVISO_MEMORIA
                assert PRIVADO not in (snap.aviso or "")
                assert ctrl.state is MemoryState.READY
                after = await MemoriesRepo(h.db).get("max", b)
                assert after.content_ciphertext == before.content_ciphertext
                assert await h.reservations(MEMORY_UI_SESSION) == 0
                assert len(await h.active()) == 2

                # Reintento: otra corrección del mismo recuerdo se aplica.
                ctrl.reveal(b)
                await _until(tracker, view, lambda v: _idle(v) and v.detalle is not None,
                             "recuerdo revelado otra vez")
                ctrl.begin_correction()
                ctrl.submit_preview("té negro por la tarde")
                await _until(tracker, view, lambda v: _idle(v) and v.confirmacion is not None,
                             "segunda tarjeta")
                ctrl.confirm()
                await _until(tracker, view, lambda v: _idle(v) and v.confirmacion is None,
                             "corrección aplicada")
                assert view.last.aviso == "Hecho, lo corregí."
                assert (await MemoriesRepo(h.db).get("max", b)).row_version == before.row_version + 1
            finally:
                await ctrl.aclose()
