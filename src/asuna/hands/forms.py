"""Formularios con valores explícitos: selección por etiqueta y comprobación completa."""
from __future__ import annotations

import hashlib
import re
from urllib.parse import urlsplit

from asuna.hands.catalog import normalize
from asuna.hands.models import ActionRequest, StepStatus, TaskIntent, TaskSpec


def parse_form(text: str) -> TaskSpec | None:
    """Sintaxis inequívoca: Llena el formulario en URL con Nombre="el usuario"; Mensaje="Hola"."""
    match = re.fullmatch(
        r'\s*(?:llena|rellena|completa|fill)\s+(?:el\s+formulario\s+(?:en|de)|the\s+form\s+at)\s+'
        r'(?P<url>https?://\S+)\s+(?:con|with)\s+(?P<fields>.+?)\s*', text, re.I | re.S)
    if not match:
        return None
    url = match["url"]
    try:
        parsed = urlsplit(url)
    except ValueError:
        return None
    if not parsed.hostname or parsed.username or parsed.password:
        return None
    remaining = match["fields"]
    pair = re.compile(r'\s*([^=;\n"«]{1,80}?)\s*=\s*(?:"([^"\r\n]*)"|«([^»\r\n]*)»)\s*(?:;|$)')
    fields = []
    while remaining:
        found = pair.match(remaining)
        if not found:
            return None
        label = found[1].strip()
        value = found[2] if found[2] is not None else found[3]
        if not label or len(fields) >= 12 or any(normalize(label) == normalize(f["label"]) for f in fields):
            return None
        fields.append({"label": label, "text": value})
        remaining = remaining[found.end():].strip()
    if not fields:
        return None
    return TaskSpec(goal=text.strip(), intents=(TaskIntent.FILL_FORM,),
                    params=({"url": url, "fields": fields},), interpreted_by="grammar")


def _target(elements, label):
    choices = [e for e in elements if normalize(e.get("name", "")) == normalize(label)
               and e.get("editable") and not e.get("disabled") and not e.get("password")]
    return choices[0] if len(choices) == 1 else None


async def fill_form(r, params, claims):
    fields = params.get("fields") or []
    if not fields or len(fields) > 12 or not params.get("url"):
        claims.append(("Necesito una dirección y los valores exactos de los campos", False))
        return False

    async def act(tool, **values):
        return await r.act(ActionRequest(tool=tool, params=values, decided_by="recipe"),
                           describe="Comprobando el formulario" if tool == "browser.snapshot" else
                           "Abriendo el formulario" if tool == "browser.open" else "Llenando un campo")

    opened = await act("browser.open", url=params["url"])
    if opened.status is not StepStatus.VERIFIED:
        claims.append(("Abrir el formulario pedido", False))
        return False
    snapshot = await act("browser.snapshot")
    if snapshot.status is not StepStatus.OBSERVED:
        claims.append(("Leer los campos del formulario", False))
        return False
    first = (snapshot.observation or {}).get("elements", [])
    if (snapshot.observation or {}).get("truncated") or any(_target(first, f["label"]) is None for f in fields):
        claims.append(("Identificar sin ambigüedad todos los campos pedidos. No introduje datos", False))
        return False
    page = (snapshot.observation or {}).get("page", {}).get("url")
    for index, field in enumerate(fields):
        if index:
            snapshot = await act("browser.snapshot")
        observed = snapshot.observation or {}
        target = _target(observed.get("elements", []), field["label"])
        if (snapshot.status is not StepStatus.OBSERVED or target is None
                or observed.get("page", {}).get("url") != page):
            claims.append(("El formulario cambió mientras lo llenaba; detuve la escritura", False))
            return False
        result = await act("browser.fill", element=target["ref"], text=field["text"])
        if result.status is not StepStatus.VERIFIED:
            claims.append(("Llenar todos los campos pedidos", False))
            return False
    final = await act("browser.snapshot")
    observation = final.observation or {}
    valid = final.status is StepStatus.OBSERVED and observation.get("page", {}).get("url") == page
    for field in fields:
        target = _target(observation.get("elements", []), field["label"])
        expected = hashlib.sha256(field["text"].encode("utf-8")).hexdigest()
        valid = valid and target is not None and target.get("value_sha256") == expected
    if valid:
        claims.append((f"Llené {len(fields)} campo(s) y volví a comprobar todos sus valores. No pulsé Enviar", True))
    else:
        claims.append(("Introduje los valores, pero no todos seguían coincidiendo al comprobar el formulario. "
                       "No pulsé Enviar", False))
    return bool(valid)
