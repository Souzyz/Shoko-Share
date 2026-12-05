"""Lifecycle del proceso Desktop (C4), agnóstico del framework.

Posee el `AppContext`, el scheduler IN-PROCESS (que comparte la misma
`Database`), el candado de una sola instancia y el cierre coordinado y
protegido contra cancelación. La shell visual (C5) maneja este objeto; aquí no
hay Qt.

Orden estricto de arranque: candado de instancia → Gate de clave (sin abrir
DB/proveedor/scheduler ni cargar datos) → build_app → scheduler in-process →
fachada.

Orden estricto de cierre (la coordinación con `start()` Y los pasos 1–6 corren
en UNA tarea protegida con `asyncio.shield`; una cancelación exterior no los
omite, ni siquiera si llega mientras se esperan los locks): 1) bloquear
Commands, 2) purgar DTOs sensibles, 3) detener y esperar scheduler, 4) cancelar
y esperar chats, 5) cerrar AppContext, 6) liberar el candado, 7) (la UI cierra
Qt).

Fuera del MVP: restauración Desktop (aplazada a MVP+1) e inicio con Windows.
Las rutas `data/` se conservan intactas.
"""

from __future__ import annotations

import asyncio
import enum
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Protocol

from asuna.app import AppContext, build_app
from asuna.config.settings import AsunaSettings
from asuna.shutdown_trace import hito
from asuna.interfaces.desktop.single_instance import SingleInstanceGuard
from asuna.interfaces.presentation.events import EventBus, EventKind
from asuna.interfaces.presentation.facade import PresentationFacade
from asuna.interfaces.presentation.runtime import (
    AvisosBackend,
    VigilanciaEstado,
)
from asuna.security.secrets import (
    InvalidMasterKeyError,
    MasterKey,
    MissingMasterKeyError,
    load_master_key,
    resolve_master_key,
)

logger = logging.getLogger(__name__)


def _accepts_master_key(builder: object) -> bool:
    """¿El builder acepta la clave fijada del boot (parámetro `master_key` o
    `**kwargs`)? Permite pasar la clave EXACTA al builder real sin romper los
    builders falsos de un solo argumento (compatibilidad con pruebas)."""
    import inspect

    try:
        params = inspect.signature(builder).parameters
    except (TypeError, ValueError):
        return False
    if "master_key" in params:
        return True
    return any(
        p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
    )


def emit_reminders_if_changed(events: EventBus | None, result) -> None:
    """Puente scheduler → UI: emite `REMINDERS_CHANGED` en el bus compartido SOLO
    si la pasada mutó estado real. Sin payload (jamás contenido). Los errores de
    subscriptor los aísla el propio `EventBus`; una entrega real nunca se vuelve
    fallo aquí."""
    from asuna.scheduler.service import pass_changed

    if events is not None and pass_changed(result):
        events.emit(EventKind.REMINDERS_CHANGED)


class GateState(enum.Enum):
    READY = "ready"
    KEY_MISSING = "key_missing"
    KEY_INVALID = "key_invalid"


def check_master_key(settings: AsunaSettings) -> GateState:
    """Precheck del Gate: resuelve la clave maestra SIN abrir la Database, sin
    crear el proveedor, sin iniciar el scheduler y sin cargar datos. Solo lee la
    configuración local. Nunca pide pegar la clave en la app."""
    try:
        load_master_key(settings)
    except MissingMasterKeyError:
        return GateState.KEY_MISSING
    except InvalidMasterKeyError:
        return GateState.KEY_INVALID
    return GateState.READY


class LifecycleState(enum.Enum):
    """Estados explícitos del proceso Desktop. `start` y `shutdown` se coordinan
    sobre estos estados para que jamás se atraviesen de forma insegura."""

    IDLE = "idle"          # inicial (aún no arrancado)
    GATED = "gated"        # tras un gate: re-arrancable (nada abierto)
    STARTING = "starting"  # arranque en curso (build_app puede bloquear)
    READY = "ready"        # arrancado; fachada disponible
    CLOSING = "closing"    # cierre en curso
    CLOSED = "closed"      # cerrado; jamás re-arranca


@dataclass
class StartResult:
    # "ready" | "already_running" | "gate" | "closing" | "closed"
    status: str
    facade: PresentationFacade | None = None
    gate: GateState | None = None


class SchedulerRunner(Protocol):
    async def run_forever(self, stop: asyncio.Event) -> None: ...

    async def aclose(self) -> None: ...

    def avisos_backend(self) -> AvisosBackend:
        """Declaración EXPLÍCITA del backend de notificaciones: CONFIGURADO
        solo si el runner construyó realmente su adaptador. Jamás afirma
        entrega. Todo runner (real o falso) DEBE declararlo; prohibido
        inferirlo con getattr/isinstance/nombre de clase/«runner no None»."""
        ...


class _DefaultSchedulerRunner:
    """Scheduler in-process real sobre la Database del AppContext (una conexión,
    un hilo: todo serializado). Cierra su adaptador de notificaciones al final."""

    def __init__(
        self,
        app: AppContext,
        settings: AsunaSettings,
        events: EventBus | None = None,
        master_key: MasterKey | None = None,
    ) -> None:
        from asuna.interfaces.notifications.factory import (
            build_notification_adapter,
        )
        from asuna.scheduler.service import SchedulerService
        from asuna.security.crypto import FieldCrypto
        from asuna.storage.repos.job_runs import JobRunsRepo
        from asuna.storage.repos.reminders import RemindersRepo

        # Bus compartido para el puente scheduler → UI (mismo que la fachada).
        self._events = events
        # La clave ya está garantizada por el Gate. Con `master_key` fijado usa
        # esa clave EXACTA del boot (no relee el archivo); sin él, la resuelve.
        key = master_key.material() if master_key is not None else load_master_key(settings)
        self._adapter = build_notification_adapter(settings.notifications)
        self._service = SchedulerService(
            RemindersRepo(app.db),
            JobRunsRepo(app.db),
            FieldCrypto(key),
            self._adapter,
            timezone_name=settings.timezone,
            lease_seconds=settings.scheduler.lease_seconds,
            max_attempts=settings.scheduler.max_attempts,
            poll_cap_s=settings.scheduler.poll_cap_s,
            show_content=settings.notifications.show_content,
        )

    async def run_forever(self, stop: asyncio.Event) -> None:
        await self._service.run_forever(stop, on_pass=self._on_pass)

    def _on_pass(self, result) -> None:
        emit_reminders_if_changed(self._events, result)

    async def aclose(self) -> None:
        await self._adapter.close()

    def avisos_backend(self) -> AvisosBackend:
        # CONFIGURADO porque este runner CONSTRUYÓ realmente su adaptador en
        # __init__ (si la construcción falla, el runner no existe). Jamás
        # afirma que una notificación aparezca o se entregue.
        return AvisosBackend.CONFIGURADO


class DesktopLifecycle:
    def __init__(
        self,
        settings: "AsunaSettings | Callable[[], AsunaSettings]",
        guard: SingleInstanceGuard,
        *,
        app_builder: Callable[[AsunaSettings], Awaitable[AppContext]] = build_app,
        scheduler_builder: Callable[
            [AppContext, AsunaSettings], SchedulerRunner
        ] | None = None,
        on_locked: Callable[[], None] | None = None,
    ) -> None:
        # `settings` puede ser una instancia (fija) o una FÁBRICA (llamable):
        # con fábrica, cada `start()` RE-LEE la configuración/clave, de modo que
        # un Reintentar del Gate detecte una clave recién colocada. La app pasa
        # `AsunaSettings` (la clase) como fábrica.
        if callable(settings) and not isinstance(settings, AsunaSettings):
            self._settings_source: Callable[[], AsunaSettings] = settings
        else:
            self._settings_source = lambda: settings  # type: ignore[return-value]
        # No se llama la fábrica en __init__ (no consume una fábrica de un solo
        # uso): `start()` re-lee la configuración cada vez.
        self._settings: AsunaSettings | None = (
            settings if isinstance(settings, AsunaSettings) else None
        )
        self._guard = guard
        self._app_builder = app_builder
        # Hook que corre UNA vez adquirido el mutex y ANTES de leer Settings o
        # el Gate: la capa Qt lo usa para arrancar el logging de etapa 1 e
        # instalar la Persona SOLO tras ganar el candado (una segunda instancia
        # nunca lo ejecuta ⇒ cero efectos persistentes antes del mutex).
        self._on_locked = on_locked
        # Redactor de etapa 2 con la clave maestra EXACTA resuelta en este boot.
        # Privado: no hay propiedad/DTO/repr que exponga la clave; solo se
        # entrega el Redactor (que la guarda internamente).
        self._stage2_redactor: "Redactor | None" = None
        # Clave maestra FIJADA del arranque actual: se resuelve UNA vez tras el
        # mutex y la comparten AppContext, scheduler y Redactor. Privada: nunca
        # se expone por propiedad, DTO ni repr. Un reintento la vuelve a resolver.
        self._boot_key: MasterKey | None = None
        # Bus de eventos ÚNICO del proceso Desktop: lo comparten la fachada, el
        # runner del scheduler (puente) y los controladores. Existe desde el
        # __init__, antes que scheduler y fachada: sin ventana de carrera.
        self._events = EventBus()
        self._scheduler_builder = (
            scheduler_builder
            if scheduler_builder is not None
            else (
                lambda app, settings, master_key=None: _DefaultSchedulerRunner(
                    app, settings, events=self._events, master_key=master_key
                )
            )
        )
        self._app: AppContext | None = None
        self._facade: PresentationFacade | None = None
        self._scheduler: SchedulerRunner | None = None
        self._scheduler_stop: asyncio.Event | None = None
        self._scheduler_task: asyncio.Task | None = None
        self._chat_tasks: set[asyncio.Task] = set()
        self._state = LifecycleState.IDLE
        # Progreso del cierre (para reintentar de forma segura tras un fallo
        # parcial): cada recurso se cierra a lo sumo una vez.
        self._scheduler_awaited = False
        self._adapter_closed = False
        self._app_closed = False
        self._guard_released = False
        # `_state_lock` serializa arranques Y coordina start/shutdown: jamás dos
        # boots simultáneos ni un start que se cruce con el cierre. `_close_lock`
        # serializa (y hace reintentable) el cierre. `_close_requested` avisa a
        # un start en curso que aborte antes de tocar scheduler/fachada.
        self._state_lock = asyncio.Lock()
        self._close_lock = asyncio.Lock()
        self._close_requested = False
        # Tarea ÚNICA de cierre: se crea en el primer `shutdown()` y la comparten
        # los llamadores concurrentes (la limpieza corre una sola vez). Se
        # protege con shield para que una cancelación exterior NO la aborte,
        # tampoco mientras espera `_close_lock`/`_state_lock`.
        self._shutdown_task: asyncio.Task | None = None

    @property
    def facade(self) -> PresentationFacade | None:
        return self._facade

    @property
    def settings(self) -> "AsunaSettings | None":
        """Settings RESUELTOS del último arranque (None antes del primer start).
        Solo lectura, para que la capa Qt reconfigure el logging de etapa 2 con
        la configuración y la clave reales tras un boot exitoso."""
        return self._settings

    def stage2_redactor(self) -> "Redactor | None":
        """Redactor de etapa 2 con la clave maestra EXACTA capturada en el boot.
        None si aún no hubo un arranque exitoso. Entrega el Redactor (que guarda
        la clave internamente), NUNCA la clave: no hay accesor público al valor.
        La etapa 2 lo usa sin volver a leer la clave ni el archivo tras el boot."""
        return self._stage2_redactor

    @property
    def events(self) -> EventBus:
        """Bus compartido (fachada + puente scheduler + controladores)."""
        return self._events

    @property
    def state(self) -> LifecycleState:
        return self._state

    def track_ui_task(self, task: asyncio.Task) -> None:
        """Frontera CANÓNICA de tareas de la interfaz (chat, recordatorios, …):
        referencia FUERTE (sin huérfanas); el cierre las cancela y espera."""
        self._chat_tasks.add(task)
        task.add_done_callback(self._chat_tasks.discard)

    def track_chat_task(self, task: asyncio.Task) -> None:
        """Alias COMPATIBLE de `track_ui_task` (conservado para el chat)."""
        self.track_ui_task(task)

    async def start(self) -> StartResult:
        """Arranca (o reintenta) el proceso. Serializado sobre `_state_lock`:
        dos arranques simultáneos nunca corren a la vez, y un start jamás se
        cruza con un cierre. Re-llamable tras 'gate' (nada quedó abierto). Tras
        CLOSED devuelve 'closed' SIN adquirir recursos: nunca reabre ASUNA."""
        if self._state in (LifecycleState.CLOSING, LifecycleState.CLOSED):
            return StartResult(status="closed")
        async with self._state_lock:
            # Re-comprobar bajo el lock: un cierre pudo ganar la carrera.
            if (
                self._close_requested
                or self._state in (LifecycleState.CLOSING, LifecycleState.CLOSED)
            ):
                return StartResult(status="closed")
            self._state = LifecycleState.STARTING
            # 1. Candado de una sola instancia ANTES de abrir Database/
            #    proveedor/scheduler. Una segunda instancia no crea AppContext.
            if not self._guard.acquire():
                self._state = LifecycleState.IDLE
                return StartResult(status="already_running")
            self._guard_released = False
            try:
                # 1b. Hook post-mutex (logging de etapa 1 + Persona de fábrica):
                #     corre SOLO con el candado ya adquirido y ANTES de leer
                #     Settings/Gate. Una segunda instancia jamás llega aquí.
                if self._on_locked is not None:
                    self._on_locked()
                # 2. Gate: RE-LEE la configuración/clave (un Reintentar detecta
                #    una clave recién colocada) y decide. La clave maestra se
                #    resuelve y valida EXACTAMENTE UNA VEZ aquí y se FIJA en
                #    `self._boot_key`: esa misma instancia la comparten
                #    AppContext, scheduler y Redactor, y ninguno vuelve a leer el
                #    archivo durante este arranque. Un reintento re-resuelve todo.
                self._settings = self._settings_source()
                self._boot_key = None
                try:
                    self._boot_key = resolve_master_key(self._settings)
                except MissingMasterKeyError:
                    self._release_guard_once()
                    self._state = LifecycleState.GATED
                    return StartResult(status="gate", gate=GateState.KEY_MISSING)
                except InvalidMasterKeyError:
                    self._release_guard_once()
                    self._state = LifecycleState.GATED
                    return StartResult(status="gate", gate=GateState.KEY_INVALID)
                # 3. build_app (Database + proveedor + servicios). PUEDE bloquear.
                #    Recibe la clave FIJADA si su firma la acepta (el build_app
                #    real la acepta; los builders falsos de un argumento no).
                if _accepts_master_key(self._app_builder):
                    self._app = await self._app_builder(
                        self._settings, master_key=self._boot_key
                    )
                else:
                    self._app = await self._app_builder(self._settings)
                # 3b. ¿Se pidió cerrar durante el builder? Entonces NO se inicia
                #     el scheduler ni se crea la fachada; el AppContext ya
                #     construido y el candado quedan para que `shutdown` los
                #     cierre/libere exactamente una vez.
                if self._close_requested:
                    self._state = LifecycleState.CLOSING
                    return StartResult(status="closing")
                # 3c. Redactor de etapa 2 desde la clave FIJADA del boot
                #     (`self._boot_key`), sin releer el archivo. Si la clave del
                #     archivo cambia DESPUÉS, se sigue redactando la clave
                #     realmente usada por AppContext, scheduler y este Redactor.
                from asuna.logging_bootstrap import build_redactor

                self._stage2_redactor = build_redactor(
                    self._settings, master_key=self._boot_key
                )
                # 4. Scheduler in-process (comparte AppContext.db).
                self._start_scheduler()
                # 5. Fachada de presentación sobre el bus COMPARTIDO (mismo que
                #    el puente del scheduler y los controladores Desktop).
                self._facade = PresentationFacade.from_app(
                    self._app, events=self._events, runtime_source=self
                )
                self._state = LifecycleState.READY
                return StartResult(status="ready", facade=self._facade)
            except BaseException:
                # Fallo de arranque: se libera el candado y se cierra lo abierto;
                # el estado pasa a CLOSED (no re-arranca).
                await self._emergency_cleanup()
                self._state = LifecycleState.CLOSED
                raise

    def _release_guard_once(self) -> None:
        if not self._guard_released:
            self._guard.release()
            self._guard_released = True

    # ------------------------------------------------------------------
    # RuntimeStatusSource (C9): lecturas puras del estado en memoria.
    # ------------------------------------------------------------------

    def vigilancia_estado(self) -> VigilanciaEstado:
        """Vigilancia DEMOSTRADA estructuralmente: la tarea real del scheduler.
        ACTIVA = creada y viva; DETENIDA = terminó/cancelada sin que se pidiera
        parar; DESCONOCIDA = arranque/cierre o sin fuente válida. Jamás texto,
        excepciones ni base de datos."""
        if self._state is not LifecycleState.READY:
            return VigilanciaEstado.DESCONOCIDA
        task = self._scheduler_task
        if task is None:
            return VigilanciaEstado.DESCONOCIDA
        if not task.done():
            return VigilanciaEstado.ACTIVA
        stop = self._scheduler_stop
        if stop is not None and stop.is_set():
            return VigilanciaEstado.DESCONOCIDA  # parada PEDIDA (no un fallo)
        return VigilanciaEstado.DETENIDA

    def avisos_backend(self) -> AvisosBackend:
        """Backend de avisos TRANSPORTADO de la declaración explícita del
        runner, y solo cuando el estado del lifecycle permite afirmarlo. Tras
        cierre o arranque incompleto: DESCONOCIDO."""
        if self._state is not LifecycleState.READY or self._scheduler is None:
            return AvisosBackend.DESCONOCIDO
        return self._scheduler.avisos_backend()

    def _start_scheduler(self) -> None:
        assert self._app is not None
        # El scheduler recibe la clave FIJADA del boot si su firma la acepta (el
        # runner real la acepta; los builders falsos de dos argumentos no), de
        # modo que cifre/descifre con la MISMA clave que AppContext, sin releer.
        if _accepts_master_key(self._scheduler_builder):
            self._scheduler = self._scheduler_builder(
                self._app, self._settings, master_key=self._boot_key
            )
        else:
            self._scheduler = self._scheduler_builder(self._app, self._settings)
        self._scheduler_stop = asyncio.Event()
        task = asyncio.ensure_future(
            self._scheduler.run_forever(self._scheduler_stop)
        )
        self._scheduler_task = task
        # RUNTIME_STATE_CHANGED: transición REAL (terminación inesperada de la
        # tarea). Conectado EXACTAMENTE una vez a la tarea creada; jamás un
        # temporizador ni una sonda. Tolera que la tarea termine de inmediato.
        task.add_done_callback(self._on_scheduler_task_done)

    def _on_scheduler_task_done(self, task: "asyncio.Task[None]") -> None:
        # Consumir SIEMPRE el resultado (sin «Task exception was never
        # retrieved»), registrando a lo sumo el TIPO seguro; jamás contenido.
        if task.cancelled():
            error_type: str | None = "CancelledError"
        else:
            error = task.exception()
            error_type = None if error is None else type(error).__name__
        stop = self._scheduler_stop
        expected = (
            self._close_requested
            or (stop is not None and stop.is_set())
            or self._state in (LifecycleState.CLOSING, LifecycleState.CLOSED)
        )
        if expected:
            return  # parada pedida / cierre / limpieza de emergencia: sin evento
        logger.error(
            "La tarea del scheduler terminó inesperadamente (%s).",
            error_type if error_type is not None else "sin error",
        )
        self._events.emit(EventKind.RUNTIME_STATE_CHANGED)

    async def _emergency_cleanup(self) -> None:
        # Limpieza best-effort ante un fallo de arranque: intenta cerrar TODO
        # lo abierto aunque un paso falle, y libera el candado. No propaga
        # errores secundarios (el fallo original de start() ya se propaga).
        await self._stop_scheduler(swallow=True)
        await self._cancel_chat_tasks()
        if self._app is not None and not self._app_closed:
            try:
                await self._app.close()
            except BaseException:  # noqa: BLE001
                pass
            self._app_closed = True
        self._release_guard_once()

    async def _stop_scheduler(self, *, swallow: bool) -> None:
        """Detiene y espera el scheduler y cierra su adaptador, cada sub-paso a
        lo sumo una vez. Con `swallow=True` traga errores (limpieza de
        arranque); con `swallow=False` propaga el PRIMER error operativo tras
        intentar ambos sub-pasos."""
        first: BaseException | None = None
        if self._scheduler_stop is not None:
            hito("scheduler.stop_set.inicio")
            self._scheduler_stop.set()
            hito("scheduler.stop_set.fin")
        if self._scheduler_task is not None and not self._scheduler_awaited:
            hito("scheduler.espera_tarea.inicio")
            try:
                await self._scheduler_task
            except asyncio.CancelledError:
                pass
            except BaseException as error:  # noqa: BLE001
                first = first or error
            self._scheduler_awaited = True
            hito("scheduler.espera_tarea.fin")
        if self._scheduler is not None and not self._adapter_closed:
            hito("scheduler.adapter.inicio")
            try:
                await self._scheduler.aclose()
            except BaseException as error:  # noqa: BLE001 - incl. CancelledError
                # Un CancelledError interno del adapter NO debe abortar el resto
                # de la limpieza: se registra y se propaga al final.
                first = first or error
            else:
                self._adapter_closed = True
            hito("scheduler.adapter.fin")
        if first is not None and not swallow:
            raise first

    async def shutdown(self) -> None:
        """Cierre coordinado y ROBUSTO, serializado con `start()` vía el estado.

        TODA la coordinación (adquirir `_close_lock`, sincronizar con un start
        en curso sobre `_state_lock`) Y la limpieza de 6 pasos corren en UNA
        tarea protegida con `asyncio.shield`. La protección empieza ANTES de
        esperar los locks: por eso una cancelación exterior que llegue mientras
        `shutdown()` está bloqueado esperando `_state_lock` (retenido por un
        `start()` atascado en un `app_builder` lento) ya NO omite el cierre. Se
        recuerda y se propaga AL FINAL, nunca antes de cerrar el AppContext y
        liberar el candado.

        Cada recurso se intenta aunque otro falle (incluido un CancelledError
        INTERNO de scheduler/adapter); se conserva y propaga la cancelación
        exterior (prioridad) o el PRIMER error interno, siempre TRAS completar la
        limpieza. Varios llamadores concurrentes comparten la MISMA tarea: la
        limpieza (y el cierre del AppContext y la liberación del candado) corre
        exactamente una vez. Reintentable: un cierre parcialmente fallido
        reintenta solo lo que falta. Éxito repetido es no-op. Tras el cierre,
        `start()` no reabre ASUNA."""
        hito("lifecycle.shutdown.entrada")
        try:
            if self._state is LifecycleState.CLOSED:
                return
            # Avisa a un start en curso que aborte antes de tocar scheduler/
            # fachada. Sin `await` entre leer y crear la tarea: comprobación y
            # creación son atómicas, así los llamadores concurrentes comparten
            # UNA sola tarea.
            self._close_requested = True
            task = self._shutdown_task
            if task is None or task.done():
                task = asyncio.ensure_future(self._run_shutdown())
                self._shutdown_task = task
            # La tarea NUNCA se cancela desde aquí: el shield la protege de
            # nuestra propia cancelación. Una CancelledError exterior se
            # recuerda y se reintenta el await hasta que la limpieza concluye.
            cancelled: asyncio.CancelledError | None = None
            while not task.done():
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError as exc:
                    cancelled = exc
            first_error = task.result()  # None, error, o Cancelled interno
            # La cancelación EXTERIOR tiene prioridad; luego el primer error/
            # cancelación interna. Cualquiera se propaga TRAS toda la limpieza.
            if cancelled is not None:
                raise cancelled
            if first_error is not None:
                raise first_error
        finally:
            hito("lifecycle.shutdown.salida")

    async def _run_shutdown(self) -> BaseException | None:
        """Coordinación + limpieza del cierre, en una sola tarea (la crea y la
        escuda `shutdown()`; jamás se cancela desde fuera). Adquiere
        `_close_lock` (serializa y hace reintentable el cierre), sincroniza con
        un start en curso sobre `_state_lock` (al salir el estado queda CLOSING;
        un start posterior verá CLOSING/CLOSED y no adquirirá nada) y ejecuta el
        finalize de 6 pasos. Devuelve el PRIMER error operativo (o None). El
        estado pasa a CLOSED solo si la limpieza concluye sin error."""
        async with self._close_lock:
            if self._state is LifecycleState.CLOSED:
                return None
            # Espera a que un start en curso suelte `_state_lock` (termine o
            # aborte). Aunque una cancelación exterior llegue aquí, el shield de
            # `shutdown()` mantiene viva esta tarea hasta completar la limpieza.
            async with self._state_lock:
                self._state = LifecycleState.CLOSING
            first = await self._finalize()
            # Solo CLOSED en un cierre COMPLETO (sin error): uno parcialmente
            # fallido queda CLOSING y puede reintentarse de forma segura.
            if first is None:
                self._state = LifecycleState.CLOSED
            return first

    async def _finalize(self) -> BaseException | None:
        """Los 6 pasos del cierre. Cada recurso se intenta aunque otro falle; se
        conserva el PRIMER error (incluida una CancelledError INTERNA de
        scheduler/adapter) y se devuelve tras intentar TODOS los pasos."""
        first: BaseException | None = None
        # 1. Bloquear nuevos Commands.
        hito("fachada.begin_closing.inicio")
        try:
            if self._facade is not None:
                self._facade.begin_closing()
        except BaseException as error:  # noqa: BLE001
            first = first or error
        hito("fachada.begin_closing.fin")
        # 2. Purgar DTOs sensibles efímeros.
        hito("fachada.purge.inicio")
        try:
            if self._facade is not None:
                self._facade.purge_sensitive()
        except BaseException as error:  # noqa: BLE001
            first = first or error
        hito("fachada.purge.fin")
        # 3. Detener/esperar scheduler (un fallo NO bloquea 4–6).
        try:
            await self._stop_scheduler(swallow=False)
        except BaseException as error:  # noqa: BLE001 - incl. Cancelled
            first = first or error
        # 4. Cancelar y ESPERAR las tareas de chat (sin huérfanas).
        hito("chat.cancelacion.inicio")
        try:
            await self._cancel_chat_tasks()
        except BaseException as error:  # noqa: BLE001
            first = first or error
        hito("chat.cancelacion.fin")
        # 5. Cerrar AppContext (proveedor + Database).
        hito("appcontext.close.inicio")
        try:
            if self._app is not None and not self._app_closed:
                await self._app.close()
                self._app_closed = True
        except BaseException as error:  # noqa: BLE001 - incl. Cancelled
            first = first or error
        hito("appcontext.close.fin")
        # 6. Liberar el candado de instancia (exactamente una vez).
        hito("mutex.liberacion.inicio")
        try:
            self._release_guard_once()
        except BaseException as error:  # noqa: BLE001
            first = first or error
        hito("mutex.liberacion.fin")
        return first

    async def _cancel_chat_tasks(self) -> None:
        tasks = list(self._chat_tasks)
        for task in tasks:
            task.cancel()
        for task in tasks:
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        self._chat_tasks.clear()
