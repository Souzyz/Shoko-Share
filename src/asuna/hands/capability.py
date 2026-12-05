"""Ruta conversacional de Manos (determinista, sin proveedor).

- Una petición de PC del usuario produce una PROPUESTA con su alcance exacto; la
  tarea solo empieza con su «sí» (texto, voz dictada o botón).
- Mientras hay una tarea activa, «para», «pausa», «continúa», «¿cómo vas?» y
  las respuestas a una decisión pendiente se atienden sin llamar al modelo.
- Los textos son plantillas del núcleo que describen el plan o leen el diario;
  jamás afirman un efecto sin un paso comprobado.
"""

from __future__ import annotations

import asyncio
import os
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Literal

from asuna.hands import catalog, intent as intent_mod
from asuna.hands.models import (
    HandsError, HandsEvidence, TaskIntent, TaskLimits, TaskScope, TaskSnapshot, TaskSpec,
    TaskState, Workspace, uses_selected_window,
)

_NEEDS_WORKSPACE = frozenset({
    TaskIntent.ORGANIZE_FILES, TaskIntent.FILE_OPERATION, TaskIntent.RUN_TESTS, TaskIntent.RUN_COMMAND,
    TaskIntent.START_APP_SERVER, TaskIntent.FIX_PROJECT, TaskIntent.OPEN_PROJECT,
    TaskIntent.ATTACH_FILE, TaskIntent.OPEN_FOLDER, TaskIntent.READ_FILE, TaskIntent.RESEARCH_WEB,
})
# Pruebas y su configuración: en «investiga y corrige» son la comprobación, así
# que la tarea no puede editarlas (si no, bastaría con cambiar la prueba).
TEST_PATHS: tuple[str, ...] = (
    "tests/*", "test/*", "__tests__/*", "spec/*", "*/tests/*", "*/test/*", "*/__tests__/*",
    "test_*.py", "*/test_*.py", "*_test.py", "*_test.go", "*.test.*", "*.spec.*",
    "conftest.py", "*/conftest.py", "pytest.ini", "tox.ini", "setup.cfg", "noxfile.py", "pyproject.toml",
    "package.json", "jest.config.*", "vitest.config.*", "karma.conf.*", ".mocharc*", "phpunit.xml*",
)
from asuna.hands.service import HandsService, ProposalBusy, TaskBusy
from asuna.storage.timefmt import utc_now

Lang = Literal["en", "es"]

# Órdenes de control: el mensaje ENTERO tiene que ser la orden (con cortesías
# alrededor). «para mañana tengo examen», «sigue sin funcionar el wifi» o
# «continúa con la explicación» son conversación, no control de la tarea.
_POLITE = r"(?:(?:oye|hey|ok|okay|bueno|ya|shoko|mira)[\s,]+)*(?:por\s+favor[\s,]+)?"
_TAIL = r"(?:[\s,]+(?:por\s+favor|ya|ahora|shoko|please|now|gracias))*"


def _full(words: str) -> re.Pattern[str]:
    return re.compile(rf"^{_POLITE}(?:{words}){_TAIL}$")


_YES = (r"si|claro|ok|okay|va|sale|dale|hazlo|hazla|adelante|empieza|procede|confirmo|confirma|autorizo|"
        r"permitelo|permitela|permito|yes|yep|sure|go|go\s+ahead|do\s+it")
_CONFIRM = _full(rf"(?:{_YES})(?:[\s,]+(?:{_YES}|por\s+favor|please))*")
_REJECT = _full(r"no|nop|nope|nel|cancela(?:la|lo)?|mejor\s+no|no\s+gracias|olvidalo|nada|"
                r"no\s+(?:la|lo)\s+hagas|no\s+(?:lo|la)\s+permitas|no\s+permitas\s+eso|cancel|don'?t|no\s+thanks")
_STOP = _full(r"(?:para|parale|detente|deten(?:la|lo)?|alto|stop|basta|abort|cancela\s+la\s+tarea)"
              r"(?:\s+(?:la\s+tarea|todo|the\s+task|everything))?")
_PAUSE = _full(r"pausa(?:la)?(?:\s+la\s+tarea)?|espera(?:\s+un\s+(?:momento|segundo))?|pause(?:\s+the\s+task)?|"
               r"hold\s+on|wait")
_RESUME = _full(r"(?:continua|sigue|reanuda(?:la)?|continue|resume|go\s+on|ya\s+puedes\s+seguir|listo,?\s+sigue)"
                r"(?:\s+(?:con\s+la\s+tarea|la\s+tarea|the\s+task))?")
_REVERT = _full(r"(?:deshaz|revierte|undo|revert)\s+(?:lo\s+que\s+hiciste|los\s+cambios\s+de\s+la\s+tarea|"
                r"la\s+(?:ultima\s+)?tarea|what\s+you\s+did|the\s+(?:last\s+)?task|your\s+changes)"
                r"(?:\s+en\s+(?:la\s+pc|la\s+computadora|mi\s+pc|los\s+archivos))?"
                r"|(?:regresa|devuelve)\s+(?:los\s+)?archivos\s+a\s+(?:donde\s+estaban|su\s+lugar)")
_STATUS = _full(r"como\s+va(?:s)?\s+(?:con\s+)?la\s+tarea|que\s+paso\s+con\s+la\s+tarea|estado\s+de\s+la\s+tarea|"
                r"(?:ya\s+)?terminaste\s+la\s+tarea|how\s+is\s+the\s+task(?:\s+going)?|task\s+status")


def _norm(text: str) -> str:
    return intent_mod.normalize(text)


# Una pregunta de la tarea tiene que llevar este tiempo a la vista antes de
# que un «sí» del chat la conteste (un «sí» repetido no aprueba la siguiente).
QUESTION_MIN_VISIBLE_S = 1.5


@dataclass(frozen=True)
class HandsReply:
    text: str
    evidence: tuple[HandsEvidence, ...] = ()
    task_id: str | None = None


def _ev(kind: str, task_id: str, status: str = "ok") -> HandsEvidence:
    return HandsEvidence(action_kind=kind, task_id=task_id, status=status, occurred_at=utc_now())


class HandsCapability:
    def __init__(self, service: HandsService, *, workspaces: tuple = (), downloads_dir: str | None = None) -> None:
        self._service = service
        self._workspaces = workspaces
        self._downloads = downloads_dir or str(Path(os.environ.get("USERPROFILE", "~")).expanduser()
                                                / "Downloads" / "Shoko")
        from asuna.hands.understanding import Clarifications
        self._clarifications = Clarifications()

    @property
    def service(self) -> HandsService:
        return self._service

    def routes(self) -> tuple[str, ...]:
        return self._service.available_routes()

    def screen_reference(self, session_id):
        return self._service.observation.reference(session_id)

    # --- detección ------------------------------------------------------------
    def detect(self, text: str) -> intent_mod.HandsRequest | None:
        if not self.routes():
            return None
        from asuna.hands.understanding import continuation_kind
        if continuation_kind(text):
            return intent_mod.HandsRequest(spec=None, looks_like_pc=True)
        if _REVERT.fullmatch(_norm(text)):
            spec = TaskSpec(goal=text.strip()[:2000], intents=(TaskIntent.REVERT,), params=({},))
            return intent_mod.HandsRequest(spec=spec, looks_like_pc=True)
        from asuna.hands.context import parse_followup
        from asuna.hands.resource_context import parse_resource_followup
        if spec := parse_resource_followup(text):
            return intent_mod.HandsRequest(spec=spec, looks_like_pc=True)
        if spec := parse_followup(text):
            return intent_mod.HandsRequest(spec=spec, looks_like_pc=True)
        return intent_mod.parse(text, self._workspaces)

    def _reference_types(self, session_id: str) -> tuple[str, ...]:
        context, now = self._service.context, self._service.now()
        refs = []
        if self._service.observation.belongs_to(session_id):
            refs.extend(("live_window", "last_window", "last_image"))
        if context.window(session_id, now):
            refs.append("last_window")
        if context.other_window(session_id, now):
            refs.append("other_window")
        if context.resources.unique("tab", session_id, now):
            refs.append("last_tab")
        file = context.resources.unique("file", session_id, now)
        if file:
            refs.append("last_file")
        from asuna.hands.file_observation import IMAGE_EXTENSIONS
        if context.window_image(session_id, now)[0] or context.resources._row(
                context.resources.page_images, session_id, now) or (file and Path(file.path).suffix.lower() in IMAGE_EXTENSIONS):
            refs.append("last_image")
        return tuple(dict.fromkeys(refs))

    def can_understand(self, session_id: str, text: str) -> bool:
        from asuna.hands.understanding import relevant
        planner = self._service.planner
        return bool(self.routes() and planner and planner.interpretation_enabled and relevant(
            text, pending=self._clarifications.get(session_id, self._service.now()) is not None,
            reference=bool(self._reference_types(session_id))))

    async def understand(self, session_id: str, text: str):
        from dataclasses import replace
        from asuna.hands.understanding import Understanding, continuation_kind, repeats_selected_window
        from asuna.hands.window_control import selection_problem
        live = self._service.observation
        generation = live.generation if live.belongs_to(session_id) else None
        planner = self._service.planner
        if planner is None:
            return Understanding()
        pending = self._clarifications.get(session_id, self._service.now())
        messages = pending.messages if pending else ()
        kind = continuation_kind(text)
        task_context = pending.task_context if pending else None
        if kind:
            task_context = await self._service.recent_request(session_id)
        if kind == "repeat" and task_context is None:
            question = "¿Qué quieres que repita y sobre qué ventana, página o archivo?"
            self._clarifications.put(session_id, (text,), question, self._service.now())
            return Understanding(question=question, is_pc_task=True)
        if (task_context and repeats_selected_window(text)
                and len(task_context.get("steps", ())) == 1
                and task_context["steps"][0].get("intent") == "general"):
            history = (*task_context.get("request_history", ()), task_context["user_request"])
            question = ""
            if generation is None or not live.belongs_to(session_id) or live.generation != generation:
                question = selection_problem()
            elif len(history) > 8:
                question = "Esta tarea acumula varios cambios. Dime la petición completa actual para seguir sin perder detalles."
            if question:
                self._clarifications.put(session_id, (text,), question, self._service.now(), task_context)
                return Understanding(question=question, is_pc_task=True)
            params = {"reference": "live_window", "observation_generation": generation}
            if task_context.get("result_checks"):
                params["completion_checks"] = task_context["result_checks"]
            self._clarifications.clear(session_id)
            return Understanding(spec=TaskSpec(goal=text.strip()[:2000], intents=(TaskIntent.GENERAL,),
                params=(params,), request_history=history), is_pc_task=True)
        replacing = None
        paused = False
        if task_context and (kind == "revise" or (pending and task_context.get("revision"))):
            task_context = {**task_context, "revision": True}
            if task_context["state"] in ("working", "paused", "needs_intervention", "proposed"):
                replacing = task_context["task_id"]
                active = self._service.active_snapshot()
                if active and active.task_id == replacing and active.session_id == session_id:
                    # Interpretation can take seconds or fail. Stop the old plan
                    # at its next action boundary before waiting for the model.
                    paused = await self._service.pause(replacing)
        try:
            result = await asyncio.wait_for(planner.understand(text, routes=self.routes(),
                workspaces=self._workspaces, previous=messages, question=pending.question if pending else "",
                references=self._reference_types(session_id), task_context=task_context),
                timeout=self._service.settings.interpret_timeout_s)
        except asyncio.TimeoutError:
            result = Understanding(question="No pude interpretar la petición a tiempo. Inténtalo de nuevo.",
                                   is_pc_task=True, called=True)
        except Exception:
            if not paused:
                raise
            result = Understanding(question="No pude interpretar el cambio. ¿Qué quieres hacer ahora?",
                                   is_pc_task=True, called=True)
        if result.spec and any(i is TaskIntent.GENERAL and p.get("reference") == "live_window"
                              for i, p in zip(result.spec.intents, result.spec.params)):
            if generation is None or not live.belongs_to(session_id) or live.generation != generation:
                result = Understanding(question=selection_problem(), is_pc_task=True, called=result.called)
            else:
                params = tuple({**p, "observation_generation": generation}
                               if i is TaskIntent.GENERAL and p.get("reference") == "live_window" else p
                               for i, p in zip(result.spec.intents, result.spec.params))
                result = replace(result, spec=result.spec.model_copy(update={"params": params}))
        if paused and not result.spec:
            question = result.question or "¿Qué quieres hacer ahora?"
            result = replace(result, is_pc_task=True, question=(
                "Dejé la tarea anterior en pausa. " + question +
                " Puedes decir «continúa» para retomarla o «para» para detenerla."))
        if result.question:
            self._clarifications.put(session_id, (*messages, text), result.question, self._service.now(), task_context)
        else:
            self._clarifications.clear(session_id)
        return replace(result, replaces_task_id=replacing if result.spec and result.is_pc_task else None)

    async def _revert_spec(self, session_id: str, spec: TaskSpec) -> tuple[TaskSpec, TaskScope | None, str]:
        """La última tarea terminada de la sesión con cambios reversibles."""
        latest = await self._service.latest(session_id)
        if latest is None or latest.active:
            return spec, None, "revert_none"
        items = []
        for step in latest.steps:
            rev = step.reversal or {}
            status = step.status.value
            if (step.tool in ("files.move", "files.rename") and rev.get("file_id") and rev.get("dst")
                    and status in ("verified", "uncertain")):
                # Un movimiento incierto también se ofrece: antes de tocarlo se
                # comprueba por identidad que de verdad está donde se movió.
                items.append({"kind": "move", "src": rev["src"], "dst": rev["dst"], "file_id": rev["file_id"],
                              "size": rev.get("size", 0), "is_dir": rev.get("is_dir", False)})
            elif status != "verified":
                continue
            elif step.tool in ("code.edit", "files.write") and rev.get("original") is not None and not rev.get("created"):
                items.append({"kind": "edit", "path": rev["path"], "original": rev["original"],
                              "new_sha256": rev["new_sha256"]})
        record = await self._service._journal.get(latest.task_id)
        scope_data = (record.data.get("scope") if record else None) or {}
        workspaces = tuple(Workspace.model_validate(w) for w in scope_data.get("workspaces", ()))
        if not items or not workspaces:
            return spec, None, "revert_none"
        # Carpetas que creó la tarea: deshacer no las borra (sería borrar); se dice.
        created_dirs = [str((s.reversal or {}).get("created_dir")) for s in latest.steps
                        if s.tool == "files.mkdir" and s.status.value == "verified"
                        and (s.reversal or {}).get("created_dir")]
        new_spec = spec.model_copy(update={"params": ({"items": items, "of": latest.task_id,
                                                       "title": latest.title, "created_dirs": created_dirs},)})
        settings = self._service.settings
        scope = TaskScope(routes=("files",), workspaces=workspaces[:1],
                          limits=TaskLimits(max_steps=max(settings.max_steps, 4 * len(items) + 4),
                                            max_duration_s=settings.max_duration_s))
        return new_spec, scope, ""

    async def explorer_folder(self) -> str | None:
        """«Esta carpeta»: la ruta de la ventana del Explorador en primer plano.

        Lectura puntual y de solo lectura para entender la petición del usuario
        (solo la barra de dirección; nada se guarda). La ruta se muestra en la
        propuesta para que él la confirme."""
        port = self._service.ports.desktop
        if port is None:
            return None
        try:
            await self._service._ensure_desktop()
            candidates = [w for w in await port.windows(include_minimized=False)
                          if w.effective_process == "explorer.exe" and w.class_name == "CabinetWClass"
                          and not w.protected and w.visible and not w.minimized]
            active = [w for w in candidates if w.foreground]
            chosen = active or candidates
            if len(chosen) == 1:
                window = chosen[0]
                return await port.folder_path(window.hwnd, window.pid)
        except Exception:  # noqa: BLE001 - sin ruta: se pregunta al usuario
            return None
        return None

    # --- control de la tarea activa y propuesta pendiente ------------------------
    async def handle_control(self, session_id: str, text: str, lang: Lang) -> HandsReply | None:
        norm = _norm(text)
        service = self._service
        if service.observation.belongs_to(session_id) and re.fullmatch(
                r"(?:deja de (?:mirar|observar)|(?:apaga|deten) (?:la )?observacion|stop (?:watching|observing))"
                r"(?: (?:la pantalla|mi pantalla|the screen))?", norm):
            service.observation.stop()
            return HandsReply("Dejé de observar la ventana." if lang == "es" else "I stopped observing the window.")
        pending_clarification = self._clarifications.get(session_id, service.now())
        if pending_clarification and (pending_clarification.task_context or {}).get("revision") \
                and _CONFIRM.fullmatch(norm) and not await service.other_proposal_pending(session_id):
            # A bare yes cannot supply the new target or revive the superseded
            # proposal while its replacement still needs clarification.
            return HandsReply(pending_clarification.question)
        if pending_clarification and (_REJECT.fullmatch(norm) or _STOP.fullmatch(norm)):
            self._clarifications.clear(session_id)
            active = service.active_snapshot()
            if not (_STOP.fullmatch(norm) and active and active.session_id in (None, session_id)):
                return HandsReply("De acuerdo, dejo esa petición." if lang == "es" else "Okay, I'll drop that request.")
        snap = service.active_snapshot()
        # Solo la conversación donde nació la tarea la controla por chat (el
        # botón, la bandeja y el atajo global la detienen desde cualquier sitio).
        if snap is not None and snap.session_id not in (None, session_id):
            snap = None
        if snap is not None:
            if snap.state is TaskState.NEEDS_INTERVENTION and snap.escalation is not None:
                dialog_answer = re.fullmatch(r'(?:responde(?: al di[aá]logo)?|answer(?: the dialog)?)\s+[«"“](.{0,2000})[»"”][.!?]*', text.strip(), re.I | re.S)
                if snap.escalation.kind == "dialog" and snap.escalation.text_response and dialog_answer:
                    decided = await service.decide(snap.task_id, True, snap.escalation.escalation_id, dialog_answer.group(1))
                    return HandsReply(_t(lang, "decision_yes" if decided else "new_question"),
                                      (_ev("task_decision", snap.task_id, "ok" if decided else "failed"),), snap.task_id)
                yes, no = bool(_CONFIRM.fullmatch(norm)), bool(_REJECT.fullmatch(norm))
                if (yes or no) and await service.other_proposal_pending(session_id):
                    return None  # el «sí» es de la propuesta de memoria o recordatorio de este chat
                if yes and snap.escalation.manual_only:
                    return HandsReply(snap.escalation.question, (_ev("task_status", snap.task_id),), snap.task_id)
                raised = snap.escalation.raised_at
                if (yes or no) and raised is not None and \
                        (service.now() - raised).total_seconds() < QUESTION_MIN_VISIBLE_S:
                    # La pregunta apareció hace un instante: ese «sí» (p. ej. uno
                    # repetido) era para la anterior, no para esta.
                    return HandsReply(_t(lang, "new_question") + "\n" + snap.escalation.question,
                                      (_ev("task_status", snap.task_id),), snap.task_id)
                if yes or no:
                    decided = await service.decide(snap.task_id, yes, snap.escalation.escalation_id)
                    key = ("decision_yes" if yes else "decision_no") if decided else "new_question"
                    return HandsReply(_t(lang, key), (_ev("task_decision", snap.task_id,
                                                          "ok" if decided else "failed"),), snap.task_id)
            if _STOP.fullmatch(norm):
                stopped = await service.stop(snap.task_id)
                text_out = _t(lang, "stopped") + ("\n\n" + stopped.report if stopped and stopped.report else "")
                return HandsReply(text_out, (_ev("task_stopped", snap.task_id),), snap.task_id)
            if _PAUSE.fullmatch(norm):
                await service.pause(snap.task_id)
                return HandsReply(_t(lang, "paused"), (_ev("task_paused", snap.task_id),), snap.task_id)
            if _RESUME.fullmatch(norm):
                resumed = await service.resume(snap.task_id)
                if not resumed:
                    current = await service.snapshot(snap.task_id)
                    message = (current.escalation.question if current and current.escalation is not None
                               else _status_text(current or snap, lang))
                    return HandsReply(message, (_ev("task_status", snap.task_id),), snap.task_id)
                if pending_clarification and (pending_clarification.task_context or {}).get("task_id") == snap.task_id:
                    self._clarifications.clear(session_id)
                return HandsReply(_t(lang, "resumed"), (_ev("task_resumed", snap.task_id),), snap.task_id)
            if _STATUS.fullmatch(norm):
                return HandsReply(_status_text(snap, lang), (_ev("task_status", snap.task_id),), snap.task_id)
            return None
        if service.active_task_id() is None and _STOP.fullmatch(norm):
            # Tarea terminada que dejó servidores en marcha: «para» los detiene.
            latest = await service.latest(session_id)
            if latest is not None and latest.services:
                stopped = await service.stop_services(latest.task_id)
                return HandsReply(_t(lang, "services_stopped", n=stopped), (_ev("task_stopped", latest.task_id),),
                                  latest.task_id)
        pending = await service.pending(session_id)
        if pending is not None:
            if _CONFIRM.fullmatch(norm):
                try:
                    started = await service.accept(pending.task_id)
                except TaskBusy:
                    return HandsReply(_t(lang, "busy"), (), pending.task_id)
                except HandsError:
                    return HandsReply(_t(lang, "expired"), (_ev("task_started", pending.task_id, "failed"),), pending.task_id)
                return HandsReply(_t(lang, "started", desktop=started.desktop),
                                  (_ev("task_started", started.task_id),), started.task_id)
            if _REJECT.fullmatch(norm):
                await service.reject(pending.task_id)
                return HandsReply(_t(lang, "rejected"), (_ev("task_rejected", pending.task_id),), pending.task_id)
            return None
        if _STATUS.fullmatch(norm):
            latest = await service.latest(session_id)
            if latest is not None and latest.state not in (TaskState.PROPOSED, TaskState.REJECTED, TaskState.EXPIRED):
                return HandsReply(_status_text(latest, lang), (_ev("task_status", latest.task_id),), latest.task_id)
        return None

    # --- nueva petición -----------------------------------------------------------
    async def handle_request(self, session_id: str, request: intent_mod.HandsRequest, lang: Lang,
                             interpreted: TaskSpec | None = None, *, replaces_task_id: str | None = None) -> HandsReply:
        spec = interpreted or request.spec
        if spec is None:
            return HandsReply(_t(lang, "not_understood"))
        self._clarifications.clear(session_id)
        observation = self._service.observation
        if observation.matches(session_id, spec):
            return HandsReply(await observation.answer(session_id, spec.observation_question or spec.goal))
        if TaskIntent.RESEARCH_WEB in spec.intents:
            from asuna.hands.research import request_problem
            problem = request_problem(spec, lang)
            if problem:
                return HandsReply(problem)
        from asuna.hands.context import bind_reference
        from asuna.hands.resource_context import bind_resource
        spec, problem = bind_resource(self._service, session_id, spec, lang)
        if spec is None:
            return HandsReply(problem)
        spec, problem = await bind_reference(self._service, session_id, spec, lang)
        if spec is None:
            return HandsReply(problem)
        read_windows = ()
        if TaskIntent.OBSERVE_WINDOW in spec.intents:
            from asuna.hands.observation import bind_window
            spec, read_windows, problem = await bind_window(self._service, spec, lang)
            if spec is None:
                return HandsReply(problem)
        from asuna.hands.window_control import bind_control_window
        original_goal = spec.goal
        spec, input_windows, problem = await bind_control_window(self._service, session_id, spec, lang)
        if spec is None:
            context = await self._service.recent_request(session_id)
            self._clarifications.put(session_id, (original_goal,), problem, self._service.now(), context)
            return HandsReply(problem)
        if spec.intents == (TaskIntent.REVERT,):
            spec, scope, problem = await self._revert_spec(session_id, spec)
            if scope is None:
                return HandsReply(_t(lang, problem))
            try:
                snap = await self._service.propose(session_id, spec, scope, "Deshacer cambios de la tarea anterior")
            except TaskBusy:
                return HandsReply(_t(lang, "busy"))
            except ProposalBusy:
                return HandsReply(_t(lang, "proposal_busy"))
            n = len(spec.params[0]["items"])
            plan = [(f"deshacer {n} cambio(s) comprobados de «{spec.params[0]['title']}», en orden inverso, "
                     "solo si cada archivo sigue siendo el mismo") if lang == "es" else
                    (f"undo {n} verified change(s) from «{spec.params[0]['title']}», in reverse order, "
                     "only where each file is still the same")]
            text = _t(lang, "proposal", plan=plan, hotkey=_hotkey_label(self._service.settings.stop_hotkey))
            return HandsReply(text, (_ev("task_proposed", snap.task_id),), snap.task_id)
        wanted = list(intent_mod.routes_for(spec))
        if "browser" in wanted and self._service.settings.browser_mode == "personal":
            if await self._service.browser_connection_status() != "connected":
                return HandsReply(
                    "Para usar tu navegador, abre la extensión «Manos de Shoko» en la pestaña que quieras "
                    "y pulsa «Conectar esta pestaña». Si aún no aparece, abre Manos → Navegador en mi app: "
                    "ahí están los pasos para añadirla. Después vuelve a pedirme la tarea."
                    if lang == "es" else
                    "To use your browser, open the Manos de Shoko extension on the tab you want and select "
                    "«Conectar esta pestaña». If it isn't installed yet, open Manos → Navegador in my app "
                    "for the setup steps. Then ask me for the task again.")
        if any(i is TaskIntent.START_APP_SERVER for i in spec.intents) and "browser" in self.routes():
            wanted.append("browser")  # abrir la app levantada en el navegador de Shoko
        if any(i is TaskIntent.OPEN_PROJECT for i in spec.intents):
            wanted.append("desktop")
        routes = tuple(dict.fromkeys(r for r in wanted if r in self.routes()))
        missing = [r for r in intent_mod.routes_for(spec) if r not in self.routes()]
        if not routes or ("browser" in missing and TaskIntent.RESEARCH_WEB in spec.intents) \
                or ("desktop" in missing and any(i in (TaskIntent.OPEN_APP, TaskIntent.TYPE_TEXT)
                                                        for i in spec.intents)) \
                or (("files" in missing or "terminal" in missing) and any(
                    i in _NEEDS_WORKSPACE for i in spec.intents)):
            return HandsReply(_t(lang, "unavailable"))
        apps = tuple(dict.fromkeys(p.get("app") for i, p in zip(spec.intents, spec.params)
                                   if i is not TaskIntent.OBSERVE_WINDOW and p.get("app")
                                   and p.get("app") != "browser"))
        if any(i is TaskIntent.OPEN_PROJECT for i in spec.intents):
            apps = tuple(dict.fromkeys((*apps, "vscode")))
        # Espacio de trabajo (carpeta o proyecto) para archivos y terminal.
        workspaces: tuple[Workspace, ...] = ()
        location_note = ""
        if any(i in _NEEDS_WORKSPACE for i in spec.intents):
            # Recipes use one authorized workspace. Never silently redirect a
            # later clause to the first folder when its root is different.
            roots = {os.path.normcase(os.path.normpath(p["folder"]))
                     for i, p in zip(spec.intents, spec.params)
                     if i in _NEEDS_WORKSPACE and p.get("folder")}
            if len(roots) > 1:
                return HandsReply(_t(lang, "one_folder"))
            loc = next((p for p in spec.params if p.get("folder") or p.get("deictic") or p.get("folder_hint")), {})
            folder = loc.get("folder")
            if folder is None and loc.get("deictic"):
                folder = await self.explorer_folder()
                if folder:
                    location_note = "explorer"
            if not folder:
                question = _t(lang, "need_folder")
                self._clarifications.put(session_id, (spec.goal,), question, self._service.now())
                return HandsReply(question)
            # Una unidad de red caída puede tardar: fuera del hilo de Qt.
            problem = await asyncio.to_thread(self._check_folder, folder)
            if problem:
                return HandsReply(_t(lang, problem))
            kind = loc.get("kind") or ("folder" if any(i is TaskIntent.ORGANIZE_FILES for i in spec.intents) else "project")
            workspaces = (Workspace(kind=kind, root=os.path.normpath(folder),
                                    label=loc.get("workspace_name") or os.path.basename(os.path.normpath(folder))),)
        allow_trash = bool(re.search(r"\b(?:borra|elimina|limpia|tira|manda\s+a\s+la\s+papelera|delete|remove|"
                                     r"trash|clean\s+up)\b", intent_mod.normalize(spec.goal)))
        settings = self._service.settings
        readonly = TEST_PATHS if any(i is TaskIntent.FIX_PROJECT for i in spec.intents) else ()
        scope = TaskScope(
            routes=routes, apps=apps, read_windows=read_windows, input_windows=input_windows, workspaces=workspaces,
            allow_trash=allow_trash, readonly=readonly,
            downloads_dir=self._downloads if "browser" in routes else None,
            limits=TaskLimits(max_steps=settings.max_steps, max_duration_s=settings.max_duration_s,
                              max_retries_per_step=settings.max_retries_per_step,
                              max_consecutive_failures=settings.max_consecutive_failures),
        )
        title = plan_title(spec)
        if replaces_task_id is not None:
            old = await self._service.snapshot(replaces_task_id)
            if old is None or old.session_id != session_id:
                return HandsReply(_t(lang, "expired"))
            if old.state is TaskState.PROPOSED:
                await self._service.reject(old.task_id)
            elif old.active:
                await self._service.stop(old.task_id)
                if self._service.active_task_id() is not None:
                    return HandsReply("Estoy terminando de detener la tarea anterior. Pídeme el cambio de nuevo en un momento."
                                      if lang == "es" else "I'm still stopping the previous task. Ask for the change again in a moment.")
        try:
            snap = await self._service.propose(session_id, spec, scope, title)
        except TaskBusy:
            return HandsReply(_t(lang, "busy"))
        except ProposalBusy:
            return HandsReply(_t(lang, "proposal_busy"))
        plan = plan_lines(spec, lang, personal_browser=settings.browser_mode == "personal")
        for p in spec.params:
            if p.get("reference_label"):
                plan.insert(0, ("Referencia anterior: " if lang == "es" else "Previous reference: ") + str(p["reference_label"]))
        if workspaces:
            where = workspaces[0].root
            label = ("Carpeta autorizada" if lang == "es" else "Authorized folder") + f": {where}"
            if location_note == "explorer":
                label += (" (la que tienes abierta en el Explorador)" if lang == "es"
                          else " (the one open in File Explorer)")
            plan.insert(0, label)
        if allow_trash:
            plan.append("puedo mandar archivos a la Papelera (recuperable); nunca borro sin papelera sin preguntarte"
                        if lang == "es" else "I may send files to the Recycle Bin (recoverable); never permanent deletes without asking")
        if scope.downloads_dir and any(i is TaskIntent.DOWNLOAD for i in spec.intents):
            plan.append(("Descargas en" if lang == "es" else "Downloads go to") + f": {scope.downloads_dir}")
        text = _t(lang, "proposal", plan=plan, desktop="desktop" in routes,
                  browser="browser" in routes, hotkey=_hotkey_label(settings.stop_hotkey),
                  terminal="terminal" in routes)
        return HandsReply(text, (_ev("task_proposed", snap.task_id),), snap.task_id)

    def _check_folder(self, folder: str) -> str | None:
        if not re.match(r"^[A-Za-z]:\\", folder) or not os.path.isdir(folder):
            return "folder_missing"
        norm = os.path.normcase(os.path.normpath(folder))
        for protected in self._service._policy.protected_roots:
            p = os.path.normcase(os.path.normpath(protected))
            # Dentro de lo protegido se rechaza; un proyecto que CONTIENE rutas
            # protegidas se admite (la política niega tocar esas subrutas).
            if norm == p or norm.startswith(p + os.sep):
                return "folder_protected"
        if len(norm) <= 3:
            return "folder_root"
        return None


# --- textos ---------------------------------------------------------------------

def _hotkey_label(chord: str) -> str:
    names = {"ctrl": "Ctrl", "alt": "Alt", "shift": "Mayús", "end": "Fin", "win": "Win", "esc": "Esc"}
    return "+".join(names.get(p, p.upper() if len(p) <= 3 else p.capitalize()) for p in chord.split("+"))


def plan_title(spec: TaskSpec) -> str:
    parts = []
    for intent, p in zip(spec.intents, spec.params):
        entry = catalog.by_id(p.get("app", "")) if p.get("app") else None
        if intent is TaskIntent.OPEN_APP:
            parts.append(f"Abrir {entry.label if entry else 'aplicación'}")
        elif intent is TaskIntent.TYPE_TEXT:
            parts.append("escribir texto")
        elif intent is TaskIntent.ARRANGE_WINDOWS:
            parts.append("acomodar ventanas")
        elif intent is TaskIntent.WEB_SEARCH:
            parts.append("buscar en la web")
        elif intent is TaskIntent.BROWSE:
            parts.append("abrir una página")
        elif intent is TaskIntent.OBSERVE_BROWSER and p.get("visual"):
            parts.append("mirar las imágenes de la pestaña")
        elif intent is TaskIntent.OBSERVE_BROWSER and p.get("document"):
            page = p.get("document_page")
            parts.append(f"leer la página {page} del PDF" if page else "leer el PDF del navegador")
        else:
            parts.append(_INTENT_TITLE.get(intent, intent.value.replace("_", " ")))
    title = ", ".join(parts)
    return (title[:1].upper() + title[1:])[:120] if title else "Tarea en la PC"


def plan_lines(spec: TaskSpec, lang: Lang, *, personal_browser: bool = False) -> list[str]:
    out: list[str] = []
    if spec.request_history:
        out.append("aplicar tu petición actual a la tarea anterior, solo en los destinos de esta propuesta"
                   if lang == "es" else "apply your current request to the previous task, only on this proposal's targets")
    for intent, p in zip(spec.intents, spec.params):
        entry = catalog.by_id(p.get("app", "")) if p.get("app") else None
        if intent is TaskIntent.OPEN_APP and p.get("app") == "browser":
            out.append("abrir el navegador de Shoko (perfil propio, sin tus sesiones)" if lang == "es"
                       else "open Shoko's own browser (separate profile, none of your sessions)")
        elif intent is TaskIntent.OPEN_APP:
            out.append(f"abrir «{entry.label}» y localizar su ventana" if lang == "es"
                       else f"open «{entry.label}» and find its window")
            if entry is not None and not entry.verified:
                # No se declara compatible una app cuyo recorrido no se comprobó.
                out.append(f"«{entry.label}» aún no tiene un recorrido comprobado con Manos en esta PC: "
                           "te diré exactamente qué quedó comprobado" if lang == "es" else
                           f"«{entry.label}» has no verified Manos walkthrough on this PC yet: I'll tell you "
                           "exactly what got verified")
        elif intent is TaskIntent.TYPE_TEXT:
            out.append(f"escribir «{p['text']}» y comprobarlo leyendo el campo" if lang == "es"
                       else f"type «{p['text']}» and check it by reading the field back")
        elif intent is TaskIntent.SPOTIFY:
            operation = p.get("operation")
            if operation in ("search", "search_play"):
                line = f"buscar «{p['query']}» en Spotify" if lang == "es" else f"search Spotify for «{p['query']}»"
                if operation == "search_play":
                    line += (" y reproducir la primera canción encontrada, comprobando el título y el avance"
                             if lang == "es" else " and play the first song found, checking its title and progress")
            else:
                line = {"pause": ("pausar Spotify y comprobarlo", "pause Spotify and verify it"),
                        "play": ("reanudar Spotify y comprobar que avanza", "resume Spotify and verify progress"),
                        "status": ("leer qué muestra el reproductor de Spotify", "read Spotify's playback status")}.get(operation, ("Spotify", "Spotify"))[lang != "es"]
            out.append(line)
        elif intent is TaskIntent.OBSERVE_WINDOW:
            title = p.get("window_title", "ventana elegida")
            out.append(f"mirar solo la ventana «{title}» con una captura puntual e interpretarla localmente; "
                       "no guardar la imagen ni hacer clics" if lang == "es" else
                       f"look only at «{title}» in a one-time screenshot and describe it with the local model; "
                       "no saved image or clicks")
        elif intent is TaskIntent.ARRANGE_WINDOWS:
            what = _targets_label(p, lang)
            where = (f" en el monitor {p['monitor']}" if lang == "es" else f" on monitor {p['monitor']}") if p.get("monitor") else ""
            if p.get("other_monitor"):
                where = " en el otro monitor" if lang == "es" else " on the other monitor"
            state = {"maximized": (" maximizada(s)", " maximized"), "minimized": (" minimizada(s)", " minimized"),
                     "normal": (" restaurada(s)", " restored")}.get(p.get("state") or "", ("", ""))
            out.append((f"acomodar {what}{where}{state[0]}" if lang == "es" else f"arrange {what}{where}{state[1]}"))
        elif intent is TaskIntent.WEB_SEARCH:
            out.append(f"buscar «{p['query']}» en el navegador de Shoko" if lang == "es"
                       else f"search «{p['query']}» in Shoko's browser")
        elif intent is TaskIntent.OBSERVE_BROWSER and p.get("visual"):
            out.append("mirar la parte visible de tu pestaña, incluidas sus imágenes, con visión local y una captura actual"
                       if lang == "es" else
                       "look at the visible part of your tab, including its images, using local vision and a fresh screenshot")
        elif intent is TaskIntent.OBSERVE_BROWSER and p.get("document"):
            page = p.get("document_page")
            out.append(("leer una copia actual del PDF de tu pestaña" + (f", página {page}" if page else "") +
                        "; extraer el texto localmente y señalar lo que no se pueda leer") if lang == "es" else
                       ("read a fresh copy of the PDF in your tab" + (f", page {page}" if page else "") +
                        "; extract text locally and identify unreadable content"))
        elif intent is TaskIntent.RESEARCH_WEB:
            from asuna.hands.research import proposal_lines
            out.extend(proposal_lines(p, lang))
        elif intent is TaskIntent.BROWSE:
            out.append(f"abrir {p['url']} en el navegador de Shoko" if lang == "es"
                       else f"open {p['url']} in Shoko's browser")
        elif intent is TaskIntent.DOWNLOAD and p.get("button"):
            out.append(f"usar el botón «{p['button']}» de la pestaña y comprobar el archivo descargado" if lang == "es" else
                       f"use the «{p['button']}» button in the tab and verify the downloaded file")
        elif intent is TaskIntent.BROWSER_TABS and p.get("operation") == "popup":
            out.append(f"usar «{p['button']}», conectar la ventana nueva y leer su contenido" if lang == "es" else
                       f"use «{p['button']}», connect the new window and read its content")
        elif intent is TaskIntent.FILL_FORM and p.get("fields"):
            out.append(f"abrir {p['url']} y llenar los campos sin pulsar Enviar" if lang == "es" else
                       f"open {p['url']} and fill the fields without pressing Submit")
            out.extend(f"{field['label']}: «{field['text']}»" for field in p["fields"])
        else:
            out.append(_INTENT_PLAN[intent][0 if lang == "es" else 1] if intent in _INTENT_PLAN
                       else intent.value.replace("_", " "))
        if intent is TaskIntent.GENERAL and uses_selected_window(p):
            title = p.get("window_title") or p.get("app_hint") or "ventana elegida"
            out.append(f'leer y manejar los controles de la ventana «{title}» solo durante esta tarea'
                       if lang == "es" else f'read and operate controls in «{title}» only during this task')
        if intent is TaskIntent.GENERAL and p.get("completion_checks"):
            from asuna.hands.completion import proposal_lines
            out.extend(proposal_lines(p, spec.execution_goal, lang))
    if personal_browser:
        out = [line.replace("abrir el navegador de Shoko (perfil propio, sin tus sesiones)",
                            "usar la pestaña que conectaste con la extensión Manos de Shoko")
               .replace("open Shoko's own browser (separate profile, none of your sessions)",
                        "use the tab you connected through the Manos de Shoko extension")
               .replace("en el navegador de Shoko", "en tu pestaña conectada")
               .replace("in Shoko's browser", "in your connected tab") for line in out]
    return out


_INTENT_TITLE = {
    TaskIntent.RESEARCH_WEB: "investigar, comparar y guardar el informe",
    TaskIntent.READ_FILE: "leer el archivo elegido",
    TaskIntent.OBSERVE_BROWSER: "leer la pestaña conectada",
    TaskIntent.OBSERVE_WINDOW: "mirar una ventana",
    TaskIntent.ORGANIZE_FILES: "organizar archivos", TaskIntent.FILE_OPERATION: "operar con archivos",
    TaskIntent.RUN_TESTS: "ejecutar las pruebas", TaskIntent.RUN_COMMAND: "ejecutar un comando",
    TaskIntent.START_APP_SERVER: "levantar la aplicación", TaskIntent.FIX_PROJECT: "investigar y corregir el error",
    TaskIntent.OPEN_PROJECT: "abrir el proyecto", TaskIntent.OPEN_FOLDER: "abrir la carpeta", TaskIntent.DOWNLOAD: "descargar un archivo",
    TaskIntent.FILL_FORM: "llenar un formulario", TaskIntent.GENERAL: "tarea en la PC",
}
_INTENT_PLAN = {
    TaskIntent.READ_FILE: ("leer el archivo elegido localmente, comprobar su identidad y mostrar un extracto o descripción",
                          "read the chosen file locally, check its identity, and show an excerpt or description"),
    TaskIntent.OBSERVE_BROWSER: ("leer el contenido visible de la pestaña conectada", "read the visible content of the connected tab"),
    TaskIntent.ORGANIZE_FILES: ("organizar los archivos sueltos en subcarpetas por tipo, sin sobrescribir nada, "
                                "y guardar cada movimiento para poder deshacerlo",
                                "sort the loose files into subfolders by type, never overwriting, and keep each "
                                "move so it can be undone"),
    TaskIntent.RUN_TESTS: ("detectar cómo se ejecutan las pruebas, ejecutarlas y leer el resultado",
                           "detect how the tests run, run them and read the result"),
    TaskIntent.START_APP_SERVER: ("iniciar la aplicación, esperar a que responda y comprobarla por HTTP local; "
                                  "seguirá en marcha hasta que la detengas",
                                  "start the app, wait until it responds and check it over local HTTP; it keeps "
                                  "running until you stop it"),
    TaskIntent.FIX_PROJECT: ("ejecutar las pruebas, investigar el error, editar el código (conservando tus "
                             "cambios) y volver a ejecutar las pruebas para comprobarlo; las pruebas y su "
                             "configuración no las modifico, porque son la comprobación",
                             "run the tests, investigate the error, edit the code (keeping your changes) and "
                             "re-run the tests to check it; I don't modify the tests or their configuration, "
                             "because they are the check"),
    TaskIntent.OPEN_PROJECT: ("abrir el proyecto en Visual Studio Code", "open the project in Visual Studio Code"),
    TaskIntent.OPEN_FOLDER: ("abrir la carpeta en el Explorador y comprobar su ruta", "open the folder in File Explorer and verify its path"),
    TaskIntent.DOWNLOAD: ("descargar el archivo y registrar su tamaño y su huella SHA-256 (no se ejecuta)",
                          "download the file and record its size and SHA-256 hash (it is never run)"),
    TaskIntent.BROWSER_TABS: ("gestionar las pestañas compartidas según tu petición y comprobar el resultado",
                              "manage shared tabs as requested and verify the result"),
    TaskIntent.ATTACH_FILE: ("identificar el archivo y adjuntarlo al campo de la página, con tu decisión antes de compartir su contenido",
                             "identify the file and attach it to the page, with your decision before sharing its content"),
    TaskIntent.FILE_OPERATION: ("hacer la operación de archivos pedida paso a paso, dentro de la carpeta",
                                "do the requested file operation step by step, inside the folder"),
    TaskIntent.FILL_FORM: ("llenar el formulario; enviarlo a otro sitio requiere tu permiso",
                           "fill the form; submitting to another site needs your permission"),
    TaskIntent.GENERAL: ("hacerlo paso a paso, observando y comprobando cada paso",
                         "do it step by step, observing and checking each step"),
}


def _targets_label(p: dict, lang: Lang) -> str:
    if p.get("hwnd") and p.get("window_title"):
        return f"la ventana «{p['window_title']}»" if lang == "es" else f"the window «{p['window_title']}»"
    names = []
    for t in p.get("targets") or []:
        if t == "task":
            names.append("las ventanas que abra esta tarea" if lang == "es" else "the windows this task opens")
        else:
            entry = catalog.by_id(t)
            names.append(f"la ventana de {entry.label}" if lang == "es" and entry else
                         f"the {entry.label} window" if entry else t)
    if p.get("deictic") and not names:
        names.append("las ventanas visibles de tu monitor principal (sin las de Shoko)" if lang == "es"
                     else "the visible windows on your main monitor (not Shoko's)")
    elif p.get("deictic"):
        names.append("si no hay, las visibles de tu monitor principal" if lang == "es"
                     else "or, if none, the visible ones on your main monitor")
    return (" y " if lang == "es" else " and ").join(names)


_TEXTS: dict[str, dict[Lang, str]] = {
    # Línea en blanco tras la lista: si no, el Markdown del chat pega las
    # notas al último paso del plan.
    "proposal": {
        "es": "Puedo hacerlo en tu PC. Plan:\n{plan}\n\n{desktop_note}{browser_note}Puedes detenerme cuando quieras "
              "con «Detener» o {hotkey}. ¿Empiezo? (sí / no)",
        "en": "I can do this on your PC. Plan:\n{plan}\n\n{desktop_note}{browser_note}You can stop me anytime with "
              "«Stop» or {hotkey}. Shall I start? (yes / no)",
    },
    "started": {"es": "Empiezo. Verás cada paso en la tarjeta de la tarea; solo te diré «hecho» con lo que quede comprobado.",
                "en": "Starting. You'll see each step on the task card; I'll only call something done once it's checked."},
    "rejected": {"es": "De acuerdo, no la hago.", "en": "Okay, I won't do it."},
    "stopped": {"es": "Detuve la tarea. No hago nada más; lo que ya ocurrió no se deshizo.",
                "en": "I stopped the task. Nothing more will run; what already happened was not undone."},
    "paused": {"es": "En pausa. Dime «continúa» o pulsa «Reanudar» cuando quieras.",
               "en": "Paused. Say «continue» or press «Resume» when you want."},
    "resumed": {"es": "Sigo. Antes de actuar vuelvo a observar, por si algo cambió.",
                "en": "Resuming. I'll look again before acting, in case something changed."},
    "one_folder": {"es": "Esta tarea menciona varias carpetas distintas. Pídeme una carpeta por tarea para aplicar cada operación en el lugar correcto.",
                   "en": "This task names several different folders. Please use one folder per task so each operation runs in the right place."},
    "decision_yes": {"es": "Entendido, lo permito solo en esta tarea y sigo.",
                     "en": "Got it — allowed for this task only. Continuing."},
    "decision_no": {"es": "Entendido, no lo hago. Sigo con lo que se pueda sin eso.",
                    "en": "Understood, I won't. I'll continue with what can be done without it."},
    "busy": {"es": "Ya estoy con otra tarea en la PC. Deténla o espera a que termine.",
             "en": "I'm already doing another task on the PC. Stop it or wait for it to finish."},
    "proposal_busy": {"es": "Hay otra propuesta pendiente de tu respuesta en este chat; resuélvela primero.",
                      "en": "There's another proposal waiting for your answer in this chat; let's settle that first."},
    "expired": {"es": "Esa propuesta ya no está vigente; pídemela otra vez.",
                "en": "That proposal is no longer valid; ask me again."},
    "not_understood": {"es": "Entiendo que quieres que haga algo en la PC, pero no sé exactamente qué. "
                             "Dime la aplicación, la carpeta o el proyecto, y el resultado que esperas.",
                       "en": "I understand you want something done on the PC, but not exactly what. "
                             "Tell me the app, folder or project, and the result you expect."},
    "unavailable": {"es": "Esa parte de Manos no está disponible en esta PC ahora.",
                    "en": "That part of Manos isn't available on this PC right now."},
    "need_folder": {"es": "¿En qué carpeta o proyecto? Dime la ruta (por ejemplo C:\\Proyectos\\demo), el nombre "
                          "de un espacio registrado, o ábrela en el Explorador y pídemelo con «esta carpeta».",
                    "en": "Which folder or project? Tell me the path (e.g. C:\\Projects\\demo), a registered "
                          "workspace name, or open it in File Explorer and say «this folder»."},
    "folder_missing": {"es": "No encuentro esa carpeta en esta PC. Revisa la ruta.",
                       "en": "I can't find that folder on this PC. Please check the path."},
    "folder_protected": {"es": "Esa carpeta guarda mis propios datos o reglas; ahí no trabajo.",
                         "en": "That folder holds my own data or rules; I don't work there."},
    "folder_root": {"es": "No trabajo sobre la raíz de un disco completo; elige una carpeta concreta.",
                    "en": "I don't work on a whole drive root; choose a specific folder."},
    "revert_none": {"es": "No encuentro cambios comprobados que pueda deshacer de la última tarea de este chat.",
                    "en": "I can't find verified changes I could undo from the last task in this chat."},
    "new_question": {"es": "La tarea acaba de hacer una pregunta nueva; revísala y respóndela (sí / no).",
                     "en": "The task just asked a new question; please read it and answer (yes / no)."},
    "services_stopped": {"es": "Detuve {n} servidor(es) que había dejado en marcha la última tarea. Detener un "
                               "proceso no deshace lo que hizo.",
                         "en": "I stopped {n} server(s) the last task had left running. Stopping a process "
                               "doesn't undo what it did."},
}


def _t(lang: Lang, key: str, **kw) -> str:
    text = _TEXTS[key][lang]
    if key == "proposal":
        plan = "\n".join(f"{i}. {line}" for i, line in enumerate(kw["plan"], 1))
        desktop_note = ""
        if kw.get("desktop"):
            desktop_note = ("Usaré tu escritorio visible: si mueves el mouse o escribes, me pongo en pausa. "
                            if lang == "es" else
                            "I'll use your visible desktop: if you move the mouse or type, I'll pause. ")
        browser_note = ""
        if kw.get("browser"):
            browser_note = ("No enviaré formularios a otros sitios sin preguntarte. " if lang == "es"
                            else "I won't submit forms to other sites without asking you. ")
        if kw.get("terminal"):
            browser_note += ("Los comandos corren en esa carpeta; instalar, publicar, borrar sin papelera o "
                             "descartar cambios de git te lo pregunto antes. " if lang == "es" else
                             "Commands run in that folder; installing, publishing, permanent deletes or "
                             "discarding git changes need your OK first. ")
        return text.format(plan=plan, desktop_note=desktop_note, browser_note=browser_note, hotkey=kw["hotkey"])
    if key == "started" and kw.get("desktop"):
        text += (" Si usas el mouse o el teclado, me pauso." if lang == "es" else " If you use the mouse or keyboard, I'll pause.")
    if key == "services_stopped":
        text = text.format(n=kw.get("n", 0))
    return text


_STATE_TEXT = {
    TaskState.WORKING: ("Sigo trabajando", "Still working"),
    TaskState.PAUSED: ("En pausa", "Paused"),
    TaskState.NEEDS_INTERVENTION: ("Necesito tu decisión", "I need your decision"),
    TaskState.COMPLETED: ("Completada", "Completed"),
    TaskState.FAILED: ("No se pudo completar", "Couldn't complete it"),
    TaskState.UNCERTAIN: ("Resultado incierto", "Uncertain result"),
    TaskState.STOPPED: ("Detenida", "Stopped"),
}


def _status_text(snap: TaskSnapshot, lang: Lang) -> str:
    head = _STATE_TEXT.get(snap.state, (snap.state.value, snap.state.value))[0 if lang == "es" else 1]
    lines = [f"{head}: {snap.title}."]
    if snap.state in (TaskState.WORKING, TaskState.PAUSED) and snap.current:
        lines.append(("Ahora: " if lang == "es" else "Now: ") + snap.current + ".")
    if snap.state is TaskState.NEEDS_INTERVENTION and snap.escalation is not None:
        lines.append(snap.escalation.question)
        if not snap.escalation.manual_only:
            lines.append("(sí / no)" if lang == "es" else "(yes / no)")
    if snap.reason and snap.state in (TaskState.PAUSED,):
        lines.append(snap.reason)
    lines.append((f"Pasos: {snap.step_count}, comprobados {snap.verified_count}, inciertos {snap.uncertain_count}."
                  if lang == "es" else
                  f"Steps: {snap.step_count}, verified {snap.verified_count}, uncertain {snap.uncertain_count}."))
    if snap.report and snap.state not in (TaskState.WORKING, TaskState.PAUSED, TaskState.NEEDS_INTERVENTION):
        lines.append(snap.report)
    return "\n".join(lines)
