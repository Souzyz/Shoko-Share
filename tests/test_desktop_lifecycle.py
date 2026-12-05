"""C4 — Lifecycle Desktop (sin interfaz visual).

Gate previo (sin clave no se abre nada), single-instance inyectable (una
segunda instancia no crea AppContext), cierre coordinado cuya limpieza una
cancelación no puede omitir, cero tareas huérfanas, la CLI no usa el mutex, y
el scheduler externo sigue siendo compatible. Sin red, sin toast real.
"""

from __future__ import annotations

import asyncio
import inspect
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import SecretStr

from asuna.config.settings import (
    AsunaSettings,
    LlmSettings,
    NotificationsSettings,
    PathsSettings,
)
from asuna.interfaces.desktop.lifecycle import (
    DesktopLifecycle,
    GateState,
    check_master_key,
)
from asuna.interfaces.desktop.single_instance import InMemoryGuard
from asuna.security.secrets import generate_master_key

PERSONA_FILES = {
    "principios.md": "# Principios\nSoy ASUNA.",
    "comunicacion.md": "# Comunicación\nClara.",
    "preferencias.yaml": "idioma:\n  principal: es-MX\n",
    "limites.md": "# Límites\nNo invento.",
}


def guard(registry: set[str] | None = None) -> InMemoryGuard:
    return InMemoryGuard(registry if registry is not None else set())


class RecordingGuard:
    def __init__(self, order: list[str]) -> None:
        self.order = order
        self.acquired = False

    def acquire(self) -> bool:
        self.acquired = True
        return True

    def release(self) -> None:
        if self.acquired:
            self.order.append("guard_release")
            self.acquired = False


class FakeApp:
    def __init__(self, order: list[str], release: asyncio.Event | None = None) -> None:
        self._order = order
        self._release = release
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
        if self._release is not None:
            await self._release.wait()
        self._order.append("app_close")


class FakeScheduler:
    def __init__(self, order: list[str]) -> None:
        self._order = order
        self.ran = False

    async def run_forever(self, stop: asyncio.Event) -> None:
        self.ran = True
        await stop.wait()

    async def aclose(self) -> None:
        self._order.append("scheduler_aclose")

    def avisos_backend(self):  # noqa: ANN201 - declaración EXPLÍCITA (C9)
        from asuna.interfaces.presentation.runtime import AvisosBackend

        return AvisosBackend.CONFIGURADO


def _no_settings() -> AsunaSettings:
    """Settings sin clave maestra (Gate cerrado)."""
    return AsunaSettings(master_key=None, master_key_file=None)


# ---------------------------------------------------------------------------
# Gate
# ---------------------------------------------------------------------------


class TestGate:
    def test_missing_key_is_gate_missing(self) -> None:
        assert check_master_key(_no_settings()) is GateState.KEY_MISSING

    def test_valid_key_is_ready(self) -> None:
        settings = AsunaSettings(master_key=SecretStr(generate_master_key()))
        assert check_master_key(settings) is GateState.READY

    async def test_no_key_does_not_open_anything(self) -> None:
        opened = {"app": False, "scheduler": False}

        async def spy_builder(settings):
            opened["app"] = True
            return FakeApp([])

        def spy_scheduler(app, settings):
            opened["scheduler"] = True
            return FakeScheduler([])

        g = guard()
        life = DesktopLifecycle(
            _no_settings(), g,
            app_builder=spy_builder, scheduler_builder=spy_scheduler,
        )
        result = await life.start()
        assert result.status == "gate"
        assert result.gate is GateState.KEY_MISSING
        # Nada se abrió (ni Database/proveedor ni scheduler).
        assert opened == {"app": False, "scheduler": False}
        # El candado se liberó (no arrancamos).
        assert g.acquire() is True


# ---------------------------------------------------------------------------
# Single instance
# ---------------------------------------------------------------------------


class TestSingleInstance:
    async def test_second_instance_does_not_create_appcontext(self) -> None:
        registry: set[str] = set()
        order: list[str] = []
        settings = AsunaSettings(master_key=SecretStr(generate_master_key()))

        built = {"count": 0}

        async def builder(_settings):
            built["count"] += 1
            return FakeApp(order)

        def sched(app, _settings):
            return FakeScheduler(order)

        first = DesktopLifecycle(
            settings, guard(registry),
            app_builder=builder, scheduler_builder=sched,
        )
        second = DesktopLifecycle(
            settings, guard(registry),
            app_builder=builder, scheduler_builder=sched,
        )
        r1 = await first.start()
        assert r1.status == "ready"
        r2 = await second.start()
        assert r2.status == "already_running"
        # La segunda NO construyó AppContext.
        assert built["count"] == 1
        await first.shutdown()

    async def test_release_allows_reacquire(self) -> None:
        registry: set[str] = set()
        settings = AsunaSettings(master_key=SecretStr(generate_master_key()))
        order: list[str] = []

        async def builder(_s):
            return FakeApp(order)

        life = DesktopLifecycle(
            settings, guard(registry),
            app_builder=builder, scheduler_builder=lambda a, s: FakeScheduler(order),
        )
        assert (await life.start()).status == "ready"
        await life.shutdown()
        # Tras el cierre, el candado quedó libre para una instancia nueva.
        again = DesktopLifecycle(
            settings, guard(registry),
            app_builder=builder, scheduler_builder=lambda a, s: FakeScheduler(order),
        )
        assert (await again.start()).status == "ready"
        await again.shutdown()


# ---------------------------------------------------------------------------
# Cierre coordinado
# ---------------------------------------------------------------------------


class TestShutdown:
    async def test_order_and_no_orphans(self) -> None:
        settings = AsunaSettings(master_key=SecretStr(generate_master_key()))
        order: list[str] = []
        rec = RecordingGuard(order)
        app = FakeApp(order)
        sched = FakeScheduler(order)
        life = DesktopLifecycle(
            settings, rec,
            app_builder=lambda s: _ret(app),
            scheduler_builder=lambda a, s: sched,
        )
        await life.start()
        # Una tarea de chat con referencia fuerte.
        async def chat():
            await asyncio.sleep(3600)
        chat_task = asyncio.ensure_future(chat())
        life.track_chat_task(chat_task)

        await life.shutdown()
        # Orden: scheduler → app → guard.
        assert order == ["scheduler_aclose", "app_close", "guard_release"]
        # Sin huérfanas: scheduler y chat terminados.
        assert life._scheduler_task.done()
        assert chat_task.done()

    async def test_cancellation_does_not_skip_cleanup(self) -> None:
        settings = AsunaSettings(master_key=SecretStr(generate_master_key()))
        order: list[str] = []
        rec = RecordingGuard(order)
        release = asyncio.Event()
        app = FakeApp(order, release=release)
        sched = FakeScheduler(order)
        life = DesktopLifecycle(
            settings, rec,
            app_builder=lambda s: _ret(app),
            scheduler_builder=lambda a, s: sched,
        )
        await life.start()

        task = asyncio.ensure_future(life.shutdown())
        # Deja avanzar hasta que _finalize se bloquee en app.close.
        await asyncio.sleep(0.02)
        task.cancel()  # cancelación exterior mientras la limpieza corre
        release.set()  # deja terminar la limpieza protegida
        with pytest.raises(asyncio.CancelledError):
            await task
        # La limpieza NO se omitió pese a la cancelación.
        assert "app_close" in order and "guard_release" in order
        assert order.index("app_close") < order.index("guard_release")


# ---------------------------------------------------------------------------
# CLI y scheduler externo
# ---------------------------------------------------------------------------


class TestCliUnaffected:
    def test_cli_does_not_use_mutex(self) -> None:
        from asuna.interfaces.cli import main as cli_main

        src = inspect.getsource(cli_main)
        assert "SingleInstanceGuard" not in src
        assert "WindowsMutexGuard" not in src
        assert "DesktopLifecycle" not in src


# ---------------------------------------------------------------------------
# Integración real: build_app + scheduler in-process + fachada
# ---------------------------------------------------------------------------


class TestRealIntegration:
    async def test_start_facade_and_clean_shutdown(self, tmp_path: Path) -> None:
        persona = tmp_path / "persona"
        persona.mkdir()
        for name, content in PERSONA_FILES.items():
            (persona / name).write_text(content, encoding="utf-8")
        settings = AsunaSettings(
            master_key=SecretStr(generate_master_key()),
            llm=LlmSettings(provider="fake"),
            paths=PathsSettings(data_dir=tmp_path / "data", persona_dir=persona),
            notifications=NotificationsSettings(backend="console"),
        )
        life = DesktopLifecycle(settings, guard())  # scheduler real (consola)
        result = await life.start()
        try:
            assert result.status == "ready"
            facade = result.facade
            today = await facade.get_today()
            assert today.vacio is True
            assert "tranquila" in today.linea_contexto  # sin recordatorios
            status = await facade.get_status()
            assert status.cifrado_protegido is True
            # El scheduler in-process está corriendo sobre la misma Database.
            assert life._scheduler_task is not None
            assert not life._scheduler_task.done()
        finally:
            await life.shutdown()
        assert life._scheduler_task.done()
        assert life._app.db.closed is True


async def _ret(value):
    return value


class TestRuntimeStatusSource:
    """C9.3: el lifecycle DEMUESTRA vigilancia y backend estructuralmente y
    emite RUNTIME_STATE_CHANGED solo ante una terminación inesperada."""

    def _life(self, sched=None, order=None):  # noqa: ANN001
        from asuna.interfaces.presentation.runtime import AvisosBackend

        order = order if order is not None else []
        settings = AsunaSettings(master_key=SecretStr(generate_master_key()))

        class _Runner(FakeScheduler):
            def __init__(self, gate: asyncio.Event) -> None:
                super().__init__(order)
                self._gate = gate

            async def run_forever(self, stop: asyncio.Event) -> None:
                self.ran = True
                await self._gate.wait()

        gate = asyncio.Event()
        runner = sched if sched is not None else _Runner(gate)
        life = DesktopLifecycle(
            settings, guard(),
            app_builder=lambda s: _ret(FakeApp(order)),
            scheduler_builder=lambda a, s: runner,
        )
        return life, runner, gate, AvisosBackend

    async def test_activa_y_configurado_en_ready(self) -> None:
        from asuna.interfaces.presentation.runtime import VigilanciaEstado

        life, _runner, gate, AvisosBackend = self._life()
        assert (await life.start()).status == "ready"
        assert life.vigilancia_estado() is VigilanciaEstado.ACTIVA
        assert life.avisos_backend() is AvisosBackend.CONFIGURADO
        gate.set()
        await life.shutdown()

    async def test_desconocida_fuera_de_ready(self) -> None:
        from asuna.interfaces.presentation.runtime import VigilanciaEstado

        life, _runner, gate, AvisosBackend = self._life()
        # IDLE: sin arrancar.
        assert life.vigilancia_estado() is VigilanciaEstado.DESCONOCIDA
        assert life.avisos_backend() is AvisosBackend.DESCONOCIDO
        assert (await life.start()).status == "ready"
        gate.set()
        await life.shutdown()
        # CLOSED: tras el cierre, jamás afirmaciones.
        assert life.vigilancia_estado() is VigilanciaEstado.DESCONOCIDA
        assert life.avisos_backend() is AvisosBackend.DESCONOCIDO

    async def test_muerte_inesperada_detenida_y_un_evento(self) -> None:
        from asuna.interfaces.presentation.events import EventKind
        from asuna.interfaces.presentation.runtime import VigilanciaEstado

        life, _runner, gate, _ = self._life()
        assert (await life.start()).status == "ready"
        emitted: list[object] = []
        life.events.subscribe(
            EventKind.RUNTIME_STATE_CHANGED, emitted.append
        )
        gate.set()          # la tarea TERMINA sin que nadie pidiera parar
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert life.vigilancia_estado() is VigilanciaEstado.DETENIDA
        assert len(emitted) == 1          # exactamente UNA transición real
        await life.shutdown()
        assert len(emitted) == 1          # el cierre no duplica el evento

    async def test_parada_pedida_sin_evento(self) -> None:
        from asuna.interfaces.presentation.events import EventKind

        # FakeScheduler real: su run_forever espera `stop` y termina al cierre.
        life, _runner, _gate, _ = self._life(sched=FakeScheduler([]))
        assert (await life.start()).status == "ready"
        emitted: list[object] = []
        life.events.subscribe(
            EventKind.RUNTIME_STATE_CHANGED, emitted.append
        )
        await life.shutdown()   # stop.set() + _close_requested
        assert emitted == []    # parada PEDIDA: jamás evento

    async def test_tarea_falla_sin_never_retrieved(self, caplog) -> None:  # noqa: ANN001
        import logging

        from asuna.interfaces.presentation.events import EventKind

        class _Boom(FakeScheduler):
            async def run_forever(self, stop: asyncio.Event) -> None:
                raise RuntimeError("TRAMPA-scheduler-privada")

        life, _r, _g, _ = self._life(sched=_Boom([]))
        emitted: list[object] = []
        life.events.subscribe(
            EventKind.RUNTIME_STATE_CHANGED, emitted.append
        )
        with caplog.at_level(logging.ERROR):
            assert (await life.start()).status == "ready"
            await asyncio.sleep(0)
            await asyncio.sleep(0)
        assert len(emitted) == 1
        # Solo el TIPO seguro; jamás el mensaje privado.
        assert "RuntimeError" in caplog.text
        assert "TRAMPA-scheduler-privada" not in caplog.text
        # El cierre PROPAGA el primer error operativo tras limpiar (contrato
        # existente del lifecycle); sin evento duplicado.
        with pytest.raises(RuntimeError):
            await life.shutdown()
        assert len(emitted) == 1

    async def test_termina_de_inmediato_tolerado(self) -> None:
        from asuna.interfaces.presentation.events import EventKind
        from asuna.interfaces.presentation.runtime import VigilanciaEstado

        class _Instant(FakeScheduler):
            async def run_forever(self, stop: asyncio.Event) -> None:
                return  # termina inmediatamente después de crearse

        life, _r, _g, _ = self._life(sched=_Instant([]))
        emitted: list[object] = []
        life.events.subscribe(
            EventKind.RUNTIME_STATE_CHANGED, emitted.append
        )
        assert (await life.start()).status == "ready"
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert life.vigilancia_estado() is VigilanciaEstado.DETENIDA
        assert len(emitted) == 1
        await life.shutdown()
        assert len(emitted) == 1  # sin duplicados en el cierre

    async def test_facade_recibe_runtime_source(self) -> None:
        from asuna.interfaces.presentation.runtime import VigilanciaEstado

        life, _runner, gate, _ = self._life()
        result = await life.start()
        assert result.status == "ready"
        # La fachada transporta la vigilancia REAL del lifecycle (sin fakes).
        # FakeApp.budget no tiene snapshot: solo comprobamos el transporte
        # directo del puerto, no get_status completo.
        assert result.facade._runtime is life  # inyección explícita
        assert (
            result.facade._vigilancia_runtime() is VigilanciaEstado.ACTIVA
        )
        gate.set()
        await life.shutdown()
