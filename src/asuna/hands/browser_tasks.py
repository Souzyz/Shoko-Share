"""Everyday browser commands, routed through the same task runner and policy."""
from __future__ import annotations

import ntpath
import re
import asyncio

from asuna.hands.models import ActionRequest, StepStatus, TaskIntent, TaskSpec


def parse_browser_visual(clause: str) -> dict | None:
    """A visual request sees rendered pixels; reading remains text-only."""
    page = (r"(?:(?:mi|la|esta|el|este|my|the|this|current)\s+)?"
            r"(?:pestana|pagina|navegador|sitio web|tab|page|browser|website)"
            r"(?:\s+(?:conectada|actual|abierta|del navegador|connected|open))?")
    images = (r"(?:(?:(?:las?|una|the|an?)\s+)?"
              r"(?:imagenes?|fotos?|graficas?|images?|pictures?|photos?|charts?)\s+"
              r"(?:de|en|del|in|on|of)\s+)?")
    if re.fullmatch(r"(?:mira|observa|describe|look at|view|describe)\s+" + images + page, clause):
        return {"visual": True}
    return None


def parse_tab_action(clause: str, original: str) -> dict | None:
    from asuna.hands.intent import _URL, _full_url, _original_url
    if re.fullmatch(r"(?:muestra|lista|lee|revisa|list|show|read)\s+(?:(?:mis|las|my|the|shared)\s+)?(?:pestanas|tabs)(?:\s+(?:conectadas|compartidas|abiertas|connected|shared|open))?", clause):
        return {"operation": "list"}
    if re.fullmatch(r"(?:abre|crea|open|create)\s+(?:(?:una|a)\s+)?(?:nueva\s+pestana|pestana\s+nueva|new\s+tab)(?:\s+(?:en|con|at|for)\s+\S+)?", clause):
        found = _URL.search(clause)
        return {"operation": "new", "url": _full_url(_original_url(found.group(1), original)) if found else None}
    match = re.fullmatch(r"(?:cambia|ve|switch|go)\s+(?:a|to)\s+(?:(?:la|the)\s+)?(?:pestana|tab)\s+(\d{1,2})", clause)
    if match:
        return {"operation": "switch", "index": int(match.group(1))}
    if re.fullmatch(r"(?:vuelve|regresa|ve|go)(?:\s+hacia)?\s+(?:atras|back)(?:\s+(?:en\s+(?:el|mi)\s+navegador|in\s+(?:the|my)\s+browser))?", clause):
        return {"operation": "back"}
    if re.fullmatch(r"(?:ve|avanza|go)(?:\s+hacia)?\s+(?:adelante|forward)(?:\s+(?:en\s+(?:el|mi)\s+navegador|in\s+(?:the|my)\s+browser))?", clause):
        return {"operation": "forward"}
    return None


def parse_attachment(text: str) -> TaskSpec | None:
    # Quoted absolute paths allow spaces and conjunctions without guessing.
    match = re.fullmatch(r'(?:adjunta|attach)\s+[«"“]([A-Za-z]:\\[^«»"“”]+)[»"”](?:\s+(?:en|a|to|in)\s+(?:(?:esta|este|la|el|mi|the|this|my)\s+)?(?:p[aá]gina|pesta[ñn]a|navegador|page|tab|browser))?[.!?]*', text.strip(), re.I)
    if not match:
        return None
    folder, name = ntpath.split(match.group(1))
    if not folder or not name:
        return None
    return TaskSpec(goal=text[:2000], intents=(TaskIntent.ATTACH_FILE,),
                    params=({"folder": folder, "path": name, "kind": "folder"},))


def parse_browser_document(text: str) -> TaskSpec | None:
    match = re.fullmatch(r'(?:lee|revisa|read|check)\s+(?:(?:la\s+p[aá]gina|page)\s+(\d{1,3})\s+(?:del?|of\s+the)\s+|(?:(?:el|este|the|this)\s+)?)'
                         r'(?:pdf|documento|document)\s+(?:del?|en|in|from)\s+(?:(?:mi|el|la|esta|este|the|my|this)\s+)?'
                         r'(?:navegador|pesta[ñn]a|browser|tab)[.!?]*', text.strip(), re.I)
    if not match:
        return None
    return TaskSpec(goal=text[:2000], intents=(TaskIntent.OBSERVE_BROWSER,),
                    params=({"document": True, "document_page": int(match[1]) if match[1] else None},))


def parse_button_download(text: str) -> TaskSpec | None:
    match = re.fullmatch(r'(?:descarga\s+(?:desde|con|usando)\s+(?:el\s+)?bot[oó]n|download\s+(?:using|with|from)\s+(?:the\s+)?button)\s+'
                         r'[«"“]([^«»"“”\r\n]{1,200})[»"”](?:\s+(?:de|en|in)\s+(?:mi|el|la|my|the)\s+(?:navegador|pesta[ñn]a|browser|tab))?[.!?]*', text.strip(), re.I)
    if not match:
        return None
    return TaskSpec(goal=text[:2000], intents=(TaskIntent.DOWNLOAD,), params=({"button": match[1]},))


def parse_popup(text: str) -> TaskSpec | None:
    match = re.fullmatch(r'(?:abre\s+y\s+lee\s+(?:la\s+)?ventana\s+(?:del?\s+)?bot[oó]n|open\s+and\s+read\s+(?:the\s+)?popup\s+(?:from\s+)?(?:the\s+)?button)\s+'
                         r'[«"“]([^«»"“”\r\n]{1,80})[»"”][.!?]*', text.strip(), re.I)
    if not match:
        return None
    return TaskSpec(goal=text[:2000], intents=(TaskIntent.BROWSER_TABS,),
                    params=({"operation": "popup", "button": match[1]},))


def action(tool, **params):
    return ActionRequest(tool=tool, params=params, decided_by="recipe")


async def tab_action(r, params, claims):
    op = params.get("operation")
    if op == "popup":
        return await read_popup(r, params, claims)
    if op == "new":
        result = await r.act(action("browser.new_tab", url=params.get("url")), describe="Abriendo otra pestaña")
    else:
        listing = await r.act(action("browser.tabs"), describe="Observando las pestañas compartidas")
        if listing.status is not StepStatus.OBSERVED:
            claims.append(("Observar las pestañas compartidas", False))
            return False
        tabs = (listing.observation or {}).get("tabs", [])
        if op == "list":
            labels = [f"{i + 1}. {str(t.get('title', ''))[:100]} — {str(t.get('url', ''))[:200]}" for i, t in enumerate(tabs)]
            claims.append(("Pestañas compartidas:\n" + "\n".join(labels), True))
            return True
        if op == "switch":
            index = params.get("index", 0) - 1
            if not 0 <= index < len(tabs):
                claims.append(("Esa pestaña no está entre las compartidas; conéctala desde la extensión", False))
                return False
            result = await r.act(action("browser.switch_tab", tab=tabs[index]["tab"]), describe="Seleccionando la pestaña")
        elif op in ("back", "forward"):
            result = await r.act(action("browser.history", direction=op), describe="Cambiando de página")
        else:
            claims.append(("Reconocer la operación de pestañas pedida", False))
            return False
    ok = result.status is StepStatus.VERIFIED
    claims.append((result.summary or "Gestionar la pestaña", ok))
    return ok


async def read_popup(r, params, claims):
    listed = await r.act(action("browser.tabs"), describe="Comprobando la conexión de ventanas")
    if listed.status is not StepStatus.OBSERVED:
        claims.append((listed.summary, False)); return False
    if not (listed.observation or {}).get("popup_control", False):
        claims.append(("Falta conectar las ventanas nuevas del navegador en Manos", False)); return False
    before = {t["tab"] for t in listed.observation["tabs"]}
    snapshot = await r.act(action("browser.snapshot"), describe="Buscando el botón de la ventana")
    matches = [e for e in (snapshot.observation or {}).get("elements", [])
               if e.get("name", "").casefold() == params["button"].casefold()
               and e.get("role") in ("button", "link") and not e.get("disabled")]
    if len(matches) != 1:
        claims.append(("Identificar un único botón o enlace con ese nombre", False)); return False
    clicked = await r.act(action("browser.click", element=matches[0]["ref"]), describe="Abriendo la ventana pedida")
    if clicked.status in (StepStatus.FAILED, StepStatus.BLOCKED):
        claims.append((clicked.summary, False)); return False
    for _ in range(20):
        listing = await r.act(action("browser.tabs"), describe="Comprobando la ventana nueva")
        if listing.status is not StepStatus.OBSERVED:
            claims.append((listing.summary, False)); return False
        added = [t for t in listing.observation["tabs"] if t["tab"] not in before]
        if added:
            break
        await asyncio.sleep(.4)
    else:
        claims.append(("No apareció una ventana nueva conectada", False)); return False
    if len(added) != 1:
        claims.append(("La página abrió varias ventanas; elige cuál leer", False)); return False
    switched = await r.act(action("browser.switch_tab", tab=added[0]["tab"]), describe="Seleccionando la ventana nueva")
    if switched.status is not StepStatus.VERIFIED:
        claims.append((switched.summary, False)); return False
    read = await r.act(action("browser.read"), describe="Comprobando el contenido de la ventana")
    text = str((read.observation or {}).get("text", ""))[:2500]
    ok = read.status is StepStatus.OBSERVED and bool(text.strip())
    claims.append((("En la ventana nueva pude leer: " + text) if ok else "No pude leer el contenido de la ventana nueva", ok))
    return ok


async def attach_file(r, params, claims):
    opened = await r.act(action("browser.open"), describe="Conectando la página del adjunto")
    if opened.status is not StepStatus.VERIFIED:
        claims.append(("Conectar la página del adjunto", False))
        return False
    snap = await r.act(action("browser.snapshot"), describe="Buscando el campo de adjuntos")
    inputs = [e for e in (snap.observation or {}).get("elements", []) if e.get("file_input") and not e.get("disabled")]
    if len(inputs) != 1:
        claims.append(("Elegir un único campo de adjuntos visible en la página", False))
        return False
    inspected = await r.act(action("files.inspect", workspace=1, path=params["path"]), describe="Comprobando el archivo elegido")
    if inspected.status is not StepStatus.OBSERVED:
        claims.append(("Comprobar el archivo elegido", False))
        return False
    if params.get("expected_sha256") and inspected.observation["sha256"] != params["expected_sha256"]:
        claims.append(("El archivo cambió desde la referencia anterior; vuelve a elegirlo", False))
        return False
    result = await r.act(action("browser.upload", element=inputs[0]["ref"], workspace=1, path=params["path"],
                                expected_sha256=inspected.observation["sha256"]), describe="Adjuntando el archivo elegido")
    ok = result.status is StepStatus.VERIFIED
    claims.append((result.summary or "Adjuntar el archivo", ok))
    return ok


async def observe_tab(r, params, claims):
    if params.get("reference") == "last_tab":
        listed = await r.act(action("browser.tabs"), describe="Revalidando la pestaña anterior")
        page = r.ctx.pages.get(params["tab_id"])
        if listed.status is not StepStatus.OBSERVED or page is None or (page.nav_id, page.url) != (params["nav_id"], params["url"]):
            claims.append(("La pestaña anterior se cerró, se desconectó o navegó; vuelve a elegirla", False))
            return False
        label = next(k for k, target in r.ctx.tabs.items() if target == page.tab_id)
        r.ctx.required_page = page
        selected = await r.act(action("browser.switch_tab", tab=label), describe="Volviendo a la pestaña observada")
        if selected.status is not StepStatus.VERIFIED:
            claims.append(("Seleccionar la misma pestaña observada", False))
            return False
    else:
        opened = await r.act(action("browser.open"), describe="Conectando la pestaña elegida")
        if opened.status is not StepStatus.VERIFIED:
            claims.append(("Conectar la pestaña elegida", False))
            return False
    if params.get("visual"):
        read = await r.act(action("browser.describe"), describe="Mirando las imágenes de la pestaña con visión local")
        description = str((read.observation or {}).get("description", ""))
        ok = read.status is StepStatus.OBSERVED and bool(description.strip())
        claims.append((("Miré una captura actual de la parte visible de la pestaña. "
                        "Lectura e interpretación local (puede equivocarse):\n" + description)
                       if ok else "No pude interpretar las imágenes de la pestaña: " + read.summary, ok))
        return ok
    if params.get("document"):
        read = await r.act(action("browser.read_document", page=params.get("document_page")),
                           describe="Leyendo una copia actual del PDF de la pestaña")
    else:
        read = await r.act(action("browser.read"), describe="Leyendo la pestaña elegida")
    ok = read.status is StepStatus.OBSERVED
    if not ok:
        claims.append((("Leer el PDF: " if params.get("document") else "Leer la pestaña: ") + read.summary, False))
        return False
    text = str((read.observation or {}).get("text", ""))[:2500]
    if params.get("document") and ok:
        data = read.observation or {}
        suffix = "\nEste es un extracto; hay más contenido." if data.get("truncated") or len(str(data.get("text", ""))) > 2500 else ""
        if data.get("unreadable_pages"):
            suffix += f"\nPáginas sin texto legible: {data['unreadable_pages']}."
        claims.append(("Leí una copia actual del PDF señalado por la pestaña:\n" + text + suffix, bool(text)))
    else:
        claims.append((("En la pestaña pude leer: " + text) if ok and text else "Leer la pestaña elegida", ok and bool(text)))
    return ok
