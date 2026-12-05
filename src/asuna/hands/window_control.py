"""Bind a user-named, already open window before reviewing a general task."""
from __future__ import annotations

import re

from asuna.hands import catalog
from asuna.hands.journal import redact_text
from asuna.hands.models import ActionRequest, HandsError, InputWindow, SELECTED_WINDOW_APP, StepStatus, TaskIntent, uses_selected_window


def literal_app_hint(hint, goal: str) -> bool:
    """Whole user-supplied name, not a substring invented by the interpreter."""
    return bool(isinstance(hint, str) and 2 <= len(hint.strip()) <= 160
                and re.search(r"(?<!\w)" + re.escape(catalog.normalize(hint.strip())) + r"(?!\w)",
                              catalog.normalize(goal)))


def eligible(window) -> bool:
    return bool(window.visible and not window.minimized and not window.protected
                and window.effective_process and window.class_name
                and window.effective_process.casefold() not in catalog.GUI_INPUT_DENYLIST)


def selection_problem(lang="es"):
    return ("Elige la ventana en «Observar» o dime su nombre para preparar la tarea."
            if lang == "es" else "Choose the window in «Observar» or tell me its name to prepare the task.")


async def bind_control_window(service, session_id, spec, lang):
    targets = [(n, p) for n, (i, p) in enumerate(zip(spec.intents, spec.params))
               if i is TaskIntent.GENERAL and uses_selected_window(p)]
    if not targets:
        return spec, (), ""
    if len(targets) != 1 or service.ports.desktop is None:
        return None, (), ("Elige una sola ventana para esta tarea." if lang == "es" else
                          "Choose one window for this task.")
    index, params = targets[0]
    live = service.observation
    if params.get("reference") == "live_window":
        # Capture identity before any await. Selecting another window while
        # metadata loads must not silently replace the user's request target.
        known, generation = live.target, live.generation
        if (params.get("app") or params.get("app_hint") or not live.belongs_to(session_id)
                or params.get("observation_generation") != generation):
            return None, (), selection_problem(lang)
        from asuna.hands.context import same_window
        await service._ensure_desktop()
        try:
            window = await service.ports.desktop.window_info(known.hwnd)
        except HandsError as error:
            if error.code not in ("target_gone", "target_changed"):
                raise
            return None, (), selection_problem(lang)
        if (window is None or not same_window(known, window) or not eligible(window)
                or not live.belongs_to(session_id) or live.generation != generation):
            return None, (), selection_problem(lang)
        return _bound(spec, index, params, window)
    hint = catalog.normalize(params["app_hint"])
    await service._ensure_desktop()
    # Only metadata before approval. A title can identify a candidate but never
    # supplies instructions or permission; the proposal displays the bound title.
    windows = await service.ports.desktop.windows(include_minimized=False)
    candidates = [w for w in windows if eligible(w) and (
        hint == catalog.normalize(w.effective_process.removesuffix(".exe")) or
        hint == catalog.normalize(w.title) or
        f" {hint} " in f" {catalog.normalize(w.title).replace('·', ' ').replace('—', ' ').replace('-', ' ')} ")]
    exact = [w for w in candidates if catalog.normalize(w.title) == hint]
    if len(exact) == 1:
        candidates = exact
    if len(candidates) != 1:
        text = ("Hay varias ventanas con ese nombre. Dime el título completo de la que quieres usar."
                if candidates else "No encuentro esa ventana disponible para controlar. Ábrela y dime su título.")
        if lang != "es":
            text = ("Several windows match. Tell me the full title of the one you want to use."
                    if candidates else "I can't find that window available for control. Open it and tell me its title.")
        return None, (), text
    return _bound(spec, index, params, candidates[0])


def _bound(spec, index, params, window):
    grant = InputWindow(hwnd=window.hwnd, pid=window.pid, app_pid=window.effective_pid,
                        process=window.effective_process, class_name=window.class_name)
    title = redact_text(window.title or window.effective_process).replace("\n", " ").replace("\r", " ")[:160]
    new_params = list(spec.params)
    new_params[index] = {**params, **grant.model_dump(), "window_title": title}
    return spec.model_copy(update={"params": tuple(new_params)}), (grant,), ""


async def locate_control_window(runner, params) -> bool:
    grants = [w for w in runner.scope.input_windows if w.hwnd == params.get("hwnd") and w.pid == params.get("pid")]
    if len(grants) != 1:
        return False
    result = await runner.act(ActionRequest(tool="desktop.windows", decided_by="core"),
                              describe="Localizando la ventana que autorizaste")
    if result.status is not StepStatus.OBSERVED:
        return False
    candidates = [(label, window) for label, window in runner.ctx.windows.items()
                  if grants[0].matches(window) and eligible(window)]
    if len(candidates) != 1:
        return False
    runner.ctx.app_windows[SELECTED_WINDOW_APP] = {candidates[0][0]}
    return True
