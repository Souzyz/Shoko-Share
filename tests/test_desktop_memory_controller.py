"""Matriz adversarial del `MemoryController` (C8.3): concesión de exposición
con reloj monotónico falso, visibilidad, propuestas tardías compensadas,
mutaciones protegidas, cierre reentrante y cero contenido en repr/logs."""

from __future__ import annotations

import asyncio

import pytest

from asuna.interfaces.desktop.controllers.memory import (
    EXPOSURE_SECONDS,
    MemoryController,
    MemorySnapshot,
    MemoryState,
    WARNING_SECONDS,
)
from asuna.interfaces.presentation.dtos import (
    ConfirmCardDTO,
    MemoryCorrectionResult,
    MemoryDetailDTO,
    MemoryGroupDTO,
    MemoryRowDTO,
    RevealResult,
)
from asuna.interfaces.presentation.dtos import MemoryInventoryPageDTO
from asuna.interfaces.presentation.events import EventBus, EventKind
from asuna.interfaces.presentation.refs import CandidateRef, PendingActionRef
from asuna.interfaces.presentation.results import CommandStatus

CONTENT = "CONTENIDO-SECRETO-max"


def cref(mid: str = "m1", version: int = 0, sens: str = "everyday") -> CandidateRef:
    return CandidateRef(
        memory_id=mid, row_version=version, sensitivity=sens,
        category="cotidiano",
    )


def row(mid: str = "m1", sens: str = "everyday", etiqueta: str = "") -> MemoryRowDTO:
    return MemoryRowDTO(
        candidate=cref(mid, sens=sens),
        etiqueta=etiqueta if sens == "everyday" else "",
        protegido=sens != "everyday",
        fecha_iso="2026-07-12",
    )


def inventory(*rows: MemoryRowDTO) -> tuple[MemoryGroupDTO, ...]:
    return (
        MemoryGroupDTO(
            categoria="cotidiano", total=len(rows), filas=tuple(rows)
        ),
    )


def detail(mid: str = "m1", sens: str = "everyday") -> MemoryDetailDTO:
    return MemoryDetailDTO(
        memory_id=mid, contenido=CONTENT, sensibilidad=sens,
        categoria="cotidiano", fecha_iso="2026-07-12",
    )


def tarjeta(action_id: str = "p1") -> ConfirmCardDTO:
    return ConfirmCardDTO(
        ref=PendingActionRef(
            capability_kind="memory", session_id="memoria-ui",
            action_id=action_id, row_version=0, action_kind="correct",
        ),
        lineas=("Voy a corregirlo a:", f"«{CONTENT}»"),
    )


class FakeView:
    def __init__(self) -> None:
        self.snapshots: list[MemorySnapshot] = []
        self.purges = 0

    def render(self, snapshot: MemorySnapshot) -> None:
        self.snapshots.append(snapshot)

    def purge(self) -> None:
        self.purges += 1

    @property
    def last(self) -> MemorySnapshot:
        return self.snapshots[-1]


class Tracker:
    def __init__(self) -> None:
        self.tasks: list[asyncio.Task] = []

    def spawn(self, coro):  # noqa: ANN001
        task = asyncio.ensure_future(coro)
        self.tasks.append(task)
        return task

    def all_done(self) -> bool:
        return all(t.done() for t in self.tasks)


class FakeClock:
    def __init__(self) -> None:
        self.value = 0.0

    def __call__(self) -> float:
        return self.value


async def fake_delay(_seconds: float) -> None:
    await asyncio.sleep(0)


class FakeFacade:
    def __init__(self) -> None:
        self._events = EventBus()
        self.inventory_value = inventory(row("m1", etiqueta="café de olla"))
        self.reveal_result = RevealResult(
            status=CommandStatus.OK, detalle=detail()
        )
        self.propose_result = MemoryCorrectionResult(
            kind="ok", tarjeta=tarjeta()
        )
        self.confirm_result = None  # se define por prueba
        self.reject_result = None
        self.forget_result = CommandStatus.OK
        self.cancel_explicit_result = "ok"
        self.calls: dict[str, int] = {
            "inventory": 0, "reveal": 0, "propose": 0, "confirm": 0,
            "reject": 0, "forget": 0, "cancel": 0, "cancel_explicit": 0,
        }
        self.propose_gate: asyncio.Event | None = None
        self.forget_gate: asyncio.Event | None = None
        self.confirm_gate: asyncio.Event | None = None
        self.cancel_gate: asyncio.Event | None = None
        self.cancel_raises = False
        self.cancel_done = 0

    @property
    def events(self) -> EventBus:
        return self._events

    async def get_memory_inventory(self, profile=None):  # noqa: ANN001
        self.calls["inventory"] += 1
        return self.inventory_value

    async def get_memory_inventory_page(self, profile=None, cursor=None):  # noqa: ANN001
        """Una sola página (sin cursor siguiente): el inventario completo."""
        self.calls["inventory"] += 1
        grupos = self.inventory_value
        return MemoryInventoryPageDTO(
            grupos=grupos,
            totales={g.categoria: len(g.filas) for g in grupos},
            total=sum(len(g.filas) for g in grupos),
            cursor_siguiente=None,
        )

    async def reveal_memory(self, ref, reinforced_ok=False):  # noqa: ANN001
        self.calls["reveal"] += 1
        if (
            ref.sensitivity == "highly_sensitive" and not reinforced_ok
        ):
            return RevealResult(status=CommandStatus.REINFORCE_NEEDED)
        return self.reveal_result

    async def propose_memory_correction(self, ref, texto):  # noqa: ANN001
        self.calls["propose"] += 1
        if self.propose_gate is not None:
            await self.propose_gate.wait()
        return self.propose_result

    async def confirm_pending_action(self, ref):  # noqa: ANN001
        self.calls["confirm"] += 1
        if self.confirm_gate is not None:
            await self.confirm_gate.wait()
        return self.confirm_result

    async def reject_pending_action(self, ref):  # noqa: ANN001
        self.calls["reject"] += 1
        return self.reject_result

    async def forget_memory(self, ref):  # noqa: ANN001
        self.calls["forget"] += 1
        if self.forget_gate is not None:
            await self.forget_gate.wait()
        return self.forget_result

    async def cancel_memory_correction(self) -> str:
        self.calls["cancel_explicit"] += 1
        return self.cancel_explicit_result

    async def cancel_memory_ui_pending_best_effort(self) -> None:
        self.calls["cancel"] += 1
        if self.cancel_gate is not None:
            await self.cancel_gate.wait()
        if self.cancel_raises:
            raise RuntimeError("cancel boom")
        self.cancel_done += 1


def build(f: FakeFacade):
    view = FakeView()
    tr = Tracker()
    clock = FakeClock()
    ctrl = MemoryController(
        f, view, tr.spawn, monotonic=clock, delay=fake_delay
    )
    return ctrl, view, tr, clock


async def drain(tr: Tracker, rounds: int = 14) -> None:
    for _ in range(rounds):
        await asyncio.sleep(0)


async def shown(f: FakeFacade):
    ctrl, view, tr, clock = build(f)
    ctrl.start()
    ctrl.on_shown()
    await drain(tr)
    return ctrl, view, tr, clock


async def revealed(f: FakeFacade):
    ctrl, view, tr, clock = await shown(f)
    ctrl.reveal("m1")
    await drain(tr)
    assert ctrl.state is MemoryState.REVEALED
    return ctrl, view, tr, clock


class TestVisibility:
    async def test_start_hidden_no_query(self) -> None:
        f = FakeFacade()
        ctrl, view, tr, _ = build(f)
        ctrl.start()
        await drain(tr)
        assert f.calls["inventory"] == 0
        assert view.snapshots == []

    async def test_on_shown_loads_once_idempotent(self) -> None:
        f = FakeFacade()
        ctrl, view, tr, _ = build(f)
        ctrl.start()
        ctrl.on_shown()
        ctrl.on_shown()
        await drain(tr)
        assert f.calls["inventory"] == 1
        assert ctrl.state is MemoryState.READY
        assert "café de olla" in view.last.grupos[0].filas[0].etiqueta

    async def test_event_hidden_ignored(self) -> None:
        f = FakeFacade()
        ctrl, view, tr, _ = await shown(f)
        ctrl.on_hidden()
        before = f.calls["inventory"]
        f.events.emit(EventKind.MEMORY_CHANGED)
        await drain(tr)
        assert f.calls["inventory"] == before

    async def test_hidden_blocks_entry_points(self) -> None:
        f = FakeFacade()
        ctrl, view, tr, _ = build(f)
        ctrl.start()  # oculto
        ctrl.reveal("m1")
        ctrl.begin_correction()
        ctrl.submit_preview("x")
        ctrl.confirm()
        ctrl.reject()
        ctrl.begin_forget()
        ctrl.confirm_forget()
        ctrl.refresh()
        await drain(tr)
        assert sum(f.calls.values()) == 0
        assert view.snapshots == []


class TestReveal:
    async def test_reveal_everyday_ok(self) -> None:
        f = FakeFacade()
        ctrl, view, tr, _ = await revealed(f)
        snap = view.last
        assert snap.detalle is not None
        assert snap.detalle.contenido == CONTENT
        assert "Guardado el 12 de julio" in snap.detalle.encabezado
        assert snap.grupos[0].filas[0].revelado is True

    async def test_reveal_a_then_b_single_grant(self) -> None:
        f = FakeFacade()
        f.inventory_value = inventory(
            row("m1", etiqueta="uno"), row("m2", etiqueta="dos")
        )
        ctrl, view, tr, clock = await shown(f)
        ctrl.reveal("m1")
        await drain(tr)
        purges = view.purges
        f.reveal_result = RevealResult(
            status=CommandStatus.OK, detalle=detail("m2")
        )
        ctrl.reveal("m2")
        await drain(tr)
        assert view.purges > purges          # A se purgó al abrir B
        assert view.last.detalle.memory_id == "m2"
        revelados = [
            fila.revelado for g in view.last.grupos for fila in g.filas
        ]
        assert revelados.count(True) == 1    # una sola revelación activa

    async def test_reveal_hs_requires_access_prompt(self) -> None:
        f = FakeFacade()
        f.inventory_value = inventory(row("hs1", sens="highly_sensitive"))
        f.reveal_result = RevealResult(
            status=CommandStatus.OK, detalle=detail("hs1", "highly_sensitive")
        )
        ctrl, view, tr, _ = await shown(f)
        ctrl.reveal("hs1")
        await drain(tr)
        assert ctrl.state is MemoryState.ACCESS_PROMPT
        assert view.last.acceso is not None and view.last.detalle is None
        ctrl.confirm_access()
        await drain(tr)
        assert ctrl.state is MemoryState.REVEALED
        assert view.last.detalle.contenido == CONTENT

    async def test_cancel_access(self) -> None:
        f = FakeFacade()
        f.inventory_value = inventory(row("hs1", sens="highly_sensitive"))
        ctrl, view, tr, _ = await shown(f)
        ctrl.reveal("hs1")
        await drain(tr)
        ctrl.cancel_access()
        assert ctrl.state is MemoryState.READY

    async def test_reveal_stale_never_shows_new(self) -> None:
        f = FakeFacade()
        f.reveal_result = RevealResult(status=CommandStatus.STALE)
        ctrl, view, tr, _ = await shown(f)
        before = f.calls["inventory"]
        ctrl.reveal("m1")
        await drain(tr)
        assert ctrl.state is MemoryState.READY
        assert view.last.detalle is None
        assert "cambió" in view.last.aviso
        assert f.calls["inventory"] == before + 1  # recarga honesta

    async def test_reveal_unavailable(self) -> None:
        f = FakeFacade()
        f.reveal_result = RevealResult(status=CommandStatus.UNAVAILABLE)
        ctrl, view, tr, _ = await shown(f)
        ctrl.reveal("m1")
        await drain(tr)
        assert ctrl.state is MemoryState.UNAVAILABLE


class TestExposureGrant:
    async def test_warning_at_50_and_expiry_at_60(self) -> None:
        f = FakeFacade()
        ctrl, view, tr, clock = await revealed(f)
        clock.value = WARNING_SECONDS - 0.1
        await drain(tr)
        assert view.last.detalle.expira_pronto is False
        clock.value = WARNING_SECONDS
        await drain(tr)
        assert view.last.detalle.expira_pronto is True   # aviso a los 50 s
        clock.value = EXPOSURE_SECONDS
        await drain(tr)
        assert ctrl.state is MemoryState.READY           # velo a los 60 s
        assert view.last.detalle is None
        assert view.purges >= 1
        assert view.last.aviso is None                   # sin drama
        assert tr.all_done()

    async def test_editor_does_not_renew_grant(self) -> None:
        f = FakeFacade()
        ctrl, view, tr, clock = await revealed(f)
        clock.value = 30.0
        ctrl.begin_correction()
        await drain(tr)
        assert ctrl.state is MemoryState.EDITING
        clock.value = EXPOSURE_SECONDS  # 60 desde el REVELADO, no el editor
        await drain(tr)
        assert ctrl.state is MemoryState.READY
        assert view.last.editor is None
        assert view.last.aviso == "Se ocultó por tiempo; ábrelo otra vez para seguir."

    async def test_expiry_during_preview_card_compensates(self) -> None:
        f = FakeFacade()
        ctrl, view, tr, clock = await revealed(f)
        ctrl.begin_correction()
        ctrl.submit_preview("nuevo contenido")
        await drain(tr)
        assert ctrl.state is MemoryState.PENDING_CONFIRMATION
        clock.value = EXPOSURE_SECONDS
        await drain(tr)
        assert ctrl.state is MemoryState.READY
        assert f.calls["cancel"] == 1        # propuesta viva cancelada
        assert view.last.confirmacion is None

    async def test_expiry_during_forget_prompt(self) -> None:
        f = FakeFacade()
        ctrl, view, tr, clock = await revealed(f)
        ctrl.begin_forget()
        await drain(tr)
        clock.value = EXPOSURE_SECONDS
        await drain(tr)
        assert ctrl.state is MemoryState.READY
        assert view.last.olvido is None

    async def test_hide_detail_returns_to_veil(self) -> None:
        f = FakeFacade()
        ctrl, view, tr, _ = await revealed(f)
        purges = view.purges
        ctrl.hide_detail()
        assert ctrl.state is MemoryState.READY
        assert view.purges > purges
        assert view.last.detalle is None


class TestHideDuringStates:
    @pytest.mark.parametrize("prep", ["revealed", "editing", "card", "forget"])
    async def test_hide_purges_each_state(self, prep: str) -> None:
        f = FakeFacade()
        ctrl, view, tr, clock = await revealed(f)
        if prep in ("editing", "card"):
            ctrl.begin_correction()
        if prep == "card":
            ctrl.submit_preview("nuevo")
            await drain(tr)
        if prep == "forget":
            ctrl.begin_forget()
        renders = len(view.snapshots)
        ctrl.on_hidden()
        assert view.purges >= 1
        assert ctrl.state is MemoryState.READY
        assert len(view.snapshots) == renders  # cero renders ocultos
        await drain(tr)
        if prep == "card":
            assert f.calls["cancel"] >= 1      # propuesta cancelada best-effort
        # Al volver: exactamente una recarga y velo.
        before = f.calls["inventory"]
        ctrl.on_shown()
        await drain(tr)
        assert f.calls["inventory"] == before + 1
        assert view.last.detalle is None and view.last.editor is None


class TestLateProposal:
    async def test_proposal_returns_after_hide_compensated(self) -> None:
        f = FakeFacade()
        f.propose_gate = asyncio.Event()
        ctrl, view, tr, _ = await revealed(f)
        ctrl.begin_correction()
        ctrl.submit_preview("nuevo contenido")
        await drain(tr)              # la propuesta queda EN VUELO
        ctrl.on_hidden()
        f.propose_gate.set()         # el núcleo alcanza a crearla (OK tardío)
        await drain(tr)
        assert f.calls["cancel"] >= 1            # compensación inmediata
        cards = [s for s in view.snapshots if s.confirmacion is not None]
        assert cards == []                       # jamás se renderizó la tarjeta
        assert tr.all_done()

    async def test_proposal_returns_after_timeout_compensated(self) -> None:
        f = FakeFacade()
        f.propose_gate = asyncio.Event()
        ctrl, view, tr, clock = await revealed(f)
        ctrl.begin_correction()
        ctrl.submit_preview("nuevo contenido")
        await drain(tr)
        clock.value = EXPOSURE_SECONDS           # vence la concesión
        await drain(tr)
        f.propose_gate.set()
        await drain(tr)
        assert f.calls["cancel"] >= 1
        cards = [s for s in view.snapshots if s.confirmacion is not None]
        assert cards == []

    async def test_external_cancel_after_commit_compensates(self) -> None:
        f = FakeFacade()
        f.propose_gate = asyncio.Event()
        ctrl, view, tr, _ = await revealed(f)
        ctrl.begin_correction()
        ctrl.submit_preview("nuevo contenido")
        await drain(tr)
        # tr.tasks[-1] es la mutación interna (propose); [-2] es el trabajador.
        worker = tr.tasks[-2]
        assert not worker.done()
        worker.cancel()              # cancelación exterior commit→resultado
        f.propose_gate.set()
        await drain(tr, rounds=20)
        assert worker.cancelled()    # la cancelación se propagó AL FINAL
        assert f.calls["cancel"] >= 1  # pero el commit se compensó primero
        ctrl.on_hidden()             # detiene el vigilante de la concesión
        await drain(tr)
        assert tr.all_done()

    async def test_compensation_failure_isolated(self) -> None:
        f = FakeFacade()
        f.propose_gate = asyncio.Event()
        f.cancel_raises = True
        ctrl, view, tr, _ = await revealed(f)
        ctrl.begin_correction()
        ctrl.submit_preview("nuevo")
        await drain(tr)
        ctrl.on_hidden()
        f.propose_gate.set()
        await drain(tr)
        assert tr.all_done()         # el fallo del cancel no deja huérfanas

    async def test_aclose_waits_mutation_and_compensates(self) -> None:
        f = FakeFacade()
        f.propose_gate = asyncio.Event()
        ctrl, view, tr, _ = await revealed(f)
        ctrl.begin_correction()
        ctrl.submit_preview("nuevo")
        await drain(tr)
        closer = asyncio.ensure_future(ctrl.aclose())
        await drain(tr)
        assert not closer.done()     # espera la mutación protegida
        f.propose_gate.set()
        await drain(tr, rounds=25)
        assert closer.done() and closer.exception() is None
        assert ctrl.state is MemoryState.CLOSED
        assert f.calls["cancel"] >= 1
        assert tr.all_done()
        await ctrl.aclose()          # reentrante


class TestProtectedCompensation:
    """La compensación del controlador corre PROTEGIDA: cancelaciones
    repetidas no la interrumpen ni borran la obligación de limpieza; la
    limpieza termina, la `CancelledError` se propaga solo al final y quedan
    cero tareas huérfanas y cero exclusiones."""

    async def test_repeated_cancel_during_late_proposal_compensation(
        self, caplog  # noqa: ANN001
    ) -> None:
        f = FakeFacade()
        f.propose_gate = asyncio.Event()
        f.cancel_gate = asyncio.Event()
        ctrl, view, tr, _ = await revealed(f)
        ctrl.begin_correction()
        ctrl.submit_preview("nuevo contenido")
        await drain(tr)
        ctrl.on_hidden()               # superficie oculta; propuesta en vuelo
        await drain(tr)
        f.propose_gate.set()           # la propuesta llega TARDE (OK oculto)
        await drain(tr)
        assert f.calls["cancel"] == 1  # compensación en curso (bloqueada)
        pending = [t for t in tr.tasks if not t.done()]
        assert len(pending) == 1       # solo la mutación compensando
        for _ in range(3):             # cancelaciones repetidas
            pending[0].cancel()
            await asyncio.sleep(0)
        assert f.cancel_done == 0      # bloqueada, pero VIVA (no interrumpida)
        f.cancel_gate.set()            # se libera el bloqueo
        await drain(tr)
        assert f.cancel_done == 1      # la limpieza TERMINÓ, una sola vez
        assert pending[0].cancelled()  # CancelledError propagada AL FINAL
        assert tr.all_done()
        assert not ctrl._tasks         # cero tareas huérfanas (comp incluida)
        assert f.calls["reject"] == 0  # jamás exclusión al compensar
        cards = [s for s in view.snapshots if s.confirmacion is not None]
        assert cards == []             # la tarjeta tardía jamás se renderizó
        assert CONTENT not in caplog.text
        assert "nuevo contenido" not in caplog.text

    async def test_repeated_cancel_during_hidden_surface_compensation(
        self, caplog  # noqa: ANN001
    ) -> None:
        f = FakeFacade()
        f.cancel_gate = asyncio.Event()
        ctrl, view, tr, _ = await revealed(f)
        ctrl.begin_correction()
        ctrl.submit_preview("nuevo contenido")
        await drain(tr)
        assert ctrl.state is MemoryState.PENDING_CONFIRMATION
        purges_before = view.purges
        ctrl.on_hidden()               # purga visible SÍNCRONA e inmediata
        assert view.purges == purges_before + 1
        await drain(tr)
        assert f.calls["cancel"] == 1  # compensación en curso (bloqueada)
        pending = [t for t in tr.tasks if not t.done()]
        assert len(pending) == 1
        for _ in range(4):             # cancelaciones repetidas
            pending[0].cancel()
            await asyncio.sleep(0)
        assert f.cancel_done == 0      # bloqueada, pero VIVA
        f.cancel_gate.set()
        await drain(tr)
        assert f.cancel_done == 1      # la limpieza TERMINÓ, una sola vez
        assert pending[0].cancelled()
        assert tr.all_done()
        assert not ctrl._tasks
        assert f.calls["reject"] == 0
        assert CONTENT not in caplog.text
        assert "nuevo contenido" not in caplog.text


class TestCorrectionFlow:
    async def test_preview_ok_then_confirm_ok(self) -> None:
        from asuna.interfaces.presentation.dtos import PendingActionResult

        f = FakeFacade()
        f.confirm_result = PendingActionResult(status=CommandStatus.OK)
        ctrl, view, tr, _ = await revealed(f)
        ctrl.begin_correction()
        assert view.last.editor.contenido == CONTENT  # prellenado
        ctrl.submit_preview("contenido corregido")
        await drain(tr)
        assert ctrl.state is MemoryState.PENDING_CONFIRMATION
        ctrl.confirm()
        await drain(tr)
        assert ctrl.state is MemoryState.READY       # velo tras corregir
        assert view.last.aviso == "Hecho, lo corregí."
        assert view.last.detalle is None

    async def test_confirm_reinforced_needed(self) -> None:
        from asuna.interfaces.presentation.dtos import PendingActionResult

        f = FakeFacade()
        f.confirm_result = PendingActionResult(
            status=CommandStatus.REINFORCE_NEEDED, tarjeta=tarjeta("p2")
        )
        ctrl, view, tr, _ = await revealed(f)
        ctrl.begin_correction()
        ctrl.submit_preview("dato sensible nuevo")
        await drain(tr)
        ctrl.confirm()
        await drain(tr)
        assert ctrl.state is MemoryState.PENDING_CONFIRMATION
        assert view.last.confirmacion.reforzada is True

    async def test_preview_stale_closes_editor_and_hides_content(self) -> None:
        f = FakeFacade()
        f.propose_result = MemoryCorrectionResult(kind="stale")
        ctrl, view, tr, _ = await revealed(f)
        ctrl.begin_correction()
        purges = view.purges
        ctrl.submit_preview("nuevo")
        await drain(tr)
        assert ctrl.state is MemoryState.READY
        assert view.purges > purges
        assert view.last.editor is None and view.last.detalle is None
        assert view.last.aviso == (
            "Ese recuerdo cambió; ábrelo otra vez para corregirlo."
        )

    async def test_submit_preview_validates_length_before_facade(self) -> None:
        f = FakeFacade()
        ctrl, view, tr, _ = await revealed(f)
        ctrl.begin_correction()
        ctrl.submit_preview("x" * 2001)   # 2001 caracteres
        await drain(tr)
        assert f.calls["propose"] == 0    # jamás llega a la fachada
        assert view.last.editor.aviso == (
            "El recuerdo debe tener entre 1 y 2000 caracteres."
        )
        ctrl.submit_preview("   ")        # vacío tras strip
        await drain(tr)
        assert f.calls["propose"] == 0

    def test_max_content_mirrors_core(self) -> None:
        from asuna.core.memory.models import MAX_CONTENT_CHARS as CORE_MAX
        from asuna.interfaces.desktop.controllers.memory import (
            MAX_CONTENT_CHARS,
        )

        assert MAX_CONTENT_CHARS == CORE_MAX == 2000

    async def test_preview_rate_limited_keeps_editor(self) -> None:
        f = FakeFacade()
        f.propose_result = MemoryCorrectionResult(kind="rate_limited")
        ctrl, view, tr, _ = await revealed(f)
        ctrl.begin_correction()
        ctrl.submit_preview("nuevo")
        await drain(tr)
        assert ctrl.state is MemoryState.EDITING
        assert "no te interrumpo" in view.last.editor.aviso

    async def test_reject_returns_to_editor_with_draft(self) -> None:
        from asuna.interfaces.presentation.dtos import PendingActionResult

        f = FakeFacade()
        f.reject_result = PendingActionResult(status=CommandStatus.OK)
        ctrl, view, tr, _ = await revealed(f)
        ctrl.begin_correction()
        ctrl.submit_preview("mi borrador")
        await drain(tr)
        ctrl.reject()
        await drain(tr)
        assert f.calls["reject"] == 1  # «No» = rechazo real (exclusión legítima)
        assert ctrl.state is MemoryState.EDITING
        assert view.last.editor.contenido == "mi borrador"

    async def test_reject_failure_keeps_card_and_allows_retry(self) -> None:
        from asuna.interfaces.presentation.dtos import PendingActionResult

        f = FakeFacade()
        f.reject_result = PendingActionResult(status=CommandStatus.UNAVAILABLE)
        ctrl, view, tr, _ = await revealed(f)
        ctrl.begin_correction()
        ctrl.submit_preview("mi borrador")
        await drain(tr)
        ctrl.reject()
        await drain(tr)
        # No se finge el rechazo: tarjeta y referencia intactas + aviso.
        assert ctrl.state is MemoryState.PENDING_CONFIRMATION
        assert view.last.confirmacion is not None
        assert ctrl._pending_ref is not None
        assert view.last.aviso == "No pude procesar el rechazo; inténtalo de nuevo."
        # Reintento posible.
        f.reject_result = PendingActionResult(status=CommandStatus.OK)
        ctrl.reject()
        await drain(tr)
        assert ctrl.state is MemoryState.EDITING

    async def test_cancel_correction_without_exclusion(self) -> None:
        f = FakeFacade()
        ctrl, view, tr, _ = await revealed(f)
        ctrl.begin_correction()
        ctrl.submit_preview("mi borrador")
        await drain(tr)
        ctrl.cancel_correction()
        await drain(tr)
        assert f.calls["cancel_explicit"] == 1  # cancelación tipada
        assert f.calls["reject"] == 0           # JAMÁS reject (sin exclusión)
        assert ctrl.state is MemoryState.EDITING
        assert view.last.editor.contenido == "mi borrador"

    async def test_cancel_correction_failure_keeps_card(self) -> None:
        f = FakeFacade()
        f.cancel_explicit_result = "unavailable"
        ctrl, view, tr, _ = await revealed(f)
        ctrl.begin_correction()
        ctrl.submit_preview("mi borrador")
        await drain(tr)
        ctrl.cancel_correction()
        await drain(tr)
        # No se afirma cancelación: tarjeta conservada + aviso + reintento.
        assert ctrl.state is MemoryState.PENDING_CONFIRMATION
        assert view.last.confirmacion is not None
        assert view.last.aviso == "No pude cancelarla; inténtalo de nuevo."
        f.cancel_explicit_result = "ok"
        ctrl.cancel_correction()
        await drain(tr)
        assert ctrl.state is MemoryState.EDITING

    async def test_double_click_confirm_single_call(self) -> None:
        from asuna.interfaces.presentation.dtos import PendingActionResult

        f = FakeFacade()
        f.confirm_gate = asyncio.Event()
        f.confirm_result = PendingActionResult(status=CommandStatus.OK)
        ctrl, view, tr, _ = await revealed(f)
        ctrl.begin_correction()
        ctrl.submit_preview("nuevo")
        await drain(tr)
        ctrl.confirm()
        ctrl.confirm()               # doble clic bloqueado por `ocupado`
        f.confirm_gate.set()
        await drain(tr)
        assert f.calls["confirm"] == 1


class TestForget:
    async def test_forget_ok_stale_gone_copies(self) -> None:
        for status, copy in (
            (CommandStatus.OK, "Listo, lo olvidé."),
            (CommandStatus.STALE, "Ese recuerdo cambió; no lo olvidé."),
            (CommandStatus.GONE, "Ese recuerdo ya no estaba; actualicé el inventario."),
        ):
            f = FakeFacade()
            f.forget_result = status
            ctrl, view, tr, _ = await revealed(f)
            ctrl.begin_forget()
            ctrl.confirm_forget()
            await drain(tr)
            assert ctrl.state is MemoryState.READY
            assert view.last.aviso == copy
            assert view.last.detalle is None

    async def test_late_forget_after_hide_no_render(self) -> None:
        f = FakeFacade()
        f.forget_gate = asyncio.Event()
        ctrl, view, tr, _ = await revealed(f)
        ctrl.begin_forget()
        ctrl.confirm_forget()
        await drain(tr)
        renders = len(view.snapshots)
        ctrl.on_hidden()
        f.forget_gate.set()          # el olvido concluye en el núcleo
        await drain(tr)
        assert f.calls["forget"] == 1
        assert len(view.snapshots) == renders  # sin mensajes ocultos
        assert tr.all_done()

    async def test_cancel_forget_returns_to_detail(self) -> None:
        f = FakeFacade()
        ctrl, view, tr, _ = await revealed(f)
        ctrl.begin_forget()
        ctrl.cancel_forget()
        assert ctrl.state is MemoryState.REVEALED


class TestPrivacy:
    async def test_no_content_in_reprs_or_logs(self, caplog) -> None:  # noqa: ANN001
        import logging

        caplog.set_level(logging.DEBUG)
        f = FakeFacade()
        ctrl, view, tr, clock = await revealed(f)
        ctrl.begin_correction()
        ctrl.submit_preview("nuevo contenido")
        await drain(tr)
        clock.value = EXPOSURE_SECONDS
        await drain(tr)
        for snap in view.snapshots:
            assert CONTENT not in repr(snap)
            assert CONTENT not in str(snap)
            if snap.detalle is not None:
                assert CONTENT not in repr(snap.detalle)
            if snap.editor is not None:
                assert CONTENT not in repr(snap.editor)
            if snap.confirmacion is not None:
                assert CONTENT not in repr(snap.confirmacion)
        assert CONTENT not in caplog.text

    async def test_event_during_exposure_is_deferred(self) -> None:
        f = FakeFacade()
        ctrl, view, tr, _ = await revealed(f)
        before = f.calls["inventory"]
        f.events.emit(EventKind.MEMORY_CHANGED)
        await drain(tr)
        assert f.calls["inventory"] == before  # no interrumpe la exposición
