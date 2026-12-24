"""Servicio de Manos: propuestas, tarea activa, control y diario.

- Una propuesta por sesión, coordinada con memoria y recordatorios por la
  reserva global de propuestas (dominio `hands`).
- A lo sumo UNA tarea activa: el escritorio visible es uno solo.
- Detener impide nuevas acciones, activa la parada del anfitrión (corta una
  escritura a mitad), mata solo los procesos de la tarea y registra el paso
  en curso como incierto. Nunca afirma haber deshecho un efecto.
- Tras una caída, `reconcile()` marca lo interrumpido como incierto y
  comprueba lo que se puede comprobar ANTES de cualquier repetición.
- El constructor no toma recursos del sistema: los adaptadores (anfitrión de
  Windows, navegador, procesos) nacen al primer uso.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Awaitable, Callable

from asuna.config.hands import HandsSettings
from asuna.core.limit_notices import STOPPING_ERRORS
from asuna.hands import recipes
from asuna.hands.context import HandsContext
from asuna.hands.executor import Executor, VisionLocate, VisionDescribe
from asuna.hands.journal import HandsJournal, JournalError, TaskRecord, new_task_id, step_counts
from asuna.hands.models import (
    ACTIVE_STATES, Escalation, HandsError, StepRecord, StepStatus, TaskScope, TaskSnapshot,
    TaskSpec, TaskState, TaskIntent, TERMINAL_STATES, InputWindow, SELECTED_WINDOW_APP, uses_selected_window,
)
from asuna.hands.policy import HandsPolicy
from asuna.hands.ports import BrowserPort, DesktopPort, FilesPort, TerminalPort
from asuna.hands.runner import RecipeResult, TaskControl, TaskLimit, TaskRunner, TaskStopped
from asuna.storage.timefmt import from_utc_iso, to_utc_iso, utc_now

logger = logging.getLogger(__name__)

Listener = Callable[[str], None]


@dataclass
class HandsPorts:
    """Adaptadores compartidos; `None` = ruta no disponible en esta máquina."""

    desktop: DesktopPort | None = None
    browser: BrowserPort | None = None
    files: FilesPort | None = None
    terminal: TerminalPort | None = None
    vision: VisionLocate | None = None
    describe_vision: VisionDescribe | None = None
    describe_remote_vision: VisionDescribe | None = None
    screen_text: Any | None = field(default=None, repr=False)
    local_vision: Any | None = field(default=None, repr=False)
    _desktop_started: bool = field(default=False, repr=False)

    def available_routes(self) -> tuple[str, ...]:
        out = []
        if self.desktop is not None:
            out.append("desktop")
        if self.browser is not None:
            out.append("browser")
        if self.files is not None:
            out.append("files")
        if self.terminal is not None:
            out.append("terminal")
        return tuple(out)


class ProposalBusy(Exception):
    """Ya hay otra propuesta viva en la sesión (de cualquier dominio)."""


class TaskBusy(Exception):
    """Ya hay una tarea de Manos en curso."""


@dataclass
class _Active:
    task_id: str
    session_id: str | None
    control: TaskControl
    runner: TaskRunner | None = None
    job: asyncio.Task | None = None
    current: str = ""


_LIMIT_REASON = {
    "steps": "Llegué al máximo de pasos permitido para una tarea.",
    "time": "Llegué al tiempo máximo permitido para una tarea.",
    "failures": "Fallaron demasiados pasos seguidos; paro para no insistir a ciegas.",
}


class HandsService:
    def __init__(self, *, journal: HandsJournal, policy: HandsPolicy, settings: HandsSettings,
                 ports: HandsPorts, owner_id: str, reservations=None, planner=None,
                 clock: Callable[[], datetime] = utc_now) -> None:
        self._journal = journal
        self._policy = policy
        self._settings = settings
        self._ports = ports
        self._owner = owner_id
        self._reservations = reservations
        self._planner = planner
        self._clock = clock
        self._active: _Active | None = None
        self._listeners: list[Listener] = []
        self._closing = False
        self._lock = asyncio.Lock()
        self._records: dict[str, TaskRecord] = {}
        self.context = HandsContext()
        from asuna.hands.live_observation import LiveObservation
        self.observation = LiveObservation(self)
        # La interfaz ya tiene el atajo global registrado (el anfitrión no lo
        # duplica). Sin interfaz, el anfitrión lo registra durante la tarea.
        self.ui_hotkey_active = False

    # --- información ---------------------------------------------------------
    @property
    def settings(self) -> HandsSettings:
        return self._settings

    @property
    def ports(self) -> HandsPorts:
        return self._ports

    @property
    def planner(self):
        return self._planner

    def available_routes(self) -> tuple[str, ...]:
        return self._ports.available_routes()

    def subscribe(self, listener: Listener) -> Callable[[], None]:
        self._listeners.append(listener)

        def unsubscribe() -> None:
            if listener in self._listeners:
                self._listeners.remove(listener)
        return unsubscribe

    def _emit(self, task_id: str) -> None:
        for listener in tuple(self._listeners):
            try:
                listener(task_id)
            except Exception as error:  # noqa: BLE001 - un observador no rompe la tarea
                logger.warning("Manos: un observador falló (%s)", type(error).__name__)

    def active_task_id(self) -> str | None:
        return self._active.task_id if self._active is not None else None

    async def ready_for_update(self) -> bool:
        """No restart across a live task or an unreviewed task proposal."""
        if self._closing or self._active is not None:
            return False
        pending = await self._journal.by_states((TaskState.PROPOSED,))
        return self._active is None and not self._closing and not any(
            from_utc_iso(row.data["expires_at"]) > self._clock() for row in pending)

    def now(self) -> datetime:
        return self._clock()

    async def recent_request(self, session_id: str) -> dict | None:
        """Only el usuario's recent request, never observed content or inherited grants."""
        records = await self._journal.latest(session_id, limit=1)
        if not records:
            return None
        record = records[0]
        if (record.session_id != session_id or record.state in (TaskState.REJECTED, TaskState.EXPIRED)
                or not timedelta(0) <= self._clock() - record.updated_at <= timedelta(minutes=15)):
            return None
        spec = record.data.get("spec", {})
        # Only typed request fields, excluding observed titles, snapshots,
        # HWNDs, hashes and paths discovered by the executor.
        keys = {"app", "app_hint", "reference", "text", "query", "monitor", "targets", "operation", "visual"}
        steps = [{"intent": intent, **{k: v for k, v in params.items() if k in keys}}
                 for intent, params in zip(spec.get("intents", ()), spec.get("params", ()))][:5]
        general = [p for i, p in zip(spec.get("intents", ()), spec.get("params", ())) if i == "general"]
        return {"task_id": record.task_id, "state": record.state.value,
                "user_request": str(record.data.get("goal", ""))[:2000], "steps": steps,
                "request_history": spec.get("request_history", []),
                "result_checks": general[0].get("completion_checks", []) if len(general) == 1 else [],
                "observation_question": str(spec.get("observation_question", ""))[:2000]}

    def hotkey_active(self) -> bool:
        """¿Alguien atiende el atajo global de parada ahora (la interfaz o el
        anfitrión de escritorio)? Solo entonces se anuncia."""
        active = self._active
        return self.ui_hotkey_active or bool(active and active.runner and active.runner.host_hotkey)

    async def browser_connection_status(self) -> str:
        browser = self._ports.browser
        if browser is None:
            return "unavailable"
        getter = getattr(browser, "connection_status", None)
        return await getter() if getter is not None else "dedicated"

    def popup_connection_info(self) -> dict:
        getter = getattr(self._ports.browser, "popup_connection_info", None)
        return getter() if getter else {"state": "unavailable", "browser": "opera_gx"}

    def configure_popup_connection(self, browser: str | None) -> dict:
        if self._active is not None:
            raise HandsError("policy_denied", "Termina o detén la tarea antes de cambiar la conexión.")
        configure = getattr(self._ports.browser, "configure_popup_connection", None)
        if configure is None:
            raise HandsError("browser_unavailable", "Elige el modo de navegador personal para esta conexión.")
        return configure(browser)

    # --- propuestas -----------------------------------------------------------
    async def propose(self, session_id: str, spec: TaskSpec, scope: TaskScope, title: str) -> TaskSnapshot:
        if self._closing:
            raise HandsError("unavailable_platform", "Shoko se está cerrando")
        if self._active is not None:
            raise TaskBusy()
        from asuna.hands.completion import parse_checks
        from asuna.hands.window_control import literal_app_hint
        bound_inputs = []
        for intent, params in zip(spec.intents, spec.params):
            bound_window = False
            if uses_selected_window(params):
                try:
                    bound = InputWindow.model_validate({key: params.get(key) for key in (
                        "hwnd", "pid", "app_pid", "process", "class_name")})
                    bound_window = bound in scope.input_windows
                    if params.get("reference") == "live_window":
                        live = self.observation
                        identified = (not params.get("app_hint") and live.belongs_to(session_id)
                                      and params.get("observation_generation") == live.generation
                                      and bound.matches(live.target))
                    else:
                        identified = literal_app_hint(params["app_hint"], spec.execution_goal)
                    if (intent is not TaskIntent.GENERAL or params.get("app") or not bound_window
                            or "desktop" not in scope.routes or not params.get("window_title")
                            or not identified):
                        raise ValueError("window not authorized")
                    bound_inputs.append(bound)
                except (ValueError, TypeError):
                    raise HandsError("invalid_args", "La ventana debe identificarse en la propuesta antes de autorizarla.") from None
            if params.get("completion_checks"):
                try:
                    if (intent is not TaskIntent.GENERAL or (params.get("app") not in scope.apps and not bound_window)
                            or "desktop" not in scope.routes):
                        raise ValueError("completion conditions exceed task scope")
                    parse_checks(params["completion_checks"], spec.execution_goal,
                                 SELECTED_WINDOW_APP if bound_window else params.get("app", ""))
                except (ValueError, TypeError):
                    raise HandsError("invalid_args", "Las condiciones de cierre no corresponden a esta petición.") from None
        if tuple(bound_inputs) != scope.input_windows:
            raise HandsError("invalid_args", "Cada permiso de ventana debe aparecer en la propuesta.")
        now = self._clock()
        task_id = new_task_id()
        expires = now + timedelta(seconds=self._settings.proposal_ttl_s)
        data = {"title": title[:200], "goal": spec.goal, "spec": spec.model_dump(mode="json"),
                "scope": scope.model_dump(mode="json"), "expires_at": to_utc_iso(expires),
                "reason": "", "report": "", "claims": [], "services": [], "desktop": "desktop" in scope.routes}
        from asuna.hands.capability import plan_lines

        data["plan"] = plan_lines(spec, "es", personal_browser=self._settings.browser_mode == "personal")
        row = self._journal.new_row(task_id, session_id, TaskState.PROPOSED, data)
        if self._reservations is not None:
            from asuna.storage.repos.hands import HandsRepo

            ok = await self._reservations.reserve(
                self._owner, session_id, "hands", task_id, now, expires,
                lambda conn: HandsRepo.insert_on_conn(conn, row))
            if not ok:
                raise ProposalBusy()
            record = self._journal.record_of(row)
        else:
            record = await self._journal.create_task(task_id, session_id, TaskState.PROPOSED, data)
        self._records[task_id] = record
        self._emit(task_id)
        return self._snapshot(record)

    async def pending(self, session_id: str) -> TaskSnapshot | None:
        for record in await self._journal.latest(session_id, limit=3):
            if record.state is not TaskState.PROPOSED:
                continue
            if from_utc_iso(record.data["expires_at"]) <= self._clock():
                await self._finish_proposal(record, TaskState.EXPIRED)
                continue
            return self._snapshot(record)
        return None

    async def _finish_proposal(self, record: TaskRecord, state: TaskState) -> TaskRecord:
        async with self._lock:
            fresh = await self._journal.get(record.task_id) or record
            if fresh.state is not TaskState.PROPOSED:
                return fresh
            updated = await self._journal.update(fresh, state, {**fresh.data})
        await self._release(updated)
        self._records[updated.task_id] = updated
        self._emit(updated.task_id)
        return updated

    async def _release(self, record: TaskRecord) -> None:
        if self._reservations is not None and record.session_id:
            try:
                await self._reservations.release(self._owner, record.session_id, record.task_id)
            except Exception as error:  # noqa: BLE001 - el TTL de la reserva la cura
                logger.warning("Manos: no se liberó la reserva (%s)", type(error).__name__)

    async def reject(self, task_id: str) -> TaskSnapshot:
        record = await self._require(task_id)
        return self._snapshot(await self._finish_proposal(record, TaskState.REJECTED))

    async def accept(self, task_id: str) -> TaskSnapshot:
        """Autorización del usuario: la tarea empieza en segundo plano."""
        if self._closing:
            raise HandsError("unavailable_platform", "Shoko se está cerrando")
        if self._active is not None:
            raise TaskBusy()
        # El hueco de «tarea activa» se ocupa ANTES de cualquier espera: dos
        # «sí» casi simultáneos (dos chats) no pueden arrancar dos tareas.
        control = TaskControl()
        active = _Active(task_id=task_id, session_id=None, control=control)
        self._active = active
        try:
            record = await self._require(task_id)
            if record.state is not TaskState.PROPOSED:
                raise HandsError("target_changed", "esa propuesta ya no está pendiente")
            if from_utc_iso(record.data["expires_at"]) <= self._clock():
                await self._finish_proposal(record, TaskState.EXPIRED)
                raise HandsError("target_changed", "esa propuesta caducó")
            async with self._lock:
                data = {**record.data, "started_at": to_utc_iso(self._clock())}
                record = await self._journal.update(record, TaskState.WORKING, data)
                self._records[task_id] = record
        except BaseException:
            if self._active is active:
                self._active = None
            raise
        active.session_id = record.session_id
        await self._release(record)
        active.job = asyncio.ensure_future(self._run(record, active))
        self._emit(task_id)
        return self._snapshot(record)

    # --- control -------------------------------------------------------------
    async def stop(self, task_id: str | None = None) -> TaskSnapshot | None:
        active = self._active
        if active is None or (task_id is not None and active.task_id != task_id):
            return None
        active.control.request_stop()
        await self._stop_effects(active.task_id)
        job = active.job
        if job is not None and not job.done():
            # `asyncio.wait` no propaga el resultado del trabajo: si quien llama
            # a stop() es cancelado, su CancelledError sí se propaga.
            done, _ = await asyncio.wait({job}, timeout=3.0)
            if not done:
                job.cancel()
                done, _ = await asyncio.wait({job}, timeout=10.0)
                if not done:
                    logger.warning("Manos: la tarea tardó en detenerse")
        for _ in range(100):  # el cierre corre aparte: se espera su registro final
            if self._active is not active:
                break
            await asyncio.sleep(0.05)
        record = self._records.get(active.task_id)
        return self._snapshot(record) if record else None

    async def _stop_effects(self, task_id: str) -> int:
        """Corta lo que está en curso SOLO de esta tarea. Devuelve cuántos
        procesos (árboles) de la tarea se detuvieron."""
        if self._ports.desktop is not None and self._ports._desktop_started:
            try:
                await asyncio.wait_for(self._ports.desktop.stop(), timeout=2.0)
            except Exception:  # noqa: BLE001
                pass
        if self._ports.terminal is not None:
            try:
                return int(await asyncio.wait_for(self._ports.terminal.stop_owned(task_id), timeout=10.0) or 0)
            except Exception as error:  # noqa: BLE001
                logger.warning("Manos: no se detuvieron los procesos de la tarea (%s)", type(error).__name__)
        return 0

    def emergency_stop(self) -> None:
        """Parada síncrona (cierre de Shoko): sin esperas."""
        self.observation.stop()
        active = self._active
        if active is None:
            return
        active.control.request_stop()
        if self._ports.desktop is not None and self._ports._desktop_started:
            try:
                asyncio.ensure_future(self._ports.desktop.stop())
            except RuntimeError:
                pass

    async def pause(self, task_id: str | None = None) -> bool:
        active = self._active
        if active is None or (task_id is not None and active.task_id != task_id):
            return False
        active.control.request_pause("Pausada por ti.")
        self._emit(active.task_id)
        return True

    async def resume(self, task_id: str | None = None) -> bool:
        active = self._active
        if active is None or (task_id is not None and active.task_id != task_id):
            return False
        if active.control.decision is not None and active.control.escalation is not None \
                and active.control.escalation.kind == "help":
            if not active.control.decide(True):
                return False
        active.control.resume()
        self._emit(active.task_id)
        return True

    async def decide(self, task_id: str, allow: bool, escalation_id: str | None = None,
                     response_text: str | None = None) -> bool:
        """Responde la pregunta pendiente. `escalation_id` la ata a la pregunta
        que el usuario vio: si entretanto llegó otra, no se decide nada."""
        active = self._active
        if active is None or active.task_id != task_id:
            return False
        done = active.control.decide(allow, escalation_id, response_text)
        self._emit(task_id)
        return done

    async def other_proposal_pending(self, session_id: str) -> bool:
        """¿Hay en este chat una propuesta viva de OTRO dominio (memoria o
        recordatorio)? Entonces un «sí» suelto es de esa propuesta."""
        if self._reservations is None:
            return False
        try:
            domain = await self._reservations.active_domain(self._owner, session_id, self._clock())
        except Exception:  # noqa: BLE001 - ante la duda, no se decide por chat
            return True
        return domain is not None and domain != "hands"

    async def stop_services(self, task_id: str) -> int:
        """Detiene los servidores que dejó en marcha una tarea terminada (solo
        los suyos). Detener un proceso no deshace lo que hizo."""
        if self._ports.terminal is None:
            return 0
        try:
            stopped = await asyncio.wait_for(self._ports.terminal.stop_owned(task_id), timeout=15.0)
        except Exception as error:  # noqa: BLE001
            logger.warning("Manos: no se detuvieron los servidores (%s)", type(error).__name__)
            return 0
        record = self._records.get(task_id) or await self._journal.get(task_id)
        if record is not None and record.data.get("services"):
            await self._set(task_id, record.state, services=await self._live_services(task_id))
        return int(stopped or 0)

    async def _live_services(self, task_id: str) -> list[dict[str, Any]]:
        """Servidores de la tarea que SIGUEN en marcha según el gestor de
        procesos (tras reiniciar Shoko, ninguno: el cierre los detuvo)."""
        if self._ports.terminal is None:
            return []
        try:
            infos = await self._ports.terminal.services(task_id)
        except Exception:  # noqa: BLE001
            return []
        return [{"service": i.service_id, "label": i.label, "pid": i.pid, "port": i.port, "url": i.url,
                 "ready": i.ready} for i in infos if i.running]

    # --- consultas -------------------------------------------------------------
    async def _require(self, task_id: str) -> TaskRecord:
        record = await self._journal.get(task_id)
        if record is None:
            raise HandsError("not_found", "no encontré esa tarea")
        self._records[task_id] = record
        return record

    async def snapshot(self, task_id: str) -> TaskSnapshot | None:
        record = self._records.get(task_id) or await self._journal.get(task_id)
        if record is None:
            return None
        if record.state is TaskState.PROPOSED and from_utc_iso(record.data["expires_at"]) <= self._clock():
            record = await self._finish_proposal(record, TaskState.EXPIRED)
        steps = None
        if self._active is None or self._active.task_id != task_id:
            try:
                steps = await self._journal.steps(task_id)
            except JournalError:
                steps = []
        snap = self._snapshot(record, steps)
        if snap.services and not snap.active:
            # Lo que se muestra como «en marcha» se mira ahora, no se recuerda.
            snap = snap.model_copy(update={"services": tuple(await self._live_services(task_id))})
        return snap

    async def history(self, limit: int = 30) -> tuple[TaskSnapshot, ...]:
        """Resumen acotado del diario del propietario; los pasos se leen al abrir una tarea."""
        records = await self._journal.latest(None, limit=max(1, min(50, limit)))
        result = []
        for record in records:
            if record.state is TaskState.PROPOSED and from_utc_iso(record.data["expires_at"]) <= self._clock():
                record = await self._finish_proposal(record, TaskState.EXPIRED)
            snap = self._snapshot(record)
            if snap.services and not snap.active:
                snap = snap.model_copy(update={"services": tuple(await self._live_services(record.task_id))})
            result.append(snap)
        return tuple(result)

    async def latest(self, session_id: str | None = None) -> TaskSnapshot | None:
        if self._active is not None and (session_id is None or self._active.session_id == session_id):
            return await self.snapshot(self._active.task_id)
        records = await self._journal.latest(session_id, limit=1)
        return await self.snapshot(records[0].task_id) if records else None

    def active_snapshot(self) -> TaskSnapshot | None:
        active = self._active
        if active is None:
            return None
        record = self._records.get(active.task_id)
        return self._snapshot(record) if record else None

    def _snapshot(self, record: TaskRecord, steps: list[StepRecord] | None = None) -> TaskSnapshot:
        active = self._active if self._active is not None and self._active.task_id == record.task_id else None
        if steps is None:
            steps = list(active.runner.steps) if active is not None and active.runner is not None else []
        counts = step_counts(steps)
        data = record.data
        escalation = None
        if active is not None and active.control.escalation is not None:
            escalation = active.control.escalation
        elif data.get("escalation"):
            try:
                escalation = Escalation.model_validate(data["escalation"])
            except Exception:  # noqa: BLE001
                escalation = None
        state = record.state
        reason = data.get("reason", "")
        if active is not None and state is TaskState.WORKING and not active.control.running.is_set():
            state, reason = TaskState.PAUSED, active.control.pause_reason
        observed_target, observed_at = self.context.projection(record.session_id, record.task_id, self._clock())
        return TaskSnapshot(
            task_id=record.task_id, session_id=record.session_id, state=state,
            observed_target=observed_target, observed_at=observed_at,
            title=data.get("title", ""), routes=tuple(data.get("scope", {}).get("routes", ())),
            goal=data.get("goal", ""), plan=tuple(data.get("plan", ())),
            workspaces=tuple(w.get("root", "") for w in data.get("scope", {}).get("workspaces", ())),
            expires_at=from_utc_iso(data["expires_at"]) if data.get("expires_at") else None,
            step_count=len(steps), verified_count=counts["verified"],
            uncertain_count=counts["uncertain"], failed_count=counts["failed"] + counts["blocked"],
            current=active.current if active is not None else "", reason=reason,
            escalation=escalation,
            started_at=from_utc_iso(data["started_at"]) if data.get("started_at") else None,
            finished_at=from_utc_iso(data["finished_at"]) if data.get("finished_at") else None,
            steps=tuple(steps), report=data.get("report", ""),
            services=tuple(data.get("services", ())), desktop=bool(data.get("desktop")),
        )

    # --- ejecución ---------------------------------------------------------------
    async def _ensure_desktop(self) -> None:
        port = self._ports.desktop
        if port is not None and not self._ports._desktop_started:
            await port.start()
            self._ports._desktop_started = True

    # Proveedor de PIDs propios de Shoko que Manos jamás toca (p. ej. el
    # Player del avatar). Lo inyecta el Desktop. El anfitrión protege solo el
    # proceso principal (sin sus hijos: el navegador de Shoko o un servidor de
    # la tarea sí se pueden acomodar), así que TODO proceso hijo de Shoko con
    # ventanas propias tiene que venir de aquí (con sus descendientes).
    protected_pids_provider: Callable[[], tuple[int, ...]] | None = None

    async def _protect_own_windows(self) -> None:
        provider = self.protected_pids_provider
        if provider is None or self._ports.desktop is None:
            return
        try:
            pids = tuple(int(p) for p in provider() if p)
            if pids:
                await self._ports.desktop.protect(pids)
        except Exception as error:  # noqa: BLE001
            logger.warning("Manos: no se pudieron proteger ventanas propias (%s)", type(error).__name__)

    async def _set(self, task_id: str, state: TaskState, **changes: Any) -> None:
        async with self._lock:
            record = self._records.get(task_id) or await self._journal.get(task_id)
            if record is None:
                return
            data = {**record.data, **changes}
            try:
                record = await self._journal.update(record, state, data)
            except JournalError:
                fresh = await self._journal.get(task_id)
                if fresh is None:
                    return
                record = await self._journal.update(fresh, state, {**fresh.data, **changes})
            self._records[task_id] = record
        self._emit(task_id)

    async def _run(self, record: TaskRecord, active: _Active) -> None:
        task_id = record.task_id
        spec = TaskSpec.model_validate(record.data["spec"])
        scope = TaskScope.model_validate(record.data["scope"])
        executor = Executor(desktop=self._ports.desktop, browser=self._ports.browser,
                            files=self._ports.files, terminal=self._ports.terminal,
                            vision=self._ports.vision, describe_vision=self._ports.describe_vision,
                            search_url=self._settings.search_url,
                            command_timeout_s=self._settings.command_timeout_s,
                            service_timeout_s=self._settings.service_ready_timeout_s)

        async def record_step(step: StepRecord) -> None:
            try:
                await self._journal.put_step(task_id, step)
            except JournalError as error:
                logger.error("Manos: no se registró un paso (%s)", type(error).__name__)
                raise
            self._emit(task_id)

        async def set_state(state: TaskState, reason: str, escalation: Escalation | None) -> None:
            await self._set(task_id, state, reason=reason,
                            escalation=escalation.model_dump(mode="json") if escalation else None)

        def set_current(text: str) -> None:
            active.current = text[:200]
            self._emit(task_id)

        async def persist_scope(new_scope: TaskScope) -> None:
            await self._set(task_id, TaskState.WORKING, scope=new_scope.model_dump(mode="json"))

        runner = TaskRunner(task_id=task_id, scope=scope, executor=executor, policy=self._policy,
                            control=active.control, record_step=record_step, set_state=set_state,
                            set_current=set_current, persist_scope=persist_scope,
                            stop_hotkey=self._settings.stop_hotkey,
                            pause_on_user_input=self._settings.pause_on_user_input, clock=self._clock,
                            host_hotkey=lambda: None if self.ui_hotkey_active else self._settings.stop_hotkey,
                            goal=spec.execution_goal,
                            observe_outcome=lambda ctx, action, outcome: self.context.observe(
                                active.session_id, task_id, ctx, action, outcome, self._clock()))
        active.runner = runner
        if spec.observation_question:
            runner.ctx.observation_question = (
                "Pregunta anterior que el usuario quiere repetir: " + spec.observation_question[:1500]
                + "\nPetición actual del usuario: " + spec.goal[:450])[:2000]
        dialog_handler = getattr(self._ports.browser, "set_dialog_handler", None)
        if dialog_handler is not None and "browser" in scope.routes:
            dialog_handler(runner.handle_browser_dialog)
        connection_handler = getattr(self._ports.browser, "set_connection_handler", None)
        if connection_handler is not None and "browser" in scope.routes:
            connection_handler(runner.handle_browser_connection)
        result: RecipeResult | None = None
        final = TaskState.FAILED
        reason = ""

        def on_host_event(name: str, data: dict) -> None:
            if name == "hotkey":
                # El atajo global es una PARADA completa (procesos incluidos).
                active.control.request_stop()
                asyncio.ensure_future(self.stop(task_id))
                return
            runner.on_host_event(name, data)
            self._emit(task_id)

        try:
            if "desktop" in scope.routes:
                await self._ensure_desktop()
                if self._ports.desktop is not None:
                    self._ports.desktop.on_event(on_host_event)
                    await self._protect_own_windows()
            result = await recipes.run_spec(runner, spec.intents, spec.params, self._planner)
            final = _final_state(result)
            reason = result.note
        except TaskStopped:
            final, reason = TaskState.STOPPED, "Detenida por ti."
        except TaskLimit as limit:
            final, reason = TaskState.FAILED, _LIMIT_REASON.get(limit.which, "Límite alcanzado.")
        except asyncio.CancelledError:
            final = TaskState.STOPPED if active.control.stop.is_set() else TaskState.UNCERTAIN
            reason = "Detenida por ti." if final is TaskState.STOPPED else "La tarea se interrumpió."
            await asyncio.shield(self._conclude_task(task_id, active, runner, final, reason, result))
            raise
        except HandsError as error:
            final, reason = TaskState.FAILED, f"No pude continuar ({error.code})."
        except STOPPING_ERRORS:
            final, reason = TaskState.FAILED, "Me detuve por el freno de gastos; no hay más llamadas por ahora."
        except Exception as error:  # noqa: BLE001 - la tarea falla, Shoko sigue
            logger.error("Manos: fallo interno de la tarea (%s)", type(error).__name__)
            final, reason = TaskState.FAILED, "Fallo interno de Manos."
        # El cierre corre como tarea propia: si «Detener» cancela el trabajo
        # justo aquí, el cierre termina igual (sin tarea «activa» para siempre).
        await asyncio.shield(self._conclude_task(task_id, active, runner, final, reason, result))

    def _conclude_task(self, *args) -> asyncio.Task:
        return asyncio.ensure_future(self._conclude(*args))

    async def _conclude(self, task_id: str, active: _Active, runner: TaskRunner, final: TaskState,
                        reason: str, result: RecipeResult | None) -> None:
        stopped_processes = 0
        services: list[dict[str, Any]] = []
        try:
            if self._ports.browser is not None:
                try:
                    handler = getattr(self._ports.browser, "set_dialog_handler", None)
                    if handler is not None:
                        handler(None)
                    connection_handler = getattr(self._ports.browser, "set_connection_handler", None)
                    if connection_handler is not None:
                        connection_handler(None)
                    # Los orígenes que el usuario aprobó valían para ESTA tarea: fuera de
                    # ella el navegador de Shoko vuelve a bloquear todo envío externo.
                    self._ports.browser.set_submit_policy(())
                    release = getattr(self._ports.browser, "end_task", None)
                    if release is not None:
                        await release()
                except Exception:  # noqa: BLE001
                    pass
            if self._ports.desktop is not None and self._ports._desktop_started:
                try:
                    self._ports.desktop.on_event(None)
                    await asyncio.wait_for(self._ports.desktop.guard_stop(), timeout=3.0)
                except Exception:  # noqa: BLE001
                    pass
            if final is not TaskState.COMPLETED:
                # Solo una tarea completada deja servidores en marcha a propósito.
                stopped_processes = await self._stop_effects(task_id)
            services = await self._live_services(task_id)
        finally:
            claims = [(c, ok) for c, ok in (result.claims if result else [])]
            report = build_report(final, reason, claims, runner.steps, services, stopped_processes)
            try:
                await self._set(task_id, final, reason=reason, report=report,
                                claims=[[c, ok] for c, ok in claims], services=services,
                                finished_at=to_utc_iso(self._clock()), escalation=None)
            finally:
                if self._active is active:
                    self._active = None
                self._journal.forget_versions(task_id)
                self._emit(task_id)

    # --- arranque y cierre -----------------------------------------------------------
    async def reconcile(self) -> int:
        """Tras una caída: lo que quedó activo pasa a incierto y los pasos en
        curso se comprueban cuando se puede, sin repetir ningún efecto."""
        fixed = 0
        for record in await self._journal.by_states(tuple(ACTIVE_STATES)):
            try:
                steps = await self._journal.steps(record.task_id)
            except JournalError:
                steps = []
            try:
                for index, step in enumerate(steps):
                    if step.status is StepStatus.RUNNING:
                        status, summary = await self._verify_interrupted(record, step)
                        steps[index] = step.model_copy(update={
                            "status": status, "summary": summary, "finished_at": self._clock(),
                            "attempted": status is not StepStatus.FAILED})
                        await self._journal.put_step(record.task_id, steps[index])
                checked = sum(1 for s in steps if s.summary.startswith("Tras la caída comprobé"))
                reason = ("Shoko se cerró mientras la tarea estaba en curso; no repetí nada"
                          + (f" y comprobé {checked} paso(s) por identidad." if checked else
                             "; lo que estaba en curso quedó como incierto."))
                report = build_report(TaskState.UNCERTAIN, reason,
                                      [(c, ok) for c, ok in record.data.get("claims", [])], steps, [])
                await self._journal.update(record, TaskState.UNCERTAIN, {
                    **record.data, "reason": reason, "report": report, "services": [],
                    "finished_at": to_utc_iso(self._clock()), "escalation": None})
            except Exception as error:  # noqa: BLE001 - una fila dañada no bloquea las demás
                logger.warning("Manos: no se pudo reconciliar una tarea (%s)", type(error).__name__)
                continue
            finally:
                self._journal.forget_versions(record.task_id)
                self._records.pop(record.task_id, None)
            fixed += 1
        for record in await self._journal.by_states((TaskState.PROPOSED,)):
            if from_utc_iso(record.data["expires_at"]) <= self._clock():
                await self._finish_proposal(record, TaskState.EXPIRED)
        try:
            await self._journal.purge(self._settings.retention_days)
        except Exception as error:  # noqa: BLE001
            logger.warning("Manos: no se purgó el diario (%s)", type(error).__name__)
        return fixed

    async def _verify_interrupted(self, record: TaskRecord, step: StepRecord) -> tuple[StepStatus, str]:
        if step.tool in ("files.move", "files.rename") and self._ports.files is not None:
            try:
                from asuna.hands.ports import FileMove

                scope = TaskScope.model_validate(record.data["scope"])
                ws = int(step.params.get("workspace", 1))
                root = scope.workspaces[ws - 1].root
                rev = step.reversal or {}
                if rev.get("file_id"):
                    verdict = await self._ports.files.verify_move(root, FileMove(
                        rev["src"], rev["dst"], rev["file_id"], int(rev.get("size", 0)), bool(rev.get("is_dir"))))
                    if verdict == "done":
                        return StepStatus.VERIFIED, "Tras la caída comprobé que el movimiento sí ocurrió."
                    if verdict == "not_done":
                        return StepStatus.FAILED, "Tras la caída comprobé que el movimiento no ocurrió."
            except Exception:  # noqa: BLE001
                pass
        return StepStatus.UNCERTAIN, "Interrumpido por el cierre de Shoko; no lo repetí y su efecto es incierto."

    async def aclose(self) -> None:
        self._closing = True
        await self.observation.aclose()
        active = self._active
        if active is not None:
            try:
                await asyncio.wait_for(self.stop(active.task_id), timeout=15.0)
            except (asyncio.TimeoutError, Exception) as error:  # noqa: BLE001
                logger.warning("Manos: cierre con tarea activa (%s)", type(error).__name__)
        for port in (self._ports.terminal, self._ports.browser, self._ports.files, self._ports.desktop,
                     self._ports.local_vision):
            if port is None:
                continue
            try:
                await asyncio.wait_for(port.close(), timeout=10.0)
            except Exception as error:  # noqa: BLE001
                logger.warning("Manos: un adaptador no cerró limpio (%s)", type(error).__name__)


def _final_state(result: RecipeResult) -> TaskState:
    if result.status == "completed" and result.claims and all(ok for _, ok in result.claims):
        return TaskState.COMPLETED
    if result.status == "stopped":
        return TaskState.STOPPED
    if result.status == "failed" and not any(ok for _, ok in result.claims):
        return TaskState.FAILED
    return TaskState.UNCERTAIN if result.status != "failed" else TaskState.FAILED


_STATE_HEAD = {
    TaskState.COMPLETED: "Completada: el objetivo quedó comprobado.",
    TaskState.FAILED: "No se pudo completar.",
    TaskState.UNCERTAIN: "Resultado incierto: parte no se pudo comprobar.",
    TaskState.STOPPED: "Detenida por ti.",
}


def build_report(state: TaskState, reason: str, claims: list[tuple[str, bool]],
                 steps: list[StepRecord], services: list[dict], stopped_processes: int = 0) -> str:
    """Estados y efectos salen del diario; las descripciones visuales se
    identifican como interpretación falible, nunca como prueba de una acción."""
    lines = [_STATE_HEAD.get(state, state.value)]
    if reason and reason not in lines[0]:
        lines.append(reason)
    for claim, ok in claims:
        lines.append(("Comprobado: " if ok else "Sin comprobar: ") + claim + ".")
    uncertain = [s for s in steps if s.status is StepStatus.UNCERTAIN]
    for step in uncertain[:8]:  # TODOS los inciertos (hasta 8, luego se cuentan)
        what = (step.summary or step.tool).rstrip(". ")
        lines.append(f"Paso {step.seq} con resultado incierto: {what}. Pudo haber ocurrido en parte; "
                     "no se deshizo nada.")
    if len(uncertain) > 8:
        lines.append(f"…y {len(uncertain) - 8} paso(s) inciertos más (ver pasos).")
    blocked = [s for s in steps if s.status is StepStatus.BLOCKED]
    refused = [s for s in blocked if not s.attempted]
    barred = [s for s in blocked if s.attempted]
    if refused:
        lines.append(f"Pasos no permitidos: {len(refused)}. No se ejecutaron.")
    if barred:
        lines.append(f"Pasos que se intentaron y la barrera cortó después (por ejemplo, un envío de datos "
                     f"bloqueado): {len(barred)}.")
    if stopped_processes:
        lines.append(f"Detuve {stopped_processes} proceso(s) de la tarea; detenerlos no deshace lo que hicieron.")
    for svc in services:
        where = f" en el puerto {svc['port']}" if svc.get("port") else ""
        lines.append(f"Quedó en marcha al terminar: {svc.get('label') or 'un servidor'}{where}. Para detenerlo: "
                     "«Detener servidor» en la tarjeta o escribe «para».")
    counts = step_counts(steps)
    lines.append(f"Pasos: {len(steps)} (comprobados {counts['verified']}, inciertos {counts['uncertain']}, "
                 f"fallidos {counts['failed']}).")
    return "\n".join(lines)
