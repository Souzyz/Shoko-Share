"""C5.0 (commit 2) — Lifecycle, Gate y eventos robustos.

EventBus aislado (un subscriber defectuoso no rompe una mutación confirmada,
unsubscribe), DesktopLifecycle.shutdown robusto (un fallo de scheduler no impide
cerrar AppContext ni liberar el mutex; primer error preservado; reintentable;
idempotente), BootController serializado (doble clic ignorado), reintento que
re-lee la configuración, y política de cierre/Gate. Sin red ni toast.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from pydantic import SecretStr

from asuna.config.settings import AsunaSettings
from asuna.interfaces.desktop.app import drain_pending
from asuna.interfaces.desktop.boot import BootController
from asuna.interfaces.desktop.lifecycle import (
    DesktopLifecycle,
    LifecycleState,
    StartResult,
)
from asuna.interfaces.desktop.main_window import decide_window_close
from asuna.interfaces.presentation.events import EventBus, EventKind
from asuna.security.secrets import generate_master_key


def keyed_settings() -> AsunaSettings:
    return AsunaSettings(master_key=SecretStr(generate_master_key()))


def no_key_settings() -> AsunaSettings:
    return AsunaSettings(master_key=None, master_key_file=None)


async def _ret(value):
    return value


class SchedulerBoom(RuntimeError):
    pass


class AppBoom(RuntimeError):
    pass


class RecordingGuard:
    def __init__(self, order: list[str]) -> None:
        self.order = order
        self.acquires = 0
        self.released = 0
        self._held = False

    def acquire(self) -> bool:
        self.acquires += 1
        self._held = True
        return True

    def release(self) -> None:
        if self._held:
            self.released += 1
            self.order.append("guard_release")
            self._held = False


class CountingApp:
    def __init__(
        self,
        order: list[str],
        fail: bool = False,
        block: asyncio.Event | None = None,
    ) -> None:
        self._order = order
        self._fail = fail
        self._block = block
        self.close_calls = 0
        self.db = object()
        self.provider = SimpleNamespace(name="fake")
        self.conversation = object()
        self.session = object()
        self.budget = object()
        self.memory_service = None
        self.reminder_service = None
        self.settings = SimpleNamespace(
            identity=SimpleNamespace(owner_id="max"),
            timezone="America/Mexico_City",
        )

    async def close(self) -> None:
        if self._block is not None:
            await self._block.wait()
        self.close_calls += 1
        self._order.append("app_close")
        if self._fail:
            raise AppBoom("no cerró")


class FakeScheduler:
    def __init__(self, order: list[str], fail: bool = False) -> None:
        self._order = order
        self._fail = fail
        self.close_calls = 0

    async def run_forever(self, stop: asyncio.Event) -> None:
        await stop.wait()

    async def aclose(self) -> None:
        self.close_calls += 1
        self._order.append("sched_aclose")
        if self._fail:
            raise SchedulerBoom("adapter no cerró")

    def avisos_backend(self):  # noqa: ANN201 - declaración EXPLÍCITA (C9)
        from asuna.interfaces.presentation.runtime import AvisosBackend

        return AvisosBackend.CONFIGURADO


async def _started(order, *, app_fail=False, sched_fail=False):
    guard = RecordingGuard(order)
    app = CountingApp(order, fail=app_fail)
    sched = FakeScheduler(order, fail=sched_fail)
    life = DesktopLifecycle(
        keyed_settings(), guard,
        app_builder=lambda s: _ret(app),
        scheduler_builder=lambda a, s: sched,
    )
    await life.start()
    return life, guard, app, sched


# ---------------------------------------------------------------------------
# EventBus
# ---------------------------------------------------------------------------


class TestEventBus:
    def test_faulty_subscriber_isolated(self) -> None:
        bus = EventBus()
        seen: list[str] = []
        bus.subscribe(EventKind.MEMORY_CHANGED, lambda _p: (_ for _ in ()).throw(RuntimeError("boom")))
        bus.subscribe(EventKind.MEMORY_CHANGED, lambda _p: seen.append("ok"))
        # No propaga: la mutación confirmada no se ve como fallo.
        bus.emit(EventKind.MEMORY_CHANGED)
        assert seen == ["ok"]  # el segundo subscriber SÍ fue notificado

    def test_unsubscribe(self) -> None:
        bus = EventBus()
        seen: list[str] = []
        cb = lambda _p: seen.append("x")  # noqa: E731
        off = bus.subscribe(EventKind.BUDGET_CHANGED, cb)
        bus.emit(EventKind.BUDGET_CHANGED)
        off()
        bus.emit(EventKind.BUDGET_CHANGED)
        assert seen == ["x"]  # una sola vez


# ---------------------------------------------------------------------------
# Cierre robusto
# ---------------------------------------------------------------------------


class TestShutdownRobustness:
    async def test_scheduler_error_does_not_block_app_and_mutex(self) -> None:
        order: list[str] = []
        life, guard, app, sched = await _started(order, sched_fail=True)
        with pytest.raises(SchedulerBoom):
            await life.shutdown()
        # A pesar del error del scheduler: AppContext cerrado y mutex liberado.
        assert app.close_calls == 1
        assert guard.released == 1
        # Reintentable de forma segura: no re-cierra ni re-libera.
        with pytest.raises(SchedulerBoom):
            await life.shutdown()
        assert app.close_calls == 1
        assert guard.released == 1

    async def test_first_operational_error_preserved(self) -> None:
        order: list[str] = []
        life, guard, app, sched = await _started(
            order, sched_fail=True, app_fail=True
        )
        # El PRIMER error operativo (scheduler, paso 3) es el que se propaga.
        with pytest.raises(SchedulerBoom):
            await life.shutdown()
        # Aun así se intentó cerrar el AppContext y liberar el mutex.
        assert app.close_calls == 1
        assert guard.released == 1

    async def test_repeated_success_is_idempotent(self) -> None:
        order: list[str] = []
        life, guard, app, sched = await _started(order)
        await life.shutdown()
        await life.shutdown()  # no-op
        assert app.close_calls == 1
        assert guard.released == 1
        assert order == ["sched_aclose", "app_close", "guard_release"]

    async def test_cancellation_does_not_skip_cleanup(self) -> None:
        order: list[str] = []
        life, guard, app, sched = await _started(order)
        task = asyncio.ensure_future(life.shutdown())
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        # La limpieza corrió pese a la cancelación.
        assert app.close_calls == 1
        assert guard.released == 1


# ---------------------------------------------------------------------------
# BootController y reintento
# ---------------------------------------------------------------------------


class TestBootController:
    async def test_double_boot_ignored(self) -> None:
        gate = asyncio.Event()

        class SlowLifecycle:
            def __init__(self) -> None:
                self.started = 0

            async def start(self):
                self.started += 1
                await gate.wait()
                return StartResult(status="ready")

        life = SlowLifecycle()
        controller = BootController(life)
        t1 = asyncio.ensure_future(controller.boot())
        await asyncio.sleep(0)  # deja que el primer boot marque _booting
        assert controller.booting is True
        second = await controller.boot()  # doble clic: ignorado
        assert second is None
        gate.set()
        first = await t1
        assert first.status == "ready"
        assert life.started == 1  # solo un boot corrió


class TestRetryRereadsSettings:
    async def test_gate_then_ready_when_key_appears(self) -> None:
        order: list[str] = []
        guard = RecordingGuard(order)
        app = CountingApp(order)
        # Fábrica: primero sin clave (gate), luego con clave (ready).
        seq = [no_key_settings(), keyed_settings()]

        def factory() -> AsunaSettings:
            return seq.pop(0) if seq else keyed_settings()

        life = DesktopLifecycle(
            factory, guard,
            app_builder=lambda s: _ret(app),
            scheduler_builder=lambda a, s: FakeScheduler(order),
        )
        controller = BootController(life)
        first = await controller.boot()
        assert first.status == "gate"
        # El candado se liberó tras el gate; el reintento re-lee y entra.
        second = await controller.boot()
        assert second.status == "ready"
        await life.shutdown()


# ---------------------------------------------------------------------------
# Política de cierre / Gate
# ---------------------------------------------------------------------------


class TestStartShutdownRace:
    async def test_boot_paused_then_shutdown_aborts_cleanly(self) -> None:
        order: list[str] = []
        guard = RecordingGuard(order)
        app = CountingApp(order)
        entered = asyncio.Event()
        build_gate = asyncio.Event()
        sched = {"created": 0}

        async def slow_builder(_settings):
            entered.set()
            await build_gate.wait()
            return app

        def sched_builder(_a, _s):
            sched["created"] += 1
            return FakeScheduler(order)

        life = DesktopLifecycle(
            keyed_settings(), guard,
            app_builder=slow_builder, scheduler_builder=sched_builder,
        )
        boot = asyncio.ensure_future(life.start())
        await entered.wait()  # el builder está bloqueado; start tiene el lock
        assert life.state is LifecycleState.STARTING
        shut = asyncio.ensure_future(life.shutdown())
        await asyncio.sleep(0)  # shutdown pide cierre y espera el lock
        build_gate.set()  # libera el builder
        result = await boot
        await shut
        # El arranque se abortó: ni scheduler ni fachada.
        assert result.status == "closing"
        assert sched["created"] == 0
        assert life._facade is None
        assert life._scheduler_task is None
        # El AppContext construido se cerró; el mutex se liberó UNA vez.
        assert app.close_calls == 1
        assert guard.acquires == 1 and guard.released == 1
        assert life.state is LifecycleState.CLOSED

    async def test_start_after_closed_acquires_nothing(self) -> None:
        order: list[str] = []
        guard = RecordingGuard(order)
        app = CountingApp(order)
        life = DesktopLifecycle(
            keyed_settings(), guard,
            app_builder=lambda s: _ret(app),
            scheduler_builder=lambda a, s: FakeScheduler(order),
        )
        await life.start()
        await life.shutdown()
        assert life.state is LifecycleState.CLOSED
        before = guard.acquires
        result = await life.start()  # tras closed: no reabre
        assert result.status == "closed"
        assert guard.acquires == before

    async def test_internal_cancel_of_aclose_still_cleans(self) -> None:
        order: list[str] = []
        guard = RecordingGuard(order)
        app = CountingApp(order)

        class CancelAcloseScheduler(FakeScheduler):
            async def aclose(self) -> None:
                self._order.append("sched_aclose")
                raise asyncio.CancelledError()

        life = DesktopLifecycle(
            keyed_settings(), guard,
            app_builder=lambda s: _ret(app),
            scheduler_builder=lambda a, s: CancelAcloseScheduler(order),
        )
        await life.start()
        # Un CancelledError INTERNO del adapter no impide cerrar app ni mutex;
        # se propaga tras la limpieza.
        with pytest.raises(asyncio.CancelledError):
            await life.shutdown()
        assert app.close_calls == 1
        assert guard.released == 1
        assert life._scheduler_task.done()

    async def test_repeated_cancellations_no_orphans(self) -> None:
        order: list[str] = []
        guard = RecordingGuard(order)
        block = asyncio.Event()
        app = CountingApp(order, block=block)
        sched = FakeScheduler(order)
        life = DesktopLifecycle(
            keyed_settings(), guard,
            app_builder=lambda s: _ret(app),
            scheduler_builder=lambda a, s: sched,
        )
        await life.start()
        task = asyncio.ensure_future(life.shutdown())
        await asyncio.sleep(0.02)  # finalize bloqueado en app.close
        task.cancel()
        task.cancel()  # cancelaciones repetidas
        block.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert app.close_calls == 1 and guard.released == 1
        assert life._scheduler_task.done()  # sin scheduler huérfano


class TestShutdownCancelledWaitingStateLock:
    """El borde confirmado: `shutdown()` se cancela MIENTRAS espera
    `_state_lock`, retenido por un `start()` bloqueado en un `app_builder` lento.
    La protección contra cancelación empieza ANTES de esperar los locks, así que
    la limpieza NO se omite: el AppContext se cierra y el mutex se libera
    exactamente una vez, y la `CancelledError` se propaga AL FINAL."""

    @staticmethod
    def _blocked_start():
        order: list[str] = []
        guard = RecordingGuard(order)
        app = CountingApp(order)
        entered = asyncio.Event()
        build_gate = asyncio.Event()
        sched = {"created": 0}

        async def slow_builder(_settings):
            entered.set()
            await build_gate.wait()
            return app

        def sched_builder(_a, _s):
            sched["created"] += 1
            return FakeScheduler(order)

        life = DesktopLifecycle(
            keyed_settings(), guard,
            app_builder=slow_builder, scheduler_builder=sched_builder,
        )
        return life, guard, app, entered, build_gate, sched

    async def test_cancel_while_waiting_state_lock_still_cleans(self) -> None:
        life, guard, app, entered, build_gate, sched = self._blocked_start()
        boot = asyncio.ensure_future(life.start())
        await entered.wait()  # builder bloqueado; start retiene _state_lock
        assert life.state is LifecycleState.STARTING
        shut = asyncio.ensure_future(life.shutdown())
        await asyncio.sleep(0.01)  # shutdown queda esperando _state_lock
        shut.cancel()  # cancelación EXTERIOR mientras espera el lock
        await asyncio.sleep(0)  # se entrega y se ATRAPA la cancelación
        # NO terminó antes de la limpieza: sigue esperando el lock, sin cerrar.
        assert not shut.done()
        assert app.close_calls == 0
        build_gate.set()  # libera el builder -> start suelta el lock
        result = await boot
        with pytest.raises(asyncio.CancelledError):  # se propaga AL FINAL
            await shut
        assert shut.cancelled()
        # Arranque abortado (sin scheduler ni fachada) y limpieza completa.
        assert result.status == "closing"
        assert sched["created"] == 0
        assert life._facade is None
        assert life._scheduler_task is None
        assert app.close_calls == 1  # AppContext cerrado una vez
        assert guard.acquires == 1 and guard.released == 1  # mutex una vez
        assert life.state is LifecycleState.CLOSED
        assert life._shutdown_task.done()  # sin tarea protegida huérfana

    async def test_repeated_cancellations_while_waiting_state_lock(self) -> None:
        life, guard, app, entered, build_gate, sched = self._blocked_start()
        boot = asyncio.ensure_future(life.start())
        await entered.wait()
        shut = asyncio.ensure_future(life.shutdown())
        await asyncio.sleep(0.01)
        for _ in range(3):  # cancelaciones exteriores repetidas
            shut.cancel()
            await asyncio.sleep(0)
        assert not shut.done()
        assert app.close_calls == 0
        build_gate.set()
        result = await boot
        with pytest.raises(asyncio.CancelledError):
            await shut
        assert result.status == "closing"
        assert app.close_calls == 1  # una sola limpieza pese a N cancelaciones
        assert guard.acquires == 1 and guard.released == 1
        assert life.state is LifecycleState.CLOSED
        assert life._shutdown_task.done()

    async def test_two_concurrent_shutdowns_during_blocked_start(self) -> None:
        life, guard, app, entered, build_gate, sched = self._blocked_start()
        boot = asyncio.ensure_future(life.start())
        await entered.wait()
        s1 = asyncio.ensure_future(life.shutdown())
        s2 = asyncio.ensure_future(life.shutdown())  # segundo llamador
        await asyncio.sleep(0.01)  # ambos esperan la MISMA tarea de cierre
        build_gate.set()
        result = await boot
        results = await asyncio.gather(s1, s2)
        # Una sola limpieza: un solo cierre de AppContext y una liberación.
        assert results == [None, None]
        assert result.status == "closing"
        assert sched["created"] == 0
        assert app.close_calls == 1
        assert guard.acquires == 1 and guard.released == 1
        assert life.state is LifecycleState.CLOSED
        assert life._shutdown_task.done()


class TestDrainPending:
    async def test_drain_cancels_and_awaits(self) -> None:
        done: list[str] = []

        async def long_task():
            try:
                await asyncio.sleep(3600)
            except asyncio.CancelledError:
                done.append("cancelled")
                raise

        tasks = {asyncio.ensure_future(long_task()) for _ in range(3)}
        await asyncio.sleep(0)
        await drain_pending(tasks, asyncio.current_task())
        assert done == ["cancelled", "cancelled", "cancelled"]
        assert all(t.done() for t in tasks)  # sin huérfanas


class TestClosePolicy:
    def test_gate_always_quits(self) -> None:
        assert decide_window_close(gate_mode=True, tray_available=True) == "quit"
        assert decide_window_close(gate_mode=True, tray_available=False) == "quit"

    def test_app_hides_only_with_tray(self) -> None:
        assert decide_window_close(gate_mode=False, tray_available=True) == "hide"
        # Sin bandeja: cierre visible y seguro, jamás proceso invisible.
        assert decide_window_close(gate_mode=False, tray_available=False) == "quit"
