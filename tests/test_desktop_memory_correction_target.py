"""Confirmar desde Desktop una corrección cuyo recuerdo original cambió o
desapareció antes de confirmar. Servicio, SQLite y fachada reales.

Estado previo (d0284a8), comprobado con estas pruebas:

- El núcleo ya era correcto: `apply_correction` no sobrescribe un recuerdo
  con otra versión ni revive uno olvidado; consume la propuesta y libera su
  reserva en la misma transacción. Se conserva como control.
- Defecto 1: `confirm_ref` dejaba escapar `MemoryConflictError` /
  `MemoryNotFoundError` a través de `confirm_pending_action`. Sin resultado
  tipado ni `PROPOSAL_PENDING_CHANGED`: la Conversación conservaba la tarjeta
  consumida con «No pude procesar la confirmación.» y la vista Memoria, con
  «Ahora no puedo hacer cambios en tu memoria.» y el recuerdo aún expuesto.
- Defecto 2: olvidar desde la vista Memoria borra por cascada la propuesta
  de corrección de otra sesión, pero la fachada solo emitía `MEMORY_CHANGED`;
  la tarjeta de la Conversación (que solo escucha `PROPOSAL_PENDING_CHANGED`)
  seguía visible y su «Sí» desaparecía en silencio, igual que un éxito.

- Defecto 3: si el olvido llega después del «Sí» pero antes de que
  `MemoryService._pending` lea la propuesta, `confirm_ref` devuelve STALE
  (nada mutó). La Conversación retiraba la tarjeta sin aviso con refresco
  sano, y con el historial caído mostraba «Hecho, pero no pude actualizar la
  vista.», que afirma algo que no ocurrió. STALE no permite saber la causa:
  el aviso es neutral.
- Defecto 4: el mismo STALE en la vista Memoria caía en la rama genérica,
  que termina la concesión con la referencia vieja todavía fijada; la
  compensación cancela POR SESIÓN y borraba una propuesta nueva de
  `memoria-ui` creada antes de entregar el resultado (reserva 1 → 0). El
  aviso, además, atribuía la causa («Ese recuerdo cambió»).

Las carreras entre la lectura de la propuesta (`confirm_ref`) y la
transacción (`apply_correction`) se provocan con una compuerta que ejecuta
la operación competidora REAL antes de la transacción real.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from asuna.core.memory.models import (
    MemoryConflictError, MemoryNotFoundError, NoPendingProposalError, Sensitivity,
)
from asuna.interfaces.desktop.controllers.memory import MemoryController, MemoryState
from asuna.interfaces.presentation.events import EventKind
from asuna.interfaces.presentation.facade import MEMORY_UI_SESSION
from asuna.interfaces.presentation.refs import CandidateRef
from asuna.interfaces.presentation.results import CommandStatus
from asuna.storage.repos.memories import MemoriesRepo
from test_desktop_conversation_controller import Tracker, drain
from test_desktop_memory_controller import FakeClock, FakeView as MemView, fake_delay
from test_desktop_memory_duplicate import (
    Harness, _boom, _boom_only, _chat, _ConfirmSpy, _idle, _show_card, _until,
)
from test_memory_service import candidate
from test_memory_versioned_correction import make_active

AVISO_CHAT_CAMBIO = "Ese recuerdo cambió antes de confirmar; no lo sobrescribí."
AVISO_CHAT_OLVIDO = "Ese recuerdo ya no está; no cambié nada."
AVISO_CHAT_NO_VIGENTE = "Esa confirmación ya no estaba vigente; no cambié nada."
AVISO_MEMORIA_CAMBIO = "Ese recuerdo cambió; ábrelo otra vez para corregirlo."
AVISO_MEMORIA_NO_VIGENTE = "Esa confirmación ya no estaba vigente; no cambié nada."
AVISO_MEMORIA_OLVIDO = "Ese recuerdo ya no está; actualicé el inventario."
ORIGINAL = "té verde por la tarde"
MIO = "té negro por la tarde"
AJENO = "té rojo por la tarde"
PRIVADOS = (ORIGINAL, MIO, AJENO)


def _sin_contenido(snap) -> None:  # noqa: ANN001
    texto = repr(snap) + (snap.aviso or "")
    for privado in PRIVADOS:
        assert privado not in texto


async def _row(h: Harness, memory_id: str):  # noqa: ANN202
    return await MemoriesRepo(h.db).get("max", memory_id)


async def _ref(h: Harness, memory_id: str) -> CandidateRef:
    row = await _row(h, memory_id)
    return CandidateRef(
        memory_id=memory_id, row_version=row.row_version,
        sensitivity=row.sensitivity, category=row.category_general)


async def _competidora(h: Harness, memory_id: str) -> None:
    """Otra superficie (sesión «otra») corrige el mismo recuerdo y confirma."""
    await h.svc.propose_correction("otra", memory_id, AJENO)
    await h.svc.confirm("otra")


async def _olvido(h: Harness, memory_id: str) -> None:
    """Olvido REAL desde la vista Memoria (fachada), con la versión vigente."""
    assert await h.facade.forget_memory(await _ref(h, memory_id)) is CommandStatus.OK


def _compuerta(h: Harness, accion) -> None:  # noqa: ANN001
    """Entre la lectura de la propuesta y la transacción de corrección se
    ejecuta `accion` (una sola vez); luego corre la transacción real."""
    repo = h.svc._memories  # noqa: SLF001
    real = repo.apply_correction

    async def gated(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        repo.apply_correction = real
        await accion()
        return await real(*args, **kwargs)

    repo.apply_correction = gated


# ---------------------------------------------------------------------------
# Núcleo real: controles (correctos antes y después)
# ---------------------------------------------------------------------------


class TestNucleo:
    async def test_ruta_conversacional_conserva_sus_errores(
        self, tmp_path: Path
    ) -> None:
        """El «sí» escrito (`confirm`) sigue lanzando los errores de dominio
        que la capacidad traduce; el recuerdo queda como lo dejó el otro."""
        async with Harness(tmp_path) as h:
            b = await make_active(h.svc, h.db, ORIGINAL, Sensitivity.EVERYDAY)
            await h.svc.propose_correction("s1", b, MIO)
            await _competidora(h, b)
            with pytest.raises(MemoryConflictError, match="no lo sobrescribí"):
                await h.svc.confirm("s1")
            assert (await h.svc.view_if_version(b, 1)).content == AJENO
            assert await h.reservations("s1") == 0

            await h.svc.propose_correction("s1", b, MIO)
            await h.svc.forget(b, 1)
            with pytest.raises(NoPendingProposalError):
                await h.svc.confirm("s1")

            c = await make_active(h.svc, h.db, "pan integral", Sensitivity.EVERYDAY)
            await h.svc.propose_correction("s1", c, "pan de centeno")
            _compuerta(h, lambda: h.svc.forget(c, 0))
            with pytest.raises(MemoryNotFoundError, match="ya no existe"):
                await h.svc.confirm("s1")
            assert await h.active() == []
            assert await h.reservations("s1") == 0

    async def test_olvido_con_version_vieja_no_informa_sesiones(
        self, tmp_path: Path
    ) -> None:
        async with Harness(tmp_path) as h:
            b = await make_active(h.svc, h.db, ORIGINAL, Sensitivity.EVERYDAY)
            await h.svc.propose_correction("s1", b, MIO)
            released: list[str] = []
            assert not await MemoriesRepo(h.db).forget_one(
                "max", b, "cotidiano", h.clock(), expected_version=7,
                released_sessions=released)
            assert released == []
            assert await h.reservations("s1") == 1
            assert await h.facade.get_pending_confirmation("s1") is not None


# ---------------------------------------------------------------------------
# Fachada real
# ---------------------------------------------------------------------------


class TestFacade:
    async def test_control_sin_conflicto(self, tmp_path: Path) -> None:
        async with Harness(tmp_path) as h:
            b = await make_active(h.svc, h.db, ORIGINAL, Sensitivity.EVERYDAY)
            await h.svc.propose_correction("s1", b, MIO)
            card = await h.facade.get_pending_confirmation("s1")
            h.events.clear()
            result = await h.facade.confirm_pending_action(card.ref)
            assert result.status is CommandStatus.OK
            assert h.events == [
                (EventKind.MEMORY_CHANGED, None),
                (EventKind.PROPOSAL_PENDING_CHANGED, "s1"),
            ]
            assert (await _row(h, b)).row_version == 1
            assert await h.reservations("s1") == 0

    async def test_correccion_competidora_antes_de_confirmar(
        self, tmp_path: Path
    ) -> None:
        async with Harness(tmp_path) as h:
            b = await make_active(h.svc, h.db, ORIGINAL, Sensitivity.EVERYDAY)
            await h.svc.propose_correction("s1", b, MIO)
            # Otra sesión con su propia propuesta, ajena a este recuerdo.
            c = await make_active(h.svc, h.db, "pan integral", Sensitivity.EVERYDAY)
            await h.svc.propose_correction("s2", c, "pan de centeno")
            card = await h.facade.get_pending_confirmation("s1")
            await _competidora(h, b)
            ganadora = await _row(h, b)
            h.events.clear()

            result = await h.facade.confirm_pending_action(card.ref)
            assert result.status is CommandStatus.OBSOLETE
            assert result.tarjeta is None
            assert h.events == [(EventKind.PROPOSAL_PENDING_CHANGED, "s1")]
            after = await _row(h, b)
            assert (after.row_version, after.content_ciphertext) == (
                ganadora.row_version, ganadora.content_ciphertext)
            assert await h.facade.get_pending_confirmation("s1") is None
            assert await h.reservations("s1") == 0
            assert await h.reservations("s2") == 1
            assert await h.facade.get_pending_confirmation("s2") is not None
            # El clic repetido sobre la tarjeta vieja ya no toca nada.
            assert (await h.facade.confirm_pending_action(card.ref)).status is CommandStatus.STALE
            # Reintento válido sobre la versión vigente.
            await h.svc.propose_correction("s1", b, MIO)
            nueva = await h.facade.get_pending_confirmation("s1")
            assert (await h.facade.confirm_pending_action(nueva.ref)).status is CommandStatus.OK
            assert (await _row(h, b)).row_version == ganadora.row_version + 1

    async def test_carrera_correccion_entre_lectura_y_transaccion(
        self, tmp_path: Path
    ) -> None:
        async with Harness(tmp_path) as h:
            b = await make_active(h.svc, h.db, ORIGINAL, Sensitivity.EVERYDAY)
            await h.svc.propose_correction("s1", b, MIO)
            card = await h.facade.get_pending_confirmation("s1")
            _compuerta(h, lambda: _competidora(h, b))
            h.events.clear()

            result = await h.facade.confirm_pending_action(card.ref)
            assert result.status is CommandStatus.OBSOLETE
            assert h.events == [(EventKind.PROPOSAL_PENDING_CHANGED, "s1")]
            after = await _row(h, b)
            assert after.row_version == 1  # solo la competidora
            assert await h.svc.view_if_version(b, 1) is not None
            assert (await h.svc.view_if_version(b, 1)).content == AJENO
            assert await h.reservations("s1") == 0

    async def test_carrera_olvido_entre_lectura_y_transaccion(
        self, tmp_path: Path
    ) -> None:
        async with Harness(tmp_path) as h:
            b = await make_active(h.svc, h.db, ORIGINAL, Sensitivity.EVERYDAY)
            await h.svc.propose_correction("s1", b, MIO)
            card = await h.facade.get_pending_confirmation("s1")
            _compuerta(h, lambda: h.svc.forget(b, 0))
            h.events.clear()

            result = await h.facade.confirm_pending_action(card.ref)
            assert result.status is CommandStatus.GONE
            assert h.events == [(EventKind.PROPOSAL_PENDING_CHANGED, "s1")]
            assert await _row(h, b) is None  # no revive
            assert await h.active() == []
            assert await h.reservations("s1") == 0

    async def test_olvido_retira_la_propuesta_de_otra_sesion(
        self, tmp_path: Path
    ) -> None:
        async with Harness(tmp_path) as h:
            b = await make_active(h.svc, h.db, ORIGINAL, Sensitivity.EVERYDAY)
            c = await make_active(h.svc, h.db, "pan integral", Sensitivity.EVERYDAY)
            await h.svc.propose_correction("s1", b, MIO)
            await h.svc.propose_correction("s2", c, "pan de centeno")
            card = await h.facade.get_pending_confirmation("s1")
            h.events.clear()

            await _olvido(h, b)
            assert h.events == [
                (EventKind.MEMORY_CHANGED, None),
                (EventKind.PROPOSAL_PENDING_CHANGED, "s1"),
            ]
            assert await h.facade.get_pending_confirmation("s1") is None
            assert await h.reservations("s1") == 0
            assert await h.reservations("s2") == 1
            # Control (ya correcto antes): la tarjeta vieja no revive nada.
            assert (await h.facade.confirm_pending_action(card.ref)).status is CommandStatus.STALE
            assert await _row(h, b) is None

    async def test_olvido_sin_propuestas_solo_cambia_la_memoria(
        self, tmp_path: Path
    ) -> None:
        async with Harness(tmp_path) as h:
            b = await make_active(h.svc, h.db, ORIGINAL, Sensitivity.EVERYDAY)
            await h.svc.propose("s1", candidate())  # creación, no apunta a b
            h.events.clear()
            await _olvido(h, b)
            assert h.events == [(EventKind.MEMORY_CHANGED, None)]
            assert await h.reservations("s1") == 1


# ---------------------------------------------------------------------------
# Controlador de Conversación sobre la fachada real
# ---------------------------------------------------------------------------


class TestConversationController:
    async def test_correccion_competidora(
        self, tmp_path: Path, fallo: str | None
    ) -> None:
        async with Harness(tmp_path) as h:
            ctrl, view, tracker, active = await _chat(h)
            try:
                b = await make_active(h.svc, h.db, ORIGINAL, Sensitivity.EVERYDAY)
                await h.svc.propose_correction(active, b, MIO)
                await _show_card(h, tracker, view, active)
                await _competidora(h, b)
                ganadora = await _row(h, b)
                spy = _ConfirmSpy(h.facade)
                if fallo is not None:
                    setattr(h.facade, fallo, _boom)

                ctrl.confirm()
                await drain(tracker)
                snap = view.last
                assert snap.confirmacion is None
                assert snap.aviso == AVISO_CHAT_CAMBIO
                assert not snap.confirmando
                _sin_contenido(snap)
                assert spy.calls == 1
                after = await _row(h, b)
                assert after.content_ciphertext == ganadora.content_ciphertext
                assert await h.reservations(active) == 0
                ctrl.confirm()  # sin tarjeta: no repite
                await drain(tracker)
                assert spy.calls == 1

                if fallo is not None:
                    delattr(h.facade, fallo)
                await h.svc.propose_correction(active, b, MIO)
                await _show_card(h, tracker, view, active)
                ctrl.confirm()
                await drain(tracker)
                assert view.last.confirmacion is None and view.last.aviso is None
                assert (await _row(h, b)).row_version == ganadora.row_version + 1
            finally:
                await ctrl.aclose()

    async def test_carrera_olvido_durante_la_confirmacion(
        self, tmp_path: Path, fallo: str | None
    ) -> None:
        async with Harness(tmp_path) as h:
            ctrl, view, tracker, active = await _chat(h)
            try:
                b = await make_active(h.svc, h.db, ORIGINAL, Sensitivity.EVERYDAY)
                await h.svc.propose_correction(active, b, MIO)
                await _show_card(h, tracker, view, active)
                _compuerta(h, lambda: _olvido(h, b))
                if fallo is not None:
                    setattr(h.facade, fallo, _boom)

                ctrl.confirm()
                await drain(tracker)
                snap = view.last
                assert snap.confirmacion is None
                assert snap.aviso == AVISO_CHAT_OLVIDO
                assert not snap.confirmando
                _sin_contenido(snap)
                assert await _row(h, b) is None
                assert await h.reservations(active) == 0

                if fallo is not None:
                    delattr(h.facade, fallo)
                await h.svc.propose(active, candidate("pan integral"))
                await _show_card(h, tracker, view, active)
                ctrl.confirm()
                await drain(tracker)
                assert view.last.confirmacion is None and view.last.aviso is None
                assert len(await h.active()) == 1
            finally:
                await ctrl.aclose()

    async def test_no_borra_una_propuesta_nueva_concurrente(
        self, tmp_path: Path
    ) -> None:
        async with Harness(tmp_path) as h:
            ctrl, view, tracker, active = await _chat(h)
            try:
                b = await make_active(h.svc, h.db, ORIGINAL, Sensitivity.EVERYDAY)
                await h.svc.propose_correction(active, b, MIO)
                await _show_card(h, tracker, view, active)
                consumida = ctrl._pending_ref.action_id  # noqa: SLF001

                async def nueva() -> None:
                    await h.svc.propose(active, candidate("pan integral"))
                    h.facade.events.emit(EventKind.PROPOSAL_PENDING_CHANGED, active)

                _compuerta(h, lambda: _competidora(h, b))
                spy = _ConfirmSpy(h.facade, after=nueva)
                h.facade.get_thread = _boom
                ctrl.confirm()
                await drain(tracker)
                assert view.last.confirmacion is not None
                assert ctrl._pending_ref.action_id != consumida  # noqa: SLF001
                assert view.last.aviso == AVISO_CHAT_CAMBIO
                assert await h.reservations(active) == 1
                del h.facade.get_thread
                ctrl.confirm()
                await drain(tracker)
                assert spy.calls == 2
                assert len(await h.active()) == 2
            finally:
                await ctrl.aclose()

    async def test_olvido_desde_memoria_retira_la_tarjeta_visible(
        self, tmp_path: Path
    ) -> None:
        async with Harness(tmp_path) as h:
            ctrl, view, tracker, active = await _chat(h)
            try:
                b = await make_active(h.svc, h.db, ORIGINAL, Sensitivity.EVERYDAY)
                await h.svc.propose_correction(active, b, MIO)
                await _show_card(h, tracker, view, active)
                spy = _ConfirmSpy(h.facade)

                await _olvido(h, b)
                await drain(tracker)
                assert view.last.confirmacion is None
                assert not view.last.confirmando
                _sin_contenido(view.last)
                ctrl.confirm()  # ya no hay «Sí» sobre una propuesta inexistente
                await drain(tracker)
                assert spy.calls == 0
                assert await _row(h, b) is None
                assert await h.reservations(active) == 0

                await h.svc.propose(active, candidate("pan integral"))
                await _show_card(h, tracker, view, active)
                ctrl.confirm()
                await drain(tracker)
                assert spy.calls == 1
                assert len(await h.active()) == 1
            finally:
                await ctrl.aclose()

    async def test_olvido_no_toca_la_tarjeta_de_otra_sesion(
        self, tmp_path: Path
    ) -> None:
        async with Harness(tmp_path) as h:
            ctrl, view, tracker, active = await _chat(h)
            try:
                b = await make_active(h.svc, h.db, ORIGINAL, Sensitivity.EVERYDAY)
                c = await make_active(h.svc, h.db, "pan integral", Sensitivity.EVERYDAY)
                await h.svc.propose_correction("otra", b, MIO)
                await h.svc.propose_correction(active, c, "pan de centeno")
                await _show_card(h, tracker, view, active)
                propia = ctrl._pending_ref  # noqa: SLF001

                await _olvido(h, b)
                await drain(tracker)
                assert ctrl._pending_ref == propia  # noqa: SLF001
                assert view.last.confirmacion is not None
                ctrl.confirm()
                await drain(tracker)
                assert (await _row(h, c)).row_version == 1
            finally:
                await ctrl.aclose()


def _compuerta_lectura(h: Harness, accion) -> None:  # noqa: ANN001
    """Entre el «Sí» y la lectura de la propuesta en `MemoryService._pending`
    se ejecuta `accion` (una sola vez); luego corre la lectura real."""
    real = h.svc._pending  # noqa: SLF001

    async def gated(session_id: str):  # noqa: ANN202
        h.svc._pending = real  # noqa: SLF001
        await accion()
        return await real(session_id)

    h.svc._pending = gated  # noqa: SLF001


class TestReferenciaNoVigente:
    """Olvido por la fachada real después de `ctrl.confirm()` y antes de que
    `_pending` lea la propuesta: la referencia ya no está vigente (STALE)."""

    async def test_fachada_devuelve_stale_sin_mutar(self, tmp_path: Path) -> None:
        """Control (correcto antes): STALE, sin eventos propios ni reviviscencia."""
        async with Harness(tmp_path) as h:
            b = await make_active(h.svc, h.db, ORIGINAL, Sensitivity.EVERYDAY)
            await h.svc.propose_correction("s1", b, MIO)
            card = await h.facade.get_pending_confirmation("s1")
            _compuerta_lectura(h, lambda: _olvido(h, b))
            h.events.clear()
            result = await h.facade.confirm_pending_action(card.ref)
            assert result.status is CommandStatus.STALE
            # Solo los eventos del olvido; la confirmación no emite nada.
            assert h.events == [
                (EventKind.MEMORY_CHANGED, None),
                (EventKind.PROPOSAL_PENDING_CHANGED, "s1"),
            ]
            assert await _row(h, b) is None
            assert await h.reservations("s1") == 0

    async def test_aviso_neutral(self, tmp_path: Path, fallo: str | None) -> None:
        async with Harness(tmp_path) as h:
            ctrl, view, tracker, active = await _chat(h)
            try:
                b = await make_active(h.svc, h.db, ORIGINAL, Sensitivity.EVERYDAY)
                c = await make_active(h.svc, h.db, "pan integral", Sensitivity.EVERYDAY)
                await h.svc.propose_correction("otra", c, "pan de centeno")
                await h.svc.propose_correction(active, b, MIO)
                await _show_card(h, tracker, view, active)
                _compuerta_lectura(h, lambda: _olvido(h, b))
                spy = _ConfirmSpy(h.facade)
                if fallo is not None:
                    setattr(h.facade, fallo, _boom)

                ctrl.confirm()
                await drain(tracker)
                snap = view.last
                assert snap.confirmacion is None
                assert snap.aviso == AVISO_CHAT_NO_VIGENTE
                assert not snap.confirmando
                _sin_contenido(snap)
                assert spy.calls == 1
                assert await _row(h, b) is None
                assert await h.reservations(active) == 0
                # Otra sesión intacta.
                assert await h.reservations("otra") == 1
                assert (await _row(h, c)).row_version == 0
                ctrl.confirm()  # sin tarjeta: idempotente, no repite
                await drain(tracker)
                assert spy.calls == 1

                if fallo is not None:
                    delattr(h.facade, fallo)
                await h.svc.propose(active, candidate("pan integral tostado"))
                await _show_card(h, tracker, view, active)
                ctrl.confirm()
                await drain(tracker)
                assert spy.calls == 2
                assert view.last.confirmacion is None and view.last.aviso is None
                assert len(await h.active()) == 2
            finally:
                await ctrl.aclose()

    async def test_conserva_una_propuesta_nueva(self, tmp_path: Path) -> None:
        async with Harness(tmp_path) as h:
            ctrl, view, tracker, active = await _chat(h)
            try:
                b = await make_active(h.svc, h.db, ORIGINAL, Sensitivity.EVERYDAY)
                await h.svc.propose_correction(active, b, MIO)
                await _show_card(h, tracker, view, active)
                vieja = ctrl._pending_ref  # noqa: SLF001

                async def nueva() -> None:
                    await h.svc.propose(active, candidate("pan integral"))
                    h.facade.events.emit(EventKind.PROPOSAL_PENDING_CHANGED, active)

                _compuerta_lectura(h, lambda: _olvido(h, b))
                spy = _ConfirmSpy(h.facade, after=nueva)
                h.facade.get_thread = _boom
                ctrl.confirm()
                await drain(tracker)
                assert view.last.confirmacion is not None
                assert ctrl._pending_ref != vieja  # noqa: SLF001
                assert view.last.aviso == AVISO_CHAT_NO_VIGENTE
                assert await h.reservations(active) == 1
                del h.facade.get_thread
                ctrl.confirm()
                await drain(tracker)
                assert spy.calls == 2
                assert len(await h.active()) == 1
            finally:
                await ctrl.aclose()

    async def test_cambio_de_sesion_durante_la_confirmacion(
        self, tmp_path: Path
    ) -> None:
        async with Harness(tmp_path) as h:
            ctrl, view, tracker, active = await _chat(h)
            try:
                b = await make_active(h.svc, h.db, ORIGINAL, Sensitivity.EVERYDAY)
                await h.svc.propose_correction(active, b, MIO)
                await h.svc.propose("B", candidate("pan integral"))
                await _show_card(h, tracker, view, active)
                propia_b = (await h.facade.get_pending_confirmation("B")).ref

                async def cambiar() -> None:
                    ctrl.select_session("B")

                _compuerta_lectura(h, lambda: _olvido(h, b))
                _ConfirmSpy(h.facade, after=cambiar)
                h.facade.get_thread = _boom_only(active, h.facade.get_thread)
                ctrl.confirm()
                await drain(tracker)
                assert view.last.session_activa == "B"
                assert ctrl._pending_ref == propia_b  # noqa: SLF001
                assert view.last.aviso != AVISO_CHAT_NO_VIGENTE
                assert await h.reservations("B") == 1
            finally:
                await ctrl.aclose()


def pytest_generate_tests(metafunc):  # noqa: ANN001, ANN201
    if (
        metafunc.cls in (TestConversationController, TestReferenciaNoVigente)
        and "fallo" in metafunc.fixturenames
    ):
        metafunc.parametrize(
            "fallo", [None, "get_thread", "get_pending_confirmation"],
            ids=["sin_fallo", "falla_historial", "falla_tarjeta"])


# ---------------------------------------------------------------------------
# Vista Memoria sobre la fachada real
# ---------------------------------------------------------------------------


async def _memoria_con_tarjeta(h: Harness, b: str):  # noqa: ANN202
    view = MemView()
    tracker = Tracker()
    ctrl = MemoryController(
        h.facade, view, tracker.spawn, monotonic=FakeClock(), delay=fake_delay)
    ctrl.start()
    ctrl.on_shown()
    await _until(tracker, view, lambda v: _idle(v) and v.grupos, "inventario")
    ctrl.reveal(b)
    await _until(tracker, view, lambda v: _idle(v) and v.detalle is not None,
                 "recuerdo revelado")
    ctrl.begin_correction()
    ctrl.submit_preview(MIO)
    await _until(tracker, view, lambda v: _idle(v) and v.confirmacion is not None,
                 "tarjeta de corrección")
    return ctrl, view, tracker


async def _reintento_memoria(h, ctrl, view, tracker, b: str) -> None:  # noqa: ANN001
    ctrl.reveal(b)
    await _until(tracker, view, lambda v: _idle(v) and v.detalle is not None,
                 "revelado otra vez")
    ctrl.begin_correction()
    ctrl.submit_preview(MIO)
    await _until(tracker, view, lambda v: _idle(v) and v.confirmacion is not None,
                 "segunda tarjeta")
    ctrl.confirm()
    await _until(tracker, view, lambda v: _idle(v) and v.confirmacion is None,
                 "corrección aplicada")
    assert view.last.aviso == "Hecho, lo corregí."


class TestMemoryController:
    async def test_correccion_competidora_desde_otra_sesion(
        self, tmp_path: Path
    ) -> None:
        async with Harness(tmp_path) as h:
            b = await make_active(h.svc, h.db, ORIGINAL, Sensitivity.EVERYDAY)
            ctrl, view, tracker = await _memoria_con_tarjeta(h, b)
            try:
                await _competidora(h, b)
                ganadora = await _row(h, b)
                ctrl.confirm()
                await _until(tracker, view, lambda v: _idle(v) and v.confirmacion is None,
                             "confirmación resuelta")
                snap = view.last
                assert snap.detalle is None and snap.editor is None
                assert snap.aviso == AVISO_MEMORIA_CAMBIO
                _sin_contenido(snap)
                assert ctrl.state is MemoryState.READY
                after = await _row(h, b)
                assert after.content_ciphertext == ganadora.content_ciphertext
                assert await h.reservations(MEMORY_UI_SESSION) == 0

                await _reintento_memoria(h, ctrl, view, tracker, b)
                assert (await _row(h, b)).row_version == ganadora.row_version + 1
            finally:
                await ctrl.aclose()

    async def test_carrera_olvido_durante_la_confirmacion(
        self, tmp_path: Path
    ) -> None:
        async with Harness(tmp_path) as h:
            b = await make_active(h.svc, h.db, ORIGINAL, Sensitivity.EVERYDAY)
            c = await make_active(h.svc, h.db, "pan integral", Sensitivity.EVERYDAY)
            ctrl, view, tracker = await _memoria_con_tarjeta(h, b)
            try:
                _compuerta(h, lambda: h.svc.forget(b, 0))
                ctrl.confirm()
                await _until(tracker, view, lambda v: _idle(v) and v.confirmacion is None,
                             "confirmación resuelta")
                snap = view.last
                assert snap.detalle is None and snap.editor is None
                assert snap.aviso == AVISO_MEMORIA_OLVIDO
                _sin_contenido(snap)
                assert ctrl.state is MemoryState.READY
                assert await _row(h, b) is None
                assert await h.reservations(MEMORY_UI_SESSION) == 0

                await _reintento_memoria(h, ctrl, view, tracker, c)
            finally:
                await ctrl.aclose()


async def _nueva_en_memoria_ui(h: Harness, memory_id: str) -> str:
    """Otra propuesta de corrección en `memoria-ui` (id distinto), creada por
    la fachada real. Devuelve su id."""
    result = await h.facade.propose_memory_correction(
        await _ref(h, memory_id), "pan de centeno")
    assert result.kind == "ok"
    return result.tarjeta.ref.action_id


class TestMemoryNoVigente:
    """Vista Memoria: olvido por la fachada después del «Sí» y antes de que
    `_pending` lea la propuesta (STALE), con o sin una propuesta nueva de
    `memoria-ui` creada antes de entregar el resultado al controlador."""

    async def _escenario(self, h: Harness, *, via: str, nueva: bool):  # noqa: ANN202
        b = await make_active(h.svc, h.db, ORIGINAL, Sensitivity.EVERYDAY)
        c = await make_active(h.svc, h.db, "pan integral", Sensitivity.EVERYDAY)
        ctrl, view, tracker = await _memoria_con_tarjeta(h, b)
        vieja = ctrl._pending_ref  # noqa: SLF001
        creada: list[str] = []

        async def crear() -> None:
            if nueva:
                creada.append(await _nueva_en_memoria_ui(h, c))

        if via == "stale":
            _compuerta_lectura(h, lambda: _olvido(h, b))
        else:  # "gone": olvido entre la lectura y la transacción
            _compuerta(h, lambda: _olvido(h, b))
        spy = _ConfirmSpy(h.facade, after=crear)
        ctrl.confirm()
        await _until(tracker, view, lambda v: _idle(v) and v.confirmacion is None,
                     "confirmación resuelta")
        # Deja terminar cualquier compensación lanzada al cerrar la concesión.
        await _until(tracker, view, lambda v: not ctrl._tasks, "compensaciones")  # noqa: SLF001
        return b, c, ctrl, view, tracker, vieja, creada, spy

    async def test_stale_conserva_la_propuesta_nueva(self, tmp_path: Path) -> None:
        async with Harness(tmp_path) as h:
            b, c, ctrl, view, tracker, vieja, creada, spy = await self._escenario(
                h, via="stale", nueva=True)
            try:
                # Estado en la base primero: la propuesta nueva sigue viva.
                assert creada[0] != vieja.action_id
                assert await h.reservations(MEMORY_UI_SESSION) == 1
                viva = await h.facade.get_pending_confirmation(MEMORY_UI_SESSION)
                assert viva is not None and viva.ref.action_id == creada[0]
                assert await _row(h, b) is None
                assert (await _row(h, c)).row_version == 0
                assert spy.calls == 1
                snap = view.last
                assert snap.detalle is None and snap.editor is None
                assert snap.aviso == AVISO_MEMORIA_NO_VIGENTE
                _sin_contenido(snap)
                assert ctrl.state is MemoryState.READY
            finally:
                await ctrl.aclose()

    async def test_control_gone_conserva_la_propuesta_nueva(
        self, tmp_path: Path
    ) -> None:
        """Control (correcto antes): GONE ya soltaba la referencia vieja."""
        async with Harness(tmp_path) as h:
            b, c, ctrl, view, tracker, vieja, creada, spy = await self._escenario(
                h, via="gone", nueva=True)
            try:
                assert view.last.aviso == AVISO_MEMORIA_OLVIDO
                viva = await h.facade.get_pending_confirmation(MEMORY_UI_SESSION)
                assert viva is not None and viva.ref.action_id == creada[0]
                assert await h.reservations(MEMORY_UI_SESSION) == 1
            finally:
                await ctrl.aclose()

    async def test_stale_sin_propuesta_nueva_permite_reintentar(
        self, tmp_path: Path
    ) -> None:
        async with Harness(tmp_path) as h:
            b, c, ctrl, view, tracker, vieja, creada, spy = await self._escenario(
                h, via="stale", nueva=False)
            try:
                assert view.last.aviso == AVISO_MEMORIA_NO_VIGENTE
                assert view.last.detalle is None and view.last.editor is None
                assert await h.facade.get_pending_confirmation(MEMORY_UI_SESSION) is None
                assert await h.reservations(MEMORY_UI_SESSION) == 0
                ctrl.confirm()  # sin tarjeta: no repite
                await drain(tracker)
                assert spy.calls == 1
                await _reintento_memoria(h, ctrl, view, tracker, c)
                assert (await _row(h, c)).row_version == 1
            finally:
                await ctrl.aclose()

    async def test_control_ocultar_compensa_la_propuesta_propia(
        self, tmp_path: Path
    ) -> None:
        """Control (correcto antes y después): ocultar la vista con la tarjeta
        propia viva la cancela, sin exclusión, y libera la reserva."""
        async with Harness(tmp_path) as h:
            b = await make_active(h.svc, h.db, ORIGINAL, Sensitivity.EVERYDAY)
            ctrl, view, tracker = await _memoria_con_tarjeta(h, b)
            try:
                assert await h.reservations(MEMORY_UI_SESSION) == 1
                ctrl.on_hidden()
                await _until(tracker, view, lambda v: not ctrl._tasks,  # noqa: SLF001
                             "compensación")
                assert await h.facade.get_pending_confirmation(MEMORY_UI_SESSION) is None
                assert await h.reservations(MEMORY_UI_SESSION) == 0
                assert (await _row(h, b)).row_version == 0
            finally:
                await ctrl.aclose()
