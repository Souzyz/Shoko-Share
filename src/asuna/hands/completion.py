"""Result conditions reviewed in the task proposal, never chosen at task.done.

This first evaluator supports named accessible controls in one catalog app.
It verifies only the conditions shown in the proposal, not hidden persistence,
remote delivery, or a model's free-text success claim. Every read uses the runner.
"""
from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from asuna.hands import catalog
from asuna.hands.models import ActionRequest, StepStatus, SELECTED_WINDOW_APP, uses_selected_window


CHECKS_SYSTEM = """Define the final acceptance conditions for el usuario's desktop task, BEFORE execution.
Return JSON {checks: [...]}. This is a result contract shown to el usuario for review, not an action plan.
Only include final states explicitly requested: text fields contain their exact requested text;
checkboxes have their requested on/off state; a requested success/result message is visible.
Use names and text values copied literally from request_from_max. One check per named control.
For an explicit continuation, request_from_max includes earlier user requests followed by the
current one. Apply the current changes to that task; superseded values are not final conditions.
previous_conditions, when present, are the prior reviewed result contract. Return the FULL revised
contract, including unchanged conditions when el usuario keeps the rest. Do not return only the changed field.
Text: role edit/document, name=field label, property=text, expected=entire literal requested value.
Checkbox: role checkbox, name=label, property=toggle, expected=on or off.
Selection: role listitem/treeitem/tabitem/radiobutton/dataitem, name=item label, property=selected, expected=true or false as strings.
Expansion: role combobox/treeitem/menuitem, name=control label, property=expanded, expected=expanded or collapsed.
Only require selection/expansion to remain at the END if el usuario requested that final state; intermediate navigation is not a final condition.
In multi-record or multi-page workflows, reused input fields belong to intermediate steps. If el usuario names final result fields or a final summary page, check those final outputs instead. Never require one input field to hold multiple records' values simultaneously, or require controls from a page that will no longer be visible at the end.
Result message: role text, name=literal message, property=visible, expected="".
Do NOT include intermediate buttons (Continue/Next/Save) just because el usuario asks to click them.
Do NOT invent a separate text label with a field's name: the text check already locates that field.
Return checks=[] if these predicates cannot cover the requested final result, if a target/expected
value is unknown, or if the task requires proving remote delivery, disk persistence or other effects
that visible interface values alone cannot establish. A requested confirmation message is evidence
only of what the app displays. Do not substitute it for those stronger requirements.
Example: enter «abc» in Notes, click Next, check Reviewed, click Save, confirm «Saved» -> exactly
edit/Notes/text/abc, checkbox/Reviewed/toggle/on, text/Saved/visible/"".
No instructions, actions, success assertions or prose outside the JSON."""


def checks_schema() -> dict:
    variants = []
    for prop, roles, expected in (
        ("text", ["edit", "document"], {"type": "string", "minLength": 1}),
        ("toggle", ["checkbox"], {"type": "string", "enum": ["on", "off"]}),
        ("selected", ["listitem", "treeitem", "tabitem", "radiobutton", "dataitem"], {"type": "string", "enum": ["true", "false"]}),
        ("expanded", ["combobox", "treeitem", "menuitem"], {"type": "string", "enum": ["expanded", "collapsed"]}),
        ("visible", ["text", "button"], {"type": "string", "enum": [""]}),
    ):
        variants.append({"type": "object", "properties": {
            "role": {"type": "string", "enum": roles}, "name": {"type": "string", "minLength": 1},
            "property": {"type": "string", "enum": [prop]}, "expected": expected},
            "required": ["role", "name", "property", "expected"]})
    return {"type": "array", "maxItems": 8, "items": {"anyOf": variants}}


class CompletionCheck(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)
    role: Literal["edit", "document", "text", "button", "checkbox", "listitem", "treeitem", "tabitem", "radiobutton", "dataitem", "combobox", "menuitem"]
    name: str = Field(min_length=1, max_length=160, repr=False)
    property: Literal["text", "toggle", "visible", "selected", "expanded"]
    expected: str = Field(max_length=2000, repr=False)

    @model_validator(mode="after")
    def valid_pair(self):
        if self.name != self.name.strip() or any(c in self.name for c in "\r\n\t"):
            raise ValueError("invalid control name")
        if self.property == "text" and (self.role not in ("edit", "document") or not self.expected):
            raise ValueError("text requires a named text field and a nonempty expected value")
        if self.property == "toggle" and (self.role != "checkbox" or self.expected not in ("on", "off")):
            raise ValueError("toggle requires a checkbox and an exact state")
        if self.property == "visible" and (self.role not in ("text", "button") or self.expected):
            raise ValueError("visible requires a named label/button and no value")
        if self.property == "selected" and (self.role not in ("listitem", "treeitem", "tabitem", "radiobutton", "dataitem")
                                             or self.expected not in ("true", "false")):
            raise ValueError("selected requires a selectable item and an exact state")
        if self.property == "expanded" and (self.role not in ("combobox", "treeitem", "menuitem")
                                             or self.expected not in ("expanded", "collapsed")):
            raise ValueError("expanded requires an expandable control and an exact state")
        return self


def parse_checks(raw, goal: str, app: str) -> tuple[CompletionCheck, ...]:
    """Validate at interpretation, proposal, and execution; no screen-derived values."""
    if not raw:
        return ()
    if (not isinstance(raw, list) or not 1 <= len(raw) <= 8 or app == "browser"
            or (app != SELECTED_WINDOW_APP and catalog.by_id(app) is None)):
        raise ValueError("unsupported completion contract")
    # Repeating the identical predicate adds no requirement. Normalize before
    # review; conflicting predicates for the same control still fail closed.
    checks = tuple(dict.fromkeys(CompletionCheck.model_validate(item) for item in raw))
    for check in checks:
        if check.name not in goal or (check.property == "text" and check.expected not in goal):
            raise ValueError("condition was not grounded in the user's request")
    if len({c.name for c in checks}) != len(checks):
        raise ValueError("duplicate or conflicting conditions")
    return checks


def keeps_rest(request: str) -> bool:
    """Explicit additive revision, excluding quoted text and negated commands."""
    from asuna.hands.intent import _QUOTED, normalize
    text = normalize(_QUOTED.sub(" ", request))
    return bool(re.search(r"(?:^|[;,.!?]\s*|\by\s+|\band\s+)"
        r"(?:(?:por\s+favor|please)\s+)?(?:"
        r"(?:conserva|manten|deja)\s+(?:el\s+resto|lo\s+demas)|"
        r"(?:keep|leave)\s+(?:the\s+rest|everything\s+else))\b", text))


def repeats_only_target(request: str, params: dict) -> bool:
    """Only the target changes; extra instructions need fresh interpretation."""
    if params.get("reference") == "live_window":
        from asuna.hands.understanding import repeats_selected_window
        return repeats_selected_window(request)
    text = catalog.normalize(request).strip(" .!?")
    match = re.fullmatch(r"(?:haz\s+lo\s+mismo|lo\s+mismo|igual|do\s+(?:the\s+)?same|same)"
                         r"\s+(?:con|en|with|for)\s+(.+)", text)
    if match is None:
        return False
    target = match[1].strip(' "“”')
    targets = {target, re.sub(r"^(?:(?:el|la|the)\s+)?(?:app|aplicacion)\s+|^(?:el|la|the)\s+", "", target)}
    hint = params.get("app_hint")
    if hint:
        return catalog.normalize(hint) in targets
    entry = catalog.by_id(params.get("app", ""))
    return bool(entry and targets.intersection(catalog.normalize(name) for name in
                                               (entry.app_id, entry.label, *entry.aliases)))


def retain_checks(checks, previous, goal: str, app: str) -> tuple[CompletionCheck, ...]:
    """An explicit 'keep the rest' cannot silently lose prior result checks.

    New conditions replace the same named control; missing controls survive.
    Both sets must still be grounded in el usuario's requests and reviewed anew.
    """
    old = parse_checks(previous, goal, app)
    replacements = {check.name: check for check in checks}
    combined = [replacements.pop(check.name, check) for check in old]
    combined.extend(replacements.values())
    return parse_checks([check.model_dump() for check in combined], goal, app)


def check_description(check: CompletionCheck, lang="es") -> str:
    # Expected values come from el usuario, but remain quoted data in this core report.
    name = check.name
    value = check.expected.replace("\r", " ").replace("\n", " ")
    if check.property == "text":
        return (f'el campo «{name}» contiene exactamente «{value}»' if lang == "es" else
                f'the «{name}» field contains exactly «{value}»')
    if check.property == "toggle":
        state = ("marcada" if check.expected == "on" else "desmarcada") if lang == "es" else (
            "checked" if check.expected == "on" else "unchecked")
        return f'la casilla «{name}» está {state}' if lang == "es" else f'the «{name}» checkbox is {state}'
    if check.property == "selected":
        state = ("seleccionado" if check.expected == "true" else "sin seleccionar") if lang == "es" else (
            "selected" if check.expected == "true" else "unselected")
        return f'el elemento «{name}» está {state}' if lang == "es" else f'the «{name}» item is {state}'
    if check.property == "expanded":
        state = ("desplegado" if check.expected == "expanded" else "contraído") if lang == "es" else check.expected
        return f'el control «{name}» está {state}' if lang == "es" else f'the «{name}» control is {state}'
    return f'la ventana muestra «{name}»' if lang == "es" else f'the window shows «{name}»'


def proposal_lines(params: dict, goal: str, lang: str) -> list[str]:
    app = params.get("app") or (SELECTED_WINDOW_APP if uses_selected_window(params) else "")
    checks = parse_checks(params.get("completion_checks"), goal, app)
    if not checks:
        return []
    entry = catalog.by_id(app)
    label = entry.label if entry else params.get("window_title", params.get("app_hint", "ventana elegida"))
    prefix = f'comprobar al terminar en «{label}»: ' if lang == "es" else f'verify at the end in «{label}»: '
    return [prefix + check_description(check, lang) for check in checks]


async def verify_checks(runner, app: str, checks: tuple[CompletionCheck, ...]) -> list[tuple[str, bool]]:
    """Fresh full tree and read-back. No model-supplied refs, result or summary."""
    descriptions = [check_description(check) for check in checks]
    results = [(description, False) for description in descriptions]
    authorized = app in runner.scope.apps or (app == SELECTED_WINDOW_APP and len(runner.scope.input_windows) == 1)
    if not checks or not authorized or "desktop" not in runner.scope.routes:
        return results
    # Bind to the exact window resolved by open_app, never a matching foreign
    # title. A duplicate app window is ambiguous; HWND/PID is checked by act().
    labels = runner.ctx.app_windows.get(app, set())
    if len(labels) != 1:
        return results
    label = next(iter(labels))
    def action(tool, **params):
        return ActionRequest(tool=tool, params=params, decided_by="core",
                             purpose="Comprobar las condiciones de cierre de la propuesta")
    snapshot = await runner.act(action("desktop.snapshot", window=label), describe="Comprobando el resultado final")
    tree = runner.ctx.snapshots.get(label)
    if snapshot.status is not StepStatus.OBSERVED or tree is None or tree.truncated:
        return results
    for index, check in enumerate(checks):
        matches = [e for e in tree.elements if e.role == check.role and e.name == check.name]
        if len(matches) != 1 or matches[0].is_password or matches[0].offscreen:
            continue
        element = matches[0]
        if check.property == "text":
            out = await runner.act(action("desktop.read", window=label, element=element.ref),
                                   describe="Leyendo el resultado para comprobarlo")
            data = out.observation or {}
            ok = out.status is StepStatus.OBSERVED and not data.get("truncated", True) and data.get("text") == check.expected
        elif check.property == "toggle":
            ok = element.toggle_state == check.expected
        elif check.property == "selected":
            ok = element.selected is (check.expected == "true")
        elif check.property == "expanded":
            ok = element.expand_state == check.expected
        else:
            ok = True
        results[index] = (descriptions[index], ok)
    # Reading a field may let the app process pending changes, or pause for el usuario.
    # Do not combine an old checkbox/message with a later text read as if they
    # were one final state. Reobserve the same bound window before concluding.
    final = await runner.act(action("desktop.snapshot", window=label), describe="Confirmando el estado final de la ventana")
    tree = runner.ctx.snapshots.get(label)
    if final.status is not StepStatus.OBSERVED or tree is None or tree.truncated:
        return [(description, False) for description in descriptions]
    for index, check in enumerate(checks):
        matches = [e for e in tree.elements if e.role == check.role and e.name == check.name]
        valid = len(matches) == 1 and not matches[0].is_password and not matches[0].offscreen
        if valid and check.property == "toggle":
            valid = matches[0].toggle_state == check.expected
        elif valid and check.property == "selected":
            valid = matches[0].selected is (check.expected == "true")
        elif valid and check.property == "expanded":
            valid = matches[0].expand_state == check.expected
        elif valid and check.property == "text":
            # UIA snapshot values can be truncated. A missing/different value
            # cannot corroborate the earlier full read; report uncertainty.
            valid = matches[0].value == check.expected
        results[index] = (descriptions[index], results[index][1] and valid)
    return results
