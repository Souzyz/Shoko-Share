"""Recetas deterministas: planes cerrados para intenciones reconocidas.

Una receta decide el siguiente paso a partir de lo que OBSERVA (no de lo que
supone): abre, busca la ventana, lee su árbol de accesibilidad, actúa y
comprueba leyendo otra vez. Todas sus acciones pasan por `runner.act`, con la
misma política y el mismo diario que el planificador con modelo.

Si una receta no puede seguir, pide ayuda concreta (`runner.need_help`) o
termina diciendo qué quedó comprobado y qué no.
"""

from __future__ import annotations

import asyncio
from typing import Any

from asuna.hands import catalog
from asuna.hands.models import ActionOutcome, ActionRequest, HandsError, StepStatus, TaskIntent
from asuna.hands.runner import RecipeResult, TaskRunner

_EDIT_ROLES = ("edit", "document")


def _a(tool: str, purpose: str = "", **params: Any) -> ActionRequest:
    return ActionRequest(tool=tool, params=params, purpose=purpose, decided_by="recipe")


def _norm(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


async def open_app(r: TaskRunner, app_id: str, claims: list) -> str | None:
    entry = catalog.by_id(app_id)
    label_name = entry.label if entry else app_id
    out = await r.act(_a("desktop.open_app", f"Abrir {label_name}", app=app_id),
                      describe=f"Abriendo {label_name}")
    if out.status is StepStatus.VERIFIED and out.observation:
        claim = (f"«{label_name}» ya estaba abierta; la traje al frente" if out.observation.get("reused")
                 else f"Abrí «{label_name}» y encontré su ventana")
        claims.append((claim, True))
        return out.observation.get("window")
    claims.append((f"Abrir «{label_name}»", False))
    return None


def _editable(elements: list[dict]) -> list[dict]:
    return [e for e in elements if e.get("role") in _EDIT_ROLES and not e.get("disabled")
            and not e.get("offscreen") and not e.get("password")
            and ("value" in e.get("can", []) or "text" in e.get("can", []))]


def _pick_editable(elements: list[dict]) -> dict | None:
    candidates = _editable(elements)
    if not candidates:
        return None
    named = [e for e in candidates if (e.get("name") or "").casefold().startswith(("texto", "text"))]
    chosen = named or candidates
    return chosen[0] if len(chosen) == 1 else None


def _editor_identity(element: dict) -> tuple[str, str, str]:
    return (element.get("role", ""), (element.get("name") or "").strip().casefold(),
            element.get("automation_id", ""))


async def _rebind_editor(r: TaskRunner, label: str, original: dict) -> dict | None:
    elements = await _snapshot(r, label)
    identity = _editor_identity(original)
    if not any(identity[1:]):
        return None  # An unnamed replacement cannot be identified just by position.
    matches = [e for e in _editable(elements) if _editor_identity(e) == identity]
    return matches[0] if len(matches) == 1 else None


async def _snapshot(r: TaskRunner, label: str) -> list[dict]:
    out = await r.act(_a("desktop.snapshot", "Leer los controles de la ventana", window=label),
                      describe="Observando la ventana")
    snapshot = r.ctx.snapshots.get(label)
    if out.status is not StepStatus.OBSERVED or snapshot is None or snapshot.truncated:
        return []
    # Use the full local tree, not the shortened model projection: a second
    # editor below its 120-node cutoff must still make selection ambiguous.
    return [{"ref": e.ref, "role": e.role, "name": e.name, "automation_id": e.automation_id,
             "disabled": not e.enabled, "offscreen": e.offscreen, "password": e.is_password, "focused": e.focused,
             "can": e.patterns} for e in snapshot.elements]


async def _read(r: TaskRunner, label: str, ref: str) -> str | None:
    out = await r.act(_a("desktop.read", "Leer el campo", window=label, element=ref),
                      describe="Comprobando el texto")
    if out.status is StepStatus.OBSERVED and out.observation and not out.observation.get("truncated"):
        return out.observation.get("text")
    return None


async def type_into(r: TaskRunner, label: str, text: str, claims: list) -> bool:
    """Escribe `text` al final del campo editable y lo comprueba leyendo.

    Si el usuario interviene a mitad, la tarea se pausa; al reanudar se vuelve a
    observar el campo y solo se escribe lo que FALTA (nunca se repite a
    ciegas lo que ya quedó escrito)."""
    elements = await _snapshot(r, label)
    target = _pick_editable(elements)
    if target is None:
        claims.append(("Identificar un único campo de texto en una lectura completa de la ventana", False))
        return False
    ref = target["ref"]
    initial = await _read(r, label, ref)
    if initial is None:
        claims.append(("Leer el contenido completo del campo antes de escribir; no introduje texto", False))
        return False
    baseline = _norm(initial)
    goal = _norm(text)
    refresh = False
    help_pending = False
    stalled, most_typed = 0, 0
    while stalled < 1 + r.scope.limits.max_retries_per_step + 3:
        stalled += 1
        if refresh:
            fresh = await _rebind_editor(r, label, target)
            if fresh is None:
                claims.append(("Identificar de nuevo el mismo campo de texto; no seguí escribiendo a ciegas", False))
                return False
            ref = fresh["ref"]
            refresh = False
        probe = await r.act(_a("desktop.read", "Leer el campo", window=label, element=ref),
                            describe="Comprobando el texto")
        if probe.status is not StepStatus.OBSERVED:
            if probe.error_code == "protected_target" or probe.status is StepStatus.BLOCKED:
                claims.append(("Leer el campo de texto (no permitido)", False))
                return False
            refresh = True
            continue
        if (probe.observation or {}).get("truncated"):
            claims.append(("Leer el campo completo para comprobar dónde continuar; no seguí escribiendo", False))
            return False
        current = _norm((probe.observation or {}).get("text") or "")
        if current == baseline + goal:
            claims.append(("Escribí el texto y lo comprobé leyendo el campo", True))
            return True
        typed = current[len(baseline):] if current.startswith(baseline) else None
        if typed is None or not goal.startswith(typed):
            # El campo cambió por otra causa (el usuario o la app): no se adivina.
            if help_pending:
                claims.append(("El contenido sigue siendo distinto del texto previsto; no añadí ni repetí texto", False))
                return False
            ok = await r.need_help("El campo cambió mientras escribía y no coincide con lo que iba a "
                                   "escribir. Revisa o restaura su contenido y pulsa «Continuar» para que lo lea de nuevo. "
                                   "Si quieres otro resultado, detén esta tarea y pídeme el cambio.")
            if not ok:
                break
            # Help does not redefine the authorized append or turn a partially
            # written goal into the new baseline (which would duplicate it).
            help_pending, refresh = True, True
            continue
        help_pending = False
        if len(typed) > most_typed:
            most_typed, stalled = len(typed), 0
            # Confirmed progress permits further recovery in a long task.
            # Runner step/time limits remain authoritative on every action.
        remaining = goal[len(typed):]
        out = await r.act(_a("desktop.type", "Escribir el texto pedido", window=label, element=ref,
                             text=remaining), describe="Escribiendo")
        if out.status is StepStatus.VERIFIED:
            final = await _read(r, label, ref)
            if final is not None and _norm(final) == baseline + goal:
                claims.append(("Escribí el texto y lo comprobé leyendo el campo", True))
                return True
            refresh = True
            continue  # Re-read a reconstructed control before deciding what remains.
        focus_changed = out.error_code == "target_changed" and out.detail.get("reason") == "focus_changed"
        if focus_changed and not r.control.user_input:
            # A renderer may recreate its own editor during typing. Resume
            # automatically only in the same foreground window and the unique,
            # matching editor that currently has focus. The next read still
            # has to prove the original baseline + a prefix of the goal.
            fresh = await _rebind_editor(r, label, target)
            if fresh and not fresh.get("focused") and r.ctx.windows[label].foreground:
                # Give a renderer one bounded chance to settle its focus. No
                # input is sent while it has not identified the target again.
                await asyncio.sleep(.1)
                fresh = await _rebind_editor(r, label, target)
            if fresh and fresh.get("focused") and r.ctx.windows[label].foreground and not r.control.user_input:
                ref = fresh["ref"]
                continue
        if out.error_code in ("user_input", "not_foreground") or focus_changed:
            if out.error_code != "user_input":
                r.control.request_pause("Otra ventana o campo tomó el foco. Reanuda cuando quieras continuar.")
            await r.wait_running()  # queda en pausa hasta que el usuario reanude
            refresh = True
            continue
        if out.error_code == "protected_target":
            claims.append(("La ventana se cerró o cambió durante la tarea; no seguí escribiendo a ciegas", False))
            return False
        if out.status is StepStatus.BLOCKED:
            claims.append(("Escribir en esa ventana (no permitido)", False))
            return False
        refresh = True
    claims.append(("Escribir el texto completo", False))
    return False


async def _monitor_count(r: TaskRunner) -> list[dict]:
    out = await r.act(_a("desktop.monitors", "Ver monitores"), describe="Observando monitores")
    return (out.observation or {}).get("monitors", [])


async def _windows(r: TaskRunner) -> list[dict]:
    out = await r.act(_a("desktop.windows", "Ver ventanas"), describe="Observando ventanas")
    return (out.observation or {}).get("windows", [])


def _match_windows(windows: list[dict], targets: list[str], r: TaskRunner) -> list[dict]:
    chosen: list[dict] = []
    for target in targets:
        entry = catalog.by_id(target)
        for w in windows:
            if w in chosen or w.get("minimized"):
                continue
            proc = (w.get("app") or "").casefold()
            info = r.ctx.windows.get(w["window"])
            if target == "task":
                browser_pid = getattr(r.executor.browser, "pid", None)
                if info is not None and (info.hwnd in r.ctx.task_hwnds or info.pid in r.ctx.task_pids
                                         or (browser_pid and info.pid == browser_pid
                                             and "browser" in r.scope.routes)):
                    chosen.append(w)
            elif entry is not None and entry.kind == "browser":
                pid = getattr(r.executor.browser, "pid", None)
                if info is not None and pid and info.pid == pid:
                    chosen.append(w)
            elif entry is not None and proc in entry.process_names:
                chosen.append(w)
            elif entry is not None and entry.app_id == "sample" and info is not None \
                    and info.class_name in entry.class_names:
                # Acomodar una ventana conocida también sirve en una petición
                # posterior. Esto no la convierte en propia ni autoriza entrada.
                chosen.append(w)
    return chosen


async def arrange(r: TaskRunner, params: dict, claims: list) -> bool:
    monitors = await _monitor_count(r)
    monitor = params.get("monitor")
    if monitor is not None and not any(m["monitor"] == monitor for m in monitors):
        claims.append((f"Usar el monitor {monitor}: solo hay {len(monitors)}", False))
        return False
    windows = await _windows(r)
    targets = list(params.get("targets") or ["task"])
    if params.get("reference") == "last_window":
        from asuna.hands.context import matches_reference
        chosen = [w for w in windows if w["window"] in r.ctx.windows
                  and matches_reference(r.ctx.windows[w["window"]], params)]
        if not chosen:
            claims.append(("La ventana elegida cambió; no moví otra en su lugar", False))
            return False
    else:
        chosen = _match_windows(windows, targets, r)
    if not chosen and params.get("deictic") and not params.get("reference"):
        # «estas ventanas»: las visibles no minimizadas del monitor principal (sin Shoko).
        primary = next((m["monitor"] for m in monitors if m.get("primary")), 1)
        chosen = [w for w in windows if not w.get("minimized") and w.get("monitor") == primary][:6]
    if not chosen:
        claims.append(("Encontrar las ventanas a acomodar", False))
        return False
    if params.get("other_monitor"):
        origins = {w.get("monitor") for w in chosen}
        others = [m["monitor"] for m in monitors if m["monitor"] not in origins]
        if len(origins) != 1 or len(others) != 1:
            claims.append(("Necesito el número del monitor de destino; «el otro» es ambiguo", False))
            return False
        monitor = others[0]
    ok_all = True
    regions = ["full"] if len(chosen) == 1 else (["left", "right"] if len(chosen) == 2 else ["full"] * len(chosen))
    state = params.get("state")
    for w, region in zip(chosen, regions):
        out = await r.act(_a("desktop.place", "Acomodar la ventana", window=w["window"], monitor=monitor,
                             region=None if state == "minimized" else region,
                             state=state if state in ("minimized", "normal") else None),
                          describe="Acomodando ventanas")
        ok = out.status is StepStatus.VERIFIED
        ok_all = ok_all and ok
        where = f" en el monitor {monitor}" if monitor else ""
        claims.append((f"Acomodé la ventana de {w.get('app') or 'la aplicación'}{where}", ok))
    return ok_all


async def browse(r: TaskRunner, params: dict, claims: list) -> bool:
    if params.get("query"):
        out = await r.act(_a("browser.search", "Buscar en la web", query=params["query"]),
                          describe="Buscando en el navegador de Shoko")
        ok = out.status is StepStatus.VERIFIED
        claims.append(("Abrí la búsqueda en el navegador de Shoko", ok))
        return ok
    url = params.get("url")
    out = await r.act(_a("browser.open", "Abrir el navegador de Shoko", url=url),
                      describe="Abriendo el navegador de Shoko")
    ok = out.status is StepStatus.VERIFIED
    claims.append((out.summary, ok))
    return ok


async def run_spec(r: TaskRunner, intents: tuple[TaskIntent, ...], params: tuple[dict, ...],
                   planner=None) -> RecipeResult:
    """Encadena las recetas de una petición en orden."""
    claims: list[tuple[str, bool]] = []
    last_window: str | None = None
    for intent, p in zip(intents, params or tuple({} for _ in intents)):
        if intent is TaskIntent.OPEN_APP:
            if p.get("app") == "browser":
                if not await browse(r, {"url": p.get("url")}, claims):
                    return RecipeResult("failed", claims)
                continue
            last_window = await open_app(r, p["app"], claims)
            if last_window is None:
                return RecipeResult("failed", claims)
        elif intent is TaskIntent.OBSERVE_BROWSER:
            from asuna.hands.browser_tasks import observe_tab
            if not await observe_tab(r, p, claims):
                return RecipeResult("failed", claims)
        elif intent is TaskIntent.OBSERVE_WINDOW:
            from asuna.hands.observation import observe_window
            if not await observe_window(r, p, claims):
                return RecipeResult("failed", claims)
        elif intent is TaskIntent.TYPE_TEXT:
            label = last_window
            if label is None and p.get("app"):
                label = await open_app(r, p["app"], claims)
            if label is None:
                claims.append(("Saber en qué ventana escribir", False))
                return RecipeResult("failed", claims)
            if not await type_into(r, label, p["text"], claims):
                return RecipeResult("failed", claims)
        elif intent is TaskIntent.ARRANGE_WINDOWS:
            if not await arrange(r, p, claims):
                return RecipeResult("failed", claims)
        elif intent in (TaskIntent.BROWSE, TaskIntent.WEB_SEARCH):
            if not await browse(r, p, claims):
                return RecipeResult("failed", claims)
        else:
            extra = await _extended(r, intent, p, claims, planner)
            if extra is None:
                return RecipeResult("uncertain", claims)
            if not extra:
                return RecipeResult("failed", claims)
    if claims and all(ok for _, ok in claims):
        return RecipeResult("completed", claims)
    return RecipeResult("uncertain" if any(ok for _, ok in claims) else "failed", claims)


async def _extended(r: TaskRunner, intent: TaskIntent, p: dict, claims: list, planner) -> bool | None:
    """Recetas de las entregas 2–4 (archivos, técnico y general)."""
    from asuna.hands import recipes_more

    return await recipes_more.run(r, intent, p, claims, planner)
