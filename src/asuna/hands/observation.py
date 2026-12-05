"""Mirar desde el chat: ventana explícita, propuesta y captura local puntual."""
from __future__ import annotations

import re

from asuna.hands import catalog
from asuna.hands.journal import redact_text
from asuna.hands.models import ActionRequest, ReadWindow, StepStatus, TaskIntent, TaskSpec

_SCREEN = r"(?:(?:mi|la|esta|tu|my|the|this)\s+)?(?:pantalla|screen|escritorio|desktop)"
_LOOK = re.compile(r"^(?:mira|mirar|ve|ver|observa|observar|describe|describir|revisa|revisar|"
                   r"see|look\s+at|look|view|describe|check)\s+(?P<target>.+)$")
_WHAT = re.compile(r"^(?:que\s+(?:ves|hay)|what\s+(?:do\s+you\s+see|can\s+you\s+see|is))\s+"
                   r"(?:en|on)\s+" + _SCREEN + r"$")
_SENSITIVE = frozenset({"1password.exe", "bitwarden.exe", "keepass.exe", "keepassxc.exe",
                        "lastpass.exe", "credentialuibroker.exe", "consent.exe", "lockapp.exe"})


def parse_observation(norm: str, original: str) -> TaskSpec | None:
    body = re.sub(r"(?:\s+for\s+me|\s+please|\s+por\s+favor)$", "", norm).strip()
    # An explicit target may be followed by the question about its pixels.
    # Keep the entire original question for vision, but match the target
    # exactly. Imperative suffixes remain with the ordinary task interpreter.
    body = re.split(r"[:.]\s*(?=(?:que|cual(?:es)?|donde|cuando|por que|como|"
                    r"what|which|where|when|why|how)\b)", body, maxsplit=1)[0].strip()
    match = _LOOK.fullmatch(body)
    target = match.group("target") if match else ""
    screen = bool(re.fullmatch(_SCREEN, target) or _WHAT.fullmatch(body))
    if not screen and not match:
        return None
    app_target = re.sub(r"^(?:(?:la|el|the)\s+)?(?:ventana\s+de|window\s+of)\s+", "", target)
    app_target = re.sub(r"^(?:la|el|the)\s+", "", app_target)
    # Coincidencia completa: «mira Spotify mañana» o texto citado no es una
    # observación inmediata. Nunca deducir una app por una palabra suelta.
    entry = next((a for a in catalog.CATALOG if app_target in a.aliases), None)
    if not screen and entry is None:
        return None
    params = {"app": entry.app_id} if entry is not None else {}
    return TaskSpec(goal=original.strip()[:2000], intents=(TaskIntent.OBSERVE_WINDOW,),
                    params=(params,), interpreted_by="grammar")


async def bind_window(service, spec: TaskSpec, lang: str):
    """Solo metadatos antes del sí. Fijar HWND+PID; no leer ni capturar aquí."""
    if service.ports.desktop is None or service.ports.describe_vision is None:
        return None, (), ("La visión local no está disponible ahora; no he capturado tu pantalla."
                          if lang == "es" else
                          "Local vision is unavailable right now; I haven't captured your screen.")
    await service._ensure_desktop()
    windows = await service.ports.desktop.windows(include_minimized=False)
    candidates = [w for w in windows if w.visible and not w.minimized and not w.protected
                  and w.effective_process.casefold() not in _SENSITIVE]
    params, allowed = [], []
    for intent, raw in zip(spec.intents, spec.params):
        if intent is not TaskIntent.OBSERVE_WINDOW:
            params.append(raw)
            continue
        entry = catalog.by_id(raw.get("app", ""))
        if raw.get("reference") == "last_window":
            from asuna.hands.context import matches_reference
            matches = [w for w in candidates if matches_reference(w, raw)]
        else:
            matches = [w for w in candidates if entry is None or w.effective_process in entry.process_names
                       or (entry.app_id == "sample" and w.class_name in entry.class_names)]
        foreground = [w for w in matches if w.foreground]
        window = foreground[0] if len(foreground) == 1 else (matches[0] if len(matches) == 1 else None)
        if window is None and len(matches) > 1:
            return None, (), ("Hay varias ventanas posibles. Dime la aplicación o deja la ventana que quieres mirar en primer plano."
                              if lang == "es" else
                              "Several windows could match. Name the app or bring the window you want me to look at to the front.")
        if window is None:
            return None, (), ("No encuentro una ventana visible para mirar. Abre la aplicación y pídemelo otra vez."
                              if lang == "es" else
                              "I can't find a visible window to look at. Open the application and ask me again.")
        label = redact_text(window.title or window.effective_process).replace("\n", " ").replace("\r", " ")[:160]
        params.append({**raw, "hwnd": window.hwnd, "pid": window.pid, "window_title": label,
                       "process": window.effective_process, "app_pid": window.effective_pid,
                       "class_name": window.class_name})
        allowed.append(ReadWindow(hwnd=window.hwnd, pid=window.pid))
    return spec.model_copy(update={"params": tuple(params)}), tuple(allowed), ""


async def observe_window(r, params: dict, claims: list) -> bool:
    from asuna.hands.context import matches_reference
    windows = await r.act(ActionRequest(tool="desktop.windows", params={}, decided_by="recipe"),
                          describe="Localizando la ventana autorizada")
    if windows.status is not StepStatus.OBSERVED:
        claims.append(("Localizar la ventana para observarla", False))
        return False
    label = next((label for label, w in r.ctx.windows.items()
                  if matches_reference(w, params)
                  and w.visible and not w.minimized and not w.protected), None)
    if label is None:
        claims.append(("La ventana elegida ya no está visible; no capturé otra en su lugar", False))
        return False
    result = await r.act(ActionRequest(tool="desktop.describe", params={"window": label},
                                      decided_by="recipe"), describe="Mirando la ventana con visión local")
    description = (result.observation or {}).get("description")
    if result.status is not StepStatus.OBSERVED or not description:
        claims.append(("Interpretar la captura de la ventana; no pude comprobar su contenido", False))
        return False
    # Se acredita la observación, no la infalibilidad del modelo ni un cambio.
    claims.append(("Miré una captura puntual de la ventana autorizada. "
                   "Lectura e interpretación local (puede equivocarse):\n" + description, True))
    return True
