"""Bucle de una tarea: observar → decidir → acción validada → ejecutar →
comprobar → siguiente paso o resultado.

Las recetas (deterministas) y el planificador con modelo usan el mismo
`act()`: por ahí pasa TODA acción, sin excepción. `act()` aplica en orden:
parada, límites (pasos, duración, fallos seguidos), validación de la
herramienta, observación fresca del objetivo, política única, escaladas al usuario,
pausa ante intervención si la acción ocupa el escritorio, registro «en curso»
ANTES del efecto, ejecución con plazo, comprobación y registro del resultado.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Awaitable, Callable, Literal

from asuna.hands import tools as tools_mod
from asuna.hands.executor import Executor, TaskContext
from asuna.hands.models import (
    ActionOutcome, ActionRequest, Escalation, HandsError, PolicyDecision, RiskKind,
    StepRecord, StepStatus, TaskScope, TaskState,
)
from asuna.hands.policy import HandsPolicy, PolicyContext
from asuna.hands.deadline import WorkDeadline
from asuna.hands.ports import WebDialog

logger = logging.getLogger(__name__)

# Segundos tras «Empezar»/«Reanudar» en los que la entrada del usuario aún no pausa.
GUARD_GRACE_S = 1.2

# Errores que dejan intentar de nuevo tras volver a observar.
RETRYABLE = frozenset({"target_changed", "not_foreground", "navigation_changed", "timeout",
                       "host_unavailable", "target_gone", "verification_failed"})


def _control_identity(element):
    return (element.name, element.role, element.automation_id, element.class_name,
            element.is_password, element.offscreen, element.enabled)


class TaskStopped(Exception):
    """el usuario detuvo la tarea (botón, atajo global, chat o cierre de Shoko)."""


class TaskLimit(Exception):
    def __init__(self, which: str) -> None:
        super().__init__(which)
        self.which = which


@dataclass
class RecipeResult:
    status: Literal["completed", "failed", "uncertain", "stopped"]
    claims: list[tuple[str, bool]] = field(default_factory=list)  # (afirmación, comprobada)
    note: str = ""


class TaskControl:
    """Señales vivas de una tarea (en memoria, en el hilo del bucle)."""

    def __init__(self) -> None:
        self.stop = asyncio.Event()
        self.running = asyncio.Event()  # desactivado = pausada
        self.running.set()
        self.user_input = False
        self.pause_reason = ""
        self.decision: asyncio.Future[bool] | None = None
        self.escalation: Escalation | None = None
        self.help_question: str | None = None
        self.response_text = ""  # ephemeral: never journaled or sent to the planner

    def request_stop(self) -> None:
        self.stop.set()
        self.running.set()
        if self.decision is not None and not self.decision.done():
            self.decision.set_result(False)

    def request_pause(self, reason: str) -> None:
        if not self.stop.is_set():
            self.pause_reason = reason
            self.running.clear()

    def resume(self) -> None:
        self.user_input = False
        self.pause_reason = ""
        self.running.set()

    def decide(self, allow: bool, escalation_id: str | None = None, response_text: str | None = None) -> bool:
        """Responde la pregunta pendiente. Con `escalation_id`, solo si es
        ESA pregunta (la que el usuario vio); si ya es otra, no decide nada."""
        if self.decision is None or self.decision.done():
            return False
        if escalation_id is not None and (self.escalation is None
                                          or self.escalation.escalation_id != escalation_id):
            return False
        if allow and self.escalation is not None and self.escalation.manual_only:
            return False
        if self.escalation is not None and self.escalation.kind == "dialog":
            # Dialog decisions must name the question, even when called from chat.
            if escalation_id != self.escalation.escalation_id:
                return False
            if allow and self.escalation.manual_only:
                return False
            if allow and self.escalation.text_response and response_text is None:
                return False
        if response_text is not None and (not isinstance(response_text, str) or len(response_text) > 2000):
            return False
        self.response_text = response_text or ""
        self.decision.set_result(allow)
        return True


class TaskRunner:
    """Ejecuta UNA tarea. El servicio lo crea, lo lanza y lo cancela."""

    def __init__(self, *, task_id: str, scope: TaskScope, executor: Executor, policy: HandsPolicy,
                 control: TaskControl, record_step: Callable[[StepRecord], Awaitable[None]],
                 set_state: Callable[[TaskState, str, Escalation | None], Awaitable[None]],
                 set_current: Callable[[str], None], persist_scope: Callable[[TaskScope], Awaitable[None]],
                 stop_hotkey: str = "ctrl+alt+end", pause_on_user_input: bool = True,
                 clock: Callable[[], datetime] | None = None,
                 host_hotkey: Callable[[], str | None] | None = None, goal: str = "",
                 observe_outcome: Callable[[TaskContext, ActionRequest, ActionOutcome], None] | None = None) -> None:
        from asuna.storage.timefmt import utc_now

        self.task_id = task_id
        self.goal = goal  # texto del usuario: solo para el planificador, nunca amplía el alcance
        self.ctx = TaskContext(task_id=task_id, scope=scope, goal=goal)
        self.executor = executor
        self.policy = policy
        self.control = control
        self._record_step = record_step
        self._observe_outcome = observe_outcome
        self._set_state = set_state
        self._set_current = set_current
        self._persist_scope = persist_scope
        self._stop_hotkey = stop_hotkey
        self._host_hotkey = host_hotkey or (lambda: stop_hotkey)
        self._pause_on_input = pause_on_user_input
        self._clock = clock or utc_now
        self._seq = 0
        self._started = time.monotonic()
        self._consecutive_failures = 0
        self._guard_started = False
        self._waited_s = 0.0  # pausas y decisiones del usuario: no gastan el tiempo de la tarea
        self._refused: set[str] = set()  # huellas que el usuario ya rechazó en esta tarea
        self.steps: list[StepRecord] = []
        self.desktop_used = False
        self.host_hotkey = False
        self._action_deadlines: set[WorkDeadline] = set()
        self._dialog_lock = asyncio.Lock()
        self._question_lock = asyncio.Lock()

    # --- límites --------------------------------------------------------------
    @property
    def scope(self) -> TaskScope:
        return self.ctx.scope

    def check_limits(self) -> None:
        limits = self.scope.limits
        if self.control.stop.is_set():
            raise TaskStopped()
        if self._seq >= limits.max_steps:
            raise TaskLimit("steps")
        if self.elapsed_s() > limits.max_duration_s:
            raise TaskLimit("time")
        if self._consecutive_failures >= limits.max_consecutive_failures:
            raise TaskLimit("failures")

    _check_limits = check_limits

    def expected_failure(self) -> None:
        """El último fallo era lo esperado (p. ej. reproducir las pruebas que
        fallan antes de corregirlas): no cuenta para «fallos seguidos»."""
        self._consecutive_failures = max(0, self._consecutive_failures - 1)

    def elapsed_s(self) -> float:
        """Tiempo de trabajo: lo que el usuario tarda en decidir o la pausa no cuentan."""
        return time.monotonic() - self._started - self._waited_s

    def remaining_s(self) -> float:
        return max(0.0, self.scope.limits.max_duration_s - self.elapsed_s())

    def _ensure_not_stopped(self) -> None:
        if self.control.stop.is_set():
            raise TaskStopped()

    async def wait_running(self) -> None:
        """Espera mientras la tarea esté en pausa; la parada gana siempre."""
        self._ensure_not_stopped()
        if self.control.running.is_set():
            return
        waited_from = time.monotonic()
        await self._set_state(TaskState.PAUSED, self.control.pause_reason, None)
        stop_task = asyncio.ensure_future(self.control.stop.wait())
        run_task = asyncio.ensure_future(self.control.running.wait())
        try:
            await asyncio.wait({stop_task, run_task}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            stop_task.cancel()
            run_task.cancel()
            self._waited_s += time.monotonic() - waited_from
        self._ensure_not_stopped()
        await self._set_state(TaskState.WORKING, "", None)
        if self._guard_started and self.executor.desktop is not None:
            # Gracia: tras pulsar «Reanudar» la mano del usuario sigue en el mouse.
            # Lo que haga en este instante no vuelve a pausar; después, sí.
            self._set_current("Reanudando en un momento…")
            await asyncio.sleep(GUARD_GRACE_S)
            self._ensure_not_stopped()  # «Detener» durante la gracia gana
            try:
                await self.executor.desktop.guard_arm()
            except HandsError:
                pass

    # --- escritorio: guardián y atajo ------------------------------------------
    async def _ensure_guard(self) -> None:
        port = self.executor.desktop
        if port is None or self._guard_started:
            return
        try:
            await port.reset_stop()
            hotkey = self._host_hotkey()
            registered = await port.guard_start(watch_input=self._pause_on_input, hotkey=hotkey)
            self.host_hotkey = bool(hotkey and registered)  # el anfitrión atiende el atajo global
            self._guard_started = True
            # Gracia inicial: el clic en «Empezar» o el «sí» acaban de ocurrir.
            await asyncio.sleep(GUARD_GRACE_S)
            await port.guard_arm()
        except HandsError as error:
            logger.warning("Manos: no se pudo armar el guardián (%s)", error.code)

    def on_host_event(self, name: str, data: dict[str, Any]) -> None:
        if name == "hotkey":
            self.control.request_stop()
        elif name == "user_input" and self._pause_on_input:
            self.control.user_input = True
            self.control.request_pause("Detecté que usas el mouse o el teclado.")
        elif name == "host_exit":
            self.control.request_pause("El control del escritorio se reinició; vuelvo a observar antes de seguir.")
        elif name == "display_changed":
            # Monitores o escala cambiaron: lo observado ya no vale. El siguiente
            # paso vuelve a leer monitores y ventanas antes de actuar.
            self.ctx.monitors = ()

    # --- escaladas y ayuda -------------------------------------------------------
    async def _ask(self, escalation: Escalation, *, dismissed=None) -> bool:
        # Browser events can arrive while another permission is visible.
        # A second question must not overwrite the first decision future.
        async with self._question_lock:
            self._ensure_not_stopped()
            return await self._ask_one(escalation, dismissed=dismissed)

    async def _ask_one(self, escalation: Escalation, *, dismissed=None) -> bool:
        loop = asyncio.get_running_loop()
        escalation = escalation.model_copy(update={"raised_at": self._clock()})
        self.control.decision = loop.create_future()
        self.control.escalation = escalation
        self.control.response_text = ""
        paused = tuple(self._action_deadlines)
        for deadline in paused:
            deadline.pause()
        dismissed_task = asyncio.ensure_future(dismissed()) if dismissed is not None else None
        waited_from = time.monotonic()
        try:
            await self._set_state(TaskState.NEEDS_INTERVENTION, escalation.question, escalation)
            stop_task = asyncio.ensure_future(self.control.stop.wait())
            try:
                waits = {self.control.decision, stop_task}
                if dismissed_task is not None:
                    waits.add(dismissed_task)
                await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
            finally:
                stop_task.cancel()
            allowed = bool(self.control.decision.done() and self.control.decision.result())
        finally:
            self.control.decision = None
            self.control.escalation = None
            self._waited_s += time.monotonic() - waited_from
            if dismissed_task is not None:
                dismissed_task.cancel()
            for deadline in paused:
                deadline.resume()
        self._ensure_not_stopped()
        # Si el usuario pausó mientras decidía, la pausa se respeta antes de seguir.
        state = TaskState.PAUSED if not self.control.running.is_set() else TaskState.WORKING
        await self._set_state(state, self.control.pause_reason if state is TaskState.PAUSED else "", None)
        return allowed

    async def need_help(self, question: str) -> bool:
        """Pide ayuda concreta y espera «continúa» (True) o parada."""
        return await self._ask(Escalation(risk=RiskKind.NORMAL, question=question, kind="help"))

    async def handle_browser_connection(self, operation) -> None:
        """The browser alone grants its connection; chat cannot approve it."""
        async def finished():
            try:
                await asyncio.shield(operation)
            except Exception:
                pass  # The owning adapter reports the actual connection error.
        await self._ask(Escalation(risk=RiskKind.NORMAL, kind="help", manual_only=True,
            question="Esperando la conexión del navegador. Si Opera muestra un aviso de depuración remota, "
                     "decide directamente allí. Continuaré al conectar; también puedes detener la tarea."),
            dismissed=finished)
        if not operation.done():
            raise TaskStopped()

    async def handle_browser_dialog(self, dialog: WebDialog) -> None:
        """A page supplies a question, never an authorization or an answer."""
        from urllib.parse import urlsplit
        from asuna.hands.journal import redact_text

        browser = self.executor.browser
        async with self._dialog_lock:
            if browser is None or not browser.dialog_is_open(dialog.dialog_id):
                return
            self._ensure_not_stopped()
            site = urlsplit(dialog.url).hostname or "la página"
            label = {"prompt": "Pregunta", "confirm": "Confirmación", "alert": "Aviso", "beforeunload": "Confirmación de salida"}[dialog.kind]
            question = (f"{label} de {site[:100]}. Texto de la página:\n"
                        f"{redact_text(dialog.message, 330)}\n"
                        "Tu respuesta irá a esta página. Puedes aceptar o cancelar.")[:600]
            if dialog.manual_only:
                question = (f"{label} de {site[:100]}: solicita datos sensibles. "
                            "Respóndelo directamente en el navegador. Continuaré cuando cierres el diálogo; también puedes cancelarlo aquí.")
            allowed = await self._ask(Escalation(risk=RiskKind.EXTERNAL_SUBMIT, question=question,
                                                kind="dialog", text_response=dialog.kind == "prompt" and not dialog.manual_only,
                                                manual_only=dialog.manual_only),
                                      dismissed=lambda: browser.wait_dialog_closed(dialog.dialog_id))
            answer, self.control.response_text = self.control.response_text, ""
            if not browser.dialog_is_open(dialog.dialog_id):
                return  # el usuario answered in the browser; never replay that response.
            self.ctx.dialog_response = (dialog.dialog_id, allowed, answer if allowed else "")
            try:
                result = await self.act(ActionRequest(tool="browser.respond_dialog",
                    params={"dialog_id": dialog.dialog_id}, purpose="Responder el diálogo que mostré."))
                if result.status != StepStatus.VERIFIED:
                    raise HandsError("verification_failed", "no se confirmó la respuesta al diálogo")
            finally:
                self.ctx.dialog_response = None

    async def _execute(self, spec, params, timeout_s):
        async with WorkDeadline(timeout_s) as deadline:
            self._action_deadlines.add(deadline)
            try:
                outcome = await self.executor.execute(self.ctx, spec, params)
                browser = self.executor.browser
                if spec.route == "browser" and spec.name != "browser.respond_dialog" and browser is not None:
                    wait = getattr(browser, "wait_dialogs", None)
                    if wait is not None:
                        await wait()
                return outcome
            finally:
                self._action_deadlines.discard(deadline)

    # --- act -------------------------------------------------------------------------
    async def act(self, action: ActionRequest, *,
                  verify: Callable[[ActionOutcome], Awaitable[bool]] | None = None,
                  describe: str = "") -> ActionOutcome:
        self._check_limits()
        await self.wait_running()
        try:
            spec, params = tools_mod.validate(action)
        except HandsError as error:
            fields = ", ".join((error.detail or {}).get("fields", ())) or action.tool
            return await self._record(action, "desktop", StepStatus.FAILED, attempted=False,
                                      summary=f"Acción no válida ({fields[:200]}): se descartó sin ejecutarse.",
                                      error=error.code, risk=RiskKind.NORMAL)
        route = spec.route if spec.route != "meta" else "desktop"
        if spec.route == "desktop":
            self.desktop_used = True
            await self._ensure_guard()
        if describe:
            self._set_current(describe)

        # Observación fresca del objetivo para la política.
        ctx = PolicyContext(scope=self.scope, task_pids=frozenset(self.ctx.task_pids),
                            task_hwnds=frozenset(self.ctx.task_hwnds), stop_hotkey=self._stop_hotkey)
        if self.ctx.dialog_response is not None:
            ctx.extra["dialog_response_id"] = self.ctx.dialog_response[0]
            ctx.extra["dialog_response_text"] = self.ctx.dialog_response[2]
        window_label = getattr(params, "window", None)
        try:
            if spec.route == "desktop" and isinstance(window_label, str):
                ctx.window = await self.executor.observe_window(self.ctx, window_label)
            element = getattr(params, "element", None)
            if (spec.route == "desktop" and not spec.read_only and isinstance(element, str)
                    and ctx.window is not None and any(w.matches(ctx.window) for w in self.scope.input_windows)):
                self.executor.element_window(self.ctx, window_label, element)
                ctx.desktop_element = await self.executor.desktop.element(
                    element, hwnd=ctx.window.hwnd, expect_pid=ctx.window.pid)
                observed = next(e for e in self.ctx.snapshots[window_label].elements if e.ref == element)
                if _control_identity(ctx.desktop_element) != _control_identity(observed):
                    raise HandsError("target_changed", "El control cambió después de observarlo.")
            if spec.route == "browser" and self.ctx.web is not None:
                ctx.extra["page_url"] = self.ctx.web.page.url
            if spec.route == "browser" and isinstance(element, str):
                ctx.web_element = self.executor.web_element(self.ctx, element)
                if ctx.web_element is None:
                    # Sin el elemento observado la política no puede juzgarlo
                    # (contraseña, envío): no se actúa a ciegas.
                    raise HandsError("target_changed", "ese elemento no está en la última observación de la página")
        except HandsError as error:
            self._consecutive_failures += 1
            return await self._record(action, route, StepStatus.FAILED, attempted=False,
                                      summary="El objetivo cambió o ya no existe; hay que volver a observar.",
                                      error=error.code, risk=RiskKind.NORMAL)

        decision: PolicyDecision = self.policy.check(action, spec, params, ctx)
        if decision.verdict == "escalate" and decision.grant and decision.grant in self._refused:
            # el usuario ya dijo que no a ESTA acción: no se le vuelve a preguntar.
            self._consecutive_failures += 1
            return await self._record(action, route, StepStatus.BLOCKED, attempted=False,
                                      summary="Ya me dijiste que no a esto; no lo hice.",
                                      error="escalation_required", risk=decision.risk)
        if decision.verdict == "deny":
            self._consecutive_failures += 1
            return await self._record(action, route, StepStatus.BLOCKED, attempted=False,
                                      summary=decision.reason, error="policy_denied", risk=decision.risk)
        if decision.verdict == "escalate":
            allowed = await self._ask(Escalation(risk=decision.risk, question=_question(decision, spec, params),
                                                 action=action, kind="permission"))
            if not allowed:
                if decision.grant:
                    self._refused.add(decision.grant)
                self._consecutive_failures += 1
                return await self._record(action, route, StepStatus.BLOCKED, attempted=False,
                                          summary="No lo permitiste; no lo hice.",
                                          error="escalation_required", risk=decision.risk)
            if decision.grant:
                # El «sí» queda ligado a ESTA acción exacta (su huella), no al riesgo.
                approvals = tuple(dict.fromkeys((*self.scope.approvals, decision.grant)))
                self.ctx.scope = self.scope.model_copy(update={"approvals": approvals})
                await self._persist_scope(self.ctx.scope)

        if spec.desktop_input or (spec.route == "desktop" and not spec.read_only):
            if self.control.user_input and self._pause_on_input:
                self.control.request_pause("Detecté que usas el mouse o el teclado.")
        # Justo antes del efecto: una parada, una pausa o el límite de tiempo
        # que llegaron mientras se observaba o se esperaba al usuario ganan siempre.
        await self.wait_running()
        if self.elapsed_s() > self.scope.limits.max_duration_s:
            raise TaskLimit("time")
        if spec.route == "desktop" and window_label and ctx.window is not None:
            try:  # revalidar tras cualquier espera: pudo cambiar todo
                await self.executor.observe_window(self.ctx, window_label)
                if ctx.desktop_element is not None:
                    current = await self.executor.desktop.element(
                        params.element, hwnd=ctx.window.hwnd, expect_pid=ctx.window.pid)
                    old = ctx.desktop_element
                    if _control_identity(current) != _control_identity(old):
                        raise HandsError("target_changed", "El control cambió mientras esperaba.")
            except HandsError as error:
                return await self._record(action, route, StepStatus.FAILED, attempted=False,
                                          summary="La ventana cambió mientras esperaba.",
                                          error=error.code, risk=RiskKind.NORMAL)

        if spec.route == "meta":
            return ActionOutcome(status=StepStatus.OBSERVED, attempted=False, summary="")

        params, timeout_s = self._bounded(spec, params)
        prepared = await self.executor.prepare(self.ctx, spec, params)
        seq = await self._begin(action, route, decision.risk, reversal=prepared)
        if self.control.stop.is_set():  # la parada llegó mientras se anotaba el paso
            await self._finish(seq, action, route, StepStatus.SKIPPED, attempted=False, summary="Detenido antes de actuar.",
                               error="stopped", risk=decision.risk, shield=True)
            raise TaskStopped()
        try:
            outcome = await self._execute(spec, params, timeout_s)
            if verify is not None and outcome.status in (StepStatus.VERIFIED, StepStatus.UNCERTAIN,
                                                          StepStatus.OBSERVED):
                ok = await verify(outcome)
                outcome = outcome.model_copy(update={
                    "status": StepStatus.VERIFIED if ok else StepStatus.FAILED,
                    "error_code": None if ok else "verification_failed",
                    "summary": outcome.summary if ok else (outcome.summary + " La comprobación no coincidió.")[:400],
                })
        except asyncio.CancelledError:
            status = StepStatus.SKIPPED if spec.read_only else StepStatus.UNCERTAIN
            await self._finish(seq, action, route, status, attempted=not spec.read_only,
                               summary="Detenido a mitad del paso." if not spec.read_only else "Detenido.",
                               error="stopped", risk=decision.risk, shield=True)
            raise
        except asyncio.TimeoutError:
            outcome = ActionOutcome(status=StepStatus.UNCERTAIN if not spec.read_only else StepStatus.FAILED,
                                    attempted=not spec.read_only, error_code="timeout",
                                    summary="El paso no terminó a tiempo; su efecto es incierto." if not spec.read_only
                                    else "La lectura no terminó a tiempo.")
        except HandsError as error:
            attempted = bool(error.attempted) and not spec.read_only
            status = StepStatus.UNCERTAIN if attempted else (
                StepStatus.BLOCKED if error.code in ("policy_denied", "protected_target") else StepStatus.FAILED)
            detail = error.detail or {}
            reversal = prepared
            if attempted and spec.name in ("files.move", "files.rename") and detail.get("file_id"):
                # Movimiento sin confirmar: su identidad permite comprobarlo o
                # deshacerlo más tarde sin adivinar qué objeto se movió.
                reversal = {**(prepared or {}), "file_id": detail["file_id"]}
            reason = str(detail.get("reason") or "")
            if reason in ("guard_down", "guard_blind"):
                # El vigilante de entrada dejó de ver el teclado y el mouse: no
                # se actúa a ciegas; el siguiente paso de escritorio lo rearma.
                self._guard_started = False
            outcome = ActionOutcome(status=status, attempted=attempted, error_code=error.code,
                                    detail={k: v for k, v in detail.items() if k in ("sent", "total", "state", "reason")},
                                    summary=_REASON_SUMMARY.get(reason) or _ERROR_SUMMARY.get(error.code, "El paso falló."),
                                    reversal=reversal)
        except Exception as error:  # noqa: BLE001 - fallo interno: el paso no queda «en curso»
            await self._finish(seq, action, route, StepStatus.SKIPPED if spec.read_only else StepStatus.UNCERTAIN,
                               attempted=not spec.read_only, error="internal", risk=decision.risk, shield=True,
                               summary="Fallo interno a mitad del paso; su efecto es incierto." if not spec.read_only
                               else "Fallo interno al leer.")
            logger.error("Manos: fallo interno en %s (%s)", spec.name, type(error).__name__)
            raise
        if outcome.error_code == "user_input":
            self.control.user_input = True
            self.control.request_pause("Detecté que usas el mouse o el teclado.")
        if outcome.error_code == "stopped" or self.control.stop.is_set():
            await self._finish(seq, action, route, outcome.status, attempted=outcome.attempted,
                               summary=outcome.summary, error=outcome.error_code, risk=decision.risk,
                               outcome=outcome)
            raise TaskStopped()
        if outcome.status in (StepStatus.FAILED, StepStatus.BLOCKED):
            self._consecutive_failures += 1
        elif outcome.status in (StepStatus.VERIFIED, StepStatus.OBSERVED):
            self._consecutive_failures = 0
        if self._observe_outcome is not None:
            self._observe_outcome(self.ctx, action, outcome)
        await self._finish(seq, action, route, outcome.status, attempted=outcome.attempted,
                           summary=outcome.summary, error=outcome.error_code, risk=decision.risk,
                           outcome=outcome)
        return outcome

    def _bounded(self, spec: tools_mod.ToolSpec, params: Any) -> tuple[Any, float]:
        """Ninguna acción dura más que el tiempo que le queda a la tarea."""
        remaining = self.remaining_s()
        if spec.name == "shell.run":
            wanted = getattr(params, "timeout_s", None) or self.executor.command_timeout_s
            capped = max(1, min(int(wanted), int(remaining) or 1))
            if capped != getattr(params, "timeout_s", None):
                params = params.model_copy(update={"timeout_s": capped})
            return params, capped + 10  # el adaptador corta primero y mata el árbol
        return params, min(spec.timeout_s, remaining + 5) + 5

    # --- diario ---------------------------------------------------------------------
    async def _begin(self, action: ActionRequest, route: str, risk: RiskKind,
                     reversal: dict[str, Any] | None = None) -> int:
        self._seq += 1
        seq = self._seq
        # La identidad previa (p. ej. del archivo que se va a mover) queda en el
        # diario ANTES del efecto: tras una caída se comprueba sin repetir nada.
        record = StepRecord(seq=self._seq, tool=action.tool, route=route, status=StepStatus.RUNNING,
                            decided_by=action.decided_by, risk=risk, started_at=self._clock(),
                            summary=action.purpose[:400], params=_safe_params(action.params),
                            reversal=reversal)
        self.steps.append(record)
        await self._record_step(record)
        return seq

    async def _finish(self, seq: int, action: ActionRequest, route: str, status: StepStatus, *,
                      attempted: bool, summary: str, error: str | None, risk: RiskKind,
                      outcome: ActionOutcome | None = None, shield: bool = False) -> None:
        previous = self.steps[seq - 1]
        reversal = outcome.reversal if outcome else None
        if reversal is None and status is StepStatus.UNCERTAIN:
            reversal = previous.reversal  # sin confirmar: se conserva la identidad previa
        record = previous.model_copy(update={
            "status": status, "summary": summary[:400], "error_code": error, "finished_at": self._clock(),
            "detail": _safe_detail(outcome.detail if outcome else {}),
            "reversal": reversal, "attempted": attempted,
        })
        self.steps[seq - 1] = record
        write = self._record_step(record)
        if shield:
            await asyncio.shield(write)
        else:
            await write

    async def _record(self, action: ActionRequest, route: str, status: StepStatus, *, attempted: bool,
                      summary: str, error: str | None, risk: RiskKind) -> ActionOutcome:
        seq = await self._begin(action, route if route != "meta" else "desktop", risk)
        outcome = ActionOutcome(status=status, attempted=attempted, summary=summary, error_code=error)
        await self._finish(seq, action, route, status, attempted=attempted, summary=summary,
                           error=error, risk=risk, outcome=outcome)
        return outcome


_ERROR_SUMMARY = {
    "target_gone": "La ventana o el elemento ya no existe.",
    "target_changed": "El objetivo cambió desde que lo observé.",
    "not_foreground": "Otra ventana tomó el foco; no seguí escribiendo.",
    "protected_target": "Ese objetivo es de Shoko; no actúo sobre él.",
    "stopped": "Detenido.",
    "timeout": "El paso no terminó a tiempo.",
    "user_input": "Te detecté usando el mouse o el teclado y pausé.",
    "pattern_unsupported": "Ese control no admite esa acción.",
    "read_only": "Ese campo es de solo lectura.",
    "verification_failed": "La comprobación no coincidió.",
    "policy_denied": "La política de Manos no lo permite.",
    "collision": "Ya existe algo con ese nombre; no sobrescribo.",
    "out_of_scope": "Eso está fuera del espacio autorizado.",
    "host_unavailable": "El control del escritorio no respondió.",
    "browser_unavailable": "El navegador de Shoko no está disponible.",
    "navigation_changed": "La página cambió desde que la observé.",
    "not_found": "No encontré el objetivo.",
    "unsupported": "Esa acción no está disponible aquí.",
    "unavailable_platform": "Esa ruta no está disponible en esta plataforma.",
    "io_error": "El sistema de archivos devolvió un error.",
    "process_failed": "El proceso terminó con error.",
    "invalid_args": "Parámetros inválidos.",
}

# Motivos concretos que dan los adaptadores (detail["reason"]): el resumen
# dice qué pasó sin inventar un efecto.
_REASON_SUMMARY = {
    "password_field": "El foco estaba en un campo de contraseña; no escribí nada ahí.",
    "focus_unknown": "No pude saber qué campo tenía el foco; no escribí a ciegas.",
    "focus_changed": "El foco cambió de campo mientras escribía; paré.",
    "ref_window": "Ese elemento no es de la ventana indicada; no actué.",
    "global_shortcut": "Ese atajo actúa sobre todo el sistema; no lo envié.",
    "not_executable": "Solo se abren programas del catálogo; eso no es uno.",
    "guard_down": "El vigilante de mouse y teclado dejó de funcionar; lo reinicio antes de seguir.",
    "guard_blind": "El vigilante de mouse y teclado no veía la entrada; lo reinicio antes de seguir.",
    "hung": "La aplicación no responde; no actué sobre ella.",
    "executable_not_allowed": "Solo se usa Edge o Chrome como navegador de Shoko.",
    "guard_lost": "El navegador de Shoko perdió su guardián de envíos y lo cerré; se reabre limpio al seguir.",
    "focus_moved": "La página movió el foco mientras escribía; paré (lo escrito es incierto).",
    "input_elsewhere": "El texto fue a parar fuera del campo; paré (lo escrito es incierto).",
    "sensitive_changed": "Cambió un campo sensible de la página mientras escribía; paré.",
    "target_sensitive": "Ese campo es sensible (contraseña, código o pago); no escribo ahí.",
    "download_mismatch": "La página inició otra descarga distinta de la pedida; la cancelé.",
    "multiple_downloads": "La página inició varias descargas a la vez; no acepté ninguna a ciegas.",
    "popup_connection_unavailable": "No se completó la conexión. Revisa el aviso del navegador y vuelve a pedir la tarea.",
    "popup_handoff_failed": "No pude conectar la ventana que abrió la página; conservé las pestañas anteriores.",
    "download_not_file": "El botón no produjo un archivo descargable completo. Revisa si la página pide otro paso.",
    "download_too_large": "La descarga de este botón supera los 64 MiB admitidos.",
    "download_incomplete": "La descarga llegó incompleta. No guardé ese archivo como terminado.",
    "document_missing": "No encontré un PDF en esta pestaña. Abre el documento que quieres leer.",
    "document_ambiguous": "Hay varios PDF en esta pestaña. Abre el que quieres leer en su propia pestaña.",
    "document_too_large": "El PDF supera los 16 MiB que puedo leer en este momento.",
    "document_fetch": "No pude obtener el PDF desde esta pestaña. Prueba abriéndolo directamente en el navegador.",
    "document_not_pdf": "La página devolvió otro contenido en lugar del PDF solicitado.",
}


def _question(decision: PolicyDecision, spec: tools_mod.ToolSpec, params: Any) -> str:
    """Pregunta de la escalada: el motivo fijo de la política y, cuando hace
    falta para decidir, la acción concreta (el comando y su carpeta)."""
    question = decision.reason
    command = getattr(params, "command", None)
    if spec.route == "terminal" and isinstance(command, str):
        subdir = getattr(params, "subdir", "") or ""
        where = f" (en {subdir[:80]})" if subdir else ""
        # Los motivos del clasificador son fragmentos («instala… paquetes»):
        # se presentan como una pregunta completa.
        question = f"Este comando {question[:240].rstrip('.')}. ¿Lo permito solo esta vez?\nComando{where}: {command}"
    if len(question) > 600:
        question = question[:599] + "…"
    return question


_PARAM_TEXT_KEYS = ("text", "new", "old", "query")


def _safe_params(params: dict[str, Any]) -> dict[str, Any]:
    """Parámetros para el diario (cifrado): textos largos recortados y sin
    credenciales. Un texto que parece una clave no se guarda, ni siquiera el
    que la política rechazó por eso."""
    from asuna.hands.journal import redact_text
    from asuna.security.redaction import contains_secret_material

    out: dict[str, Any] = {}
    for key, value in params.items():
        if isinstance(value, str) and key in (*_PARAM_TEXT_KEYS, "command", "url"):
            if contains_secret_material(value, ()):
                out[key] = "[retirado: parecía una credencial]"
                continue
            value = redact_text(value[:2000], 2000) + ("…" if len(value) > 2000 else "")
        out[key] = value
    return out


def _safe_detail(detail: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in (detail or {}).items():
        if isinstance(value, str) and len(value) > 20000:
            out[key] = value[:20000]
        else:
            out[key] = value
    return out
