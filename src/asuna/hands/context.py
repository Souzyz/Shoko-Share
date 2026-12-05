"""Referencias efímeras entre tareas: identidad observada, nunca permisos.

No conserva capturas, controles ni texto de páginas. Una referencia caduca y
debe revalidarse antes de convertirse en una propuesta nueva.
"""
from __future__ import annotations

import re
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from asuna.hands.journal import redact_text
from asuna.hands.models import ActionOutcome, ActionRequest, StepStatus, TaskIntent, TaskSpec, WindowInfo


@dataclass(repr=False)
class WindowContext:
    task_id: str
    observed_at: datetime
    windows: dict[tuple[int, int], WindowInfo] = field(default_factory=dict)
    image_observed: bool = False


class HandsContext:
    """Memoria acotada por conversación y por ventana realmente utilizada."""

    def __init__(self, *, ttl: timedelta = timedelta(minutes=15), capacity: int = 32):
        self.ttl = ttl
        self.capacity = capacity
        self._sessions: OrderedDict[str, WindowContext] = OrderedDict()
        self._recent: OrderedDict[str, OrderedDict[tuple[int, int], tuple[WindowInfo, datetime]]] = OrderedDict()
        from asuna.hands.resource_context import ResourceContext
        self.resources = ResourceContext(ttl, capacity)

    def observe(self, session_id: str | None, task_id: str, ctx,
                action: ActionRequest, outcome: ActionOutcome, now: datetime) -> None:
        if not session_id:
            return
        self.resources.observe(session_id, task_id, ctx, action, outcome, now)
        if action.tool.startswith(("browser.", "files.", "shell.", "code.")) \
                and outcome.status in (StepStatus.VERIFIED, StepStatus.OBSERVED):
            # Un cambio de actividad vuelve ambigua «esa ventana»; no rescatar
            # silenciosamente una app usada antes de trabajar en otra ruta.
            self._sessions.pop(session_id, None)
            return
        # Enumerar ventanas no expresa que el usuario haya elegido una de ellas.
        label = action.params.get("window") or (outcome.observation or {}).get("window")
        if not action.tool.startswith(("desktop.", "spotify.")) or not isinstance(label, str):
            return
        window = ctx.windows.get(label)
        if window is None:
            return
        if outcome.error_code in ("target_gone", "target_changed", "protected_target") \
                or action.tool == "desktop.close":
            self._sessions.pop(session_id, None)
            return
        if outcome.status not in (StepStatus.VERIFIED, StepStatus.OBSERVED) or window.protected:
            return
        recent = self._recent.setdefault(session_id, OrderedDict())
        key = (window.hwnd, window.pid)
        recent[key] = (window, now)
        recent.move_to_end(key)
        while len(recent) > 8:
            recent.popitem(last=False)
        self._recent.move_to_end(session_id)
        while len(self._recent) > self.capacity:
            self._recent.popitem(last=False)
        current = self._sessions.get(session_id)
        if current is None or current.task_id != task_id:
            current = WindowContext(task_id, now)
            self._sessions[session_id] = current
        current.observed_at = now
        current.windows[(window.hwnd, window.pid)] = window
        if action.tool == "desktop.describe":
            current.image_observed = True
        self._sessions.move_to_end(session_id)
        while len(self._sessions) > self.capacity:
            self._sessions.popitem(last=False)

    def window(self, session_id: str, now: datetime) -> WindowInfo | None:
        current = self._sessions.get(session_id)
        if current is None:
            return None
        age = now - current.observed_at
        if age < timedelta(0) or age > self.ttl:
            self._sessions.pop(session_id, None)
            return None
        # Varias ventanas en la tarea anterior: «ella» no elige la última por azar.
        return next(iter(current.windows.values())) if len(current.windows) == 1 else None

    def forget(self, session_id: str) -> None:
        self._sessions.pop(session_id, None)
        self._recent.pop(session_id, None)

    def other_window(self, session_id: str, now: datetime) -> WindowInfo | None:
        """The other of two recently used windows, relative to the last one.

        Chat being foreground does not erase which app Manos just used. More
        than two candidates is ambiguous; merely enumerated windows never enter.
        """
        recent = self._recent.get(session_id)
        if recent is None:
            return None
        for key, (_, at) in list(recent.items()):
            if not timedelta(0) <= now - at <= self.ttl:
                recent.pop(key)
        return next(iter(recent.values()))[0] if len(recent) == 2 else None

    def window_image(self, session_id: str, now: datetime):
        window = self.window(session_id, now)
        row = self._sessions.get(session_id)
        return (window, row.observed_at) if window is not None and row.image_observed else (None, None)

    def projection(self, session_id: str | None, task_id: str, now: datetime) -> tuple[str, datetime | None]:
        if not session_id:
            return "", None
        resources = self.resources.projection(session_id, task_id, now)
        if resources[0]:
            return resources
        current = self._sessions.get(session_id)
        if current is None or current.task_id != task_id or not timedelta(0) <= now - current.observed_at <= self.ttl:
            return "", None
        if len(current.windows) != 1:
            return f"{len(current.windows)} ventanas utilizadas; indica cuál para continuar", current.observed_at
        window = next(iter(current.windows.values()))
        title = redact_text(window.title or window.effective_process).replace("\n", " ").replace("\r", " ")[:160]
        return f"«{title}» · monitor {window.monitor}", current.observed_at


_TARGET = r"(?:esa\s+ventana|esta\s+ventana|la\s+otra\s+ventana|la\s+ventana|that\s+window|this\s+window|the\s+other\s+window|the\s+window|it)"
_MOVE = re.compile(
    r"^(?:ponl[oa]|muevel[oa]|lleval[oa]|mandal[oa]|pasal[oa]|"
    r"(?:mueve|pon|coloca|lleva|move|put|send)\s+" + _TARGET + r")\s+"
    r"(?:en|al|a\s+la|a|hacia|to|on|onto|in)\s+(?:el\s+|la\s+|the\s+)?"
    r"(?P<which>otro|otra|other|segundo|segunda|second|primer|primero|primera|first|[123])\s+"
    r"(?:monitor|pantalla|screen|display)$")
_LOOK = re.compile(r"^(?:(?:mira|observa|describe|revisa|look\s+at|check)\s+" + _TARGET + r"|miral[oa])$")
_STATE = re.compile(r"^(?:(?P<attached>maximizal[oa]|minimizal[oa]|restaural[oa])|"
                    r"(?P<verb>maximiza|minimiza|restaura|maximize|minimize|restore)\s+" + _TARGET + r")$")


def parse_followup(text: str) -> TaskSpec | None:
    from asuna.hands.intent import normalize, _strip_prefix

    norm, _ = _strip_prefix(normalize(text))
    norm = re.sub(r"(?:[,\s]+(?:por\s+favor|please|shoko))+$", "", norm)
    params = {"reference": "other_window" if re.search(r"\b(?:otra ventana|other window)\b", norm) else "last_window"}
    intent = TaskIntent.ARRANGE_WINDOWS
    if match := _MOVE.fullmatch(norm):
        which = match["which"]
        params.update(targets=[], monitor={"primer": 1, "primero": 1, "primera": 1, "first": 1,
                                           "segundo": 2, "segunda": 2, "second": 2,
                                           "1": 1, "2": 2, "3": 3}.get(which))
        if which in ("otro", "otra", "other"):
            params["other_monitor"] = True
    elif _LOOK.fullmatch(norm):
        intent = TaskIntent.OBSERVE_WINDOW
    elif match := _STATE.fullmatch(norm):
        verb = match["attached"] or match["verb"]
        params.update(targets=[], monitor=None, state=("maximized" if verb.startswith("maxim")
                      else "minimized" if verb.startswith("minim") else "normal"))
    else:
        return None
    return TaskSpec(goal=text.strip()[:2000], intents=(intent,), params=(params,))


async def bind_reference(service, session_id: str, spec: TaskSpec, lang: str):
    """Revalidación solo de metadatos. No lee contenido ni mueve la ventana."""
    if not any(p.get("reference") in ("last_window", "other_window") for p in spec.params):
        return spec, ""
    other = any(p.get("reference") == "other_window" for p in spec.params)
    live = service.observation
    known = (live.target if not other and live.belongs_to(session_id) else
             (service.context.other_window if other else service.context.window)(session_id, service.now()))
    missing = ("No tengo una ventana reciente y única a la que referir eso. Dime qué aplicación quieres usar."
               if lang == "es" else
               "I don't have a recent, unambiguous window for that reference. Tell me which app you mean.")
    if known is None or service.ports.desktop is None:
        return None, missing
    from asuna.hands.models import HandsError
    try:
        await service._ensure_desktop()
        fresh = await service.ports.desktop.window_info(known.hwnd)
    except HandsError:
        fresh = None
    if fresh is None or not same_window(known, fresh) or fresh.protected or not fresh.visible:
        service.context.forget(session_id)
        return None, ("La ventana anterior se cerró o cambió. Dime qué aplicación quieres usar ahora."
                      if lang == "es" else
                      "The previous window closed or changed. Tell me which app you want to use now.")
    bound = []
    for raw in spec.params:
        if raw.get("reference") not in ("last_window", "other_window"):
            bound.append(raw)
            continue
        p = {**raw, "reference": "last_window", "hwnd": fresh.hwnd, "pid": fresh.pid, "process": fresh.effective_process,
             "app_pid": fresh.effective_pid, "class_name": fresh.class_name,
             "window_title": redact_text(fresh.title or fresh.effective_process).replace("\n", " ")[:160]}
        if p.get("other_monitor"):
            others = [m.index for m in await service.ports.desktop.monitors() if m.index != fresh.monitor]
            if len(others) != 1:
                return None, ("Dime el número del monitor de destino; no hay un único «otro monitor»."
                              if lang == "es" else
                              "Tell me the destination monitor number; there isn't a unique other monitor.")
            p["monitor"] = others[0]
            p.pop("other_monitor")
        bound.append(p)
    return spec.model_copy(update={"params": tuple(bound)}), ""


def same_window(known: WindowInfo, fresh: WindowInfo) -> bool:
    return (known.hwnd, known.pid, known.effective_pid, known.effective_process, known.class_name) == (
        fresh.hwnd, fresh.pid, fresh.effective_pid, fresh.effective_process, fresh.class_name)


def matches_reference(window: WindowInfo, params: dict) -> bool:
    return (window.hwnd == params.get("hwnd") and window.pid == params.get("pid")
            and window.effective_pid == params.get("app_pid", window.effective_pid)
            and window.effective_process == params.get("process", window.effective_process)
            and window.class_name == params.get("class_name", window.class_name))
