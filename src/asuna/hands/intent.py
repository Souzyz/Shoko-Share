"""Gramática cerrada para reconocer peticiones de Manos en el texto del usuario.

Solo el texto ACTUAL del usuario (nunca el del modelo, una página o un recuerdo)
puede iniciar una tarea, y lo que produce es una PROPUESTA: la tarea no
empieza hasta que el usuario la autoriza. Lo que la gramática no entiende con
seguridad se marca como «parece una tarea de PC» para que el intérprete con
modelo proponga una lectura tipada que el usuario revisa igualmente.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from asuna.hands import catalog
from asuna.hands.models import TaskIntent, TaskSpec, uses_selected_window

_PREFIX = re.compile(
    r"^(?:(?:oye|hey|ok|okay|bueno|well|so)[\s,]+)*(?:shoko[\s,:]+)?(?:por\s+favor[\s,]+)?"
    r"(?:(?:puedes|podrias|me\s+puedes|me\s+podrias|quiero\s+que|necesito\s+que|ayudame\s+a|"
    r"can\s+you|could\s+you|please|would\s+you)\s+)?(?:por\s+favor[\s,]+)?"
)
# «tarea:» NO es un prefijo de Manos: en español también son los deberes.
_EXPLICIT = re.compile(r"^(?:en\s+la\s+(?:pc|computadora|compu)|en\s+mi\s+(?:pc|computadora|compu)|"
                       r"usa\s+la\s+(?:pc|computadora)|manos|on\s+my\s+(?:pc|computer))\s*[:,]\s*", re.I)
_SPLIT = re.compile(r"\s*(?:,\s*)?(?:\by\s+(?:luego|despues)\b|\by\s+luego\b|\by\b|\bluego\b|\bdespues\b|"
                    r"\band\s+then\b|\band\b|\bthen\b)\s+", re.I)
_NO_HANDS = re.compile(r"\b(recuerdame|avisame|recordatorio|remind\s+me|reminder|recuerda\s+que|"
                       r"guarda\s+(?:esto|que)|olvida\s+(?:lo|que|esto))\b")
# Algo para DESPUÉS: Manos no programa tareas (eso es un recordatorio).
_LATER = re.compile(r"\b(?:manana|pasado\s+manana|a\s+las\s+\d|al\s+rato|mas\s+tarde|en\s+la\s+(?:noche|tarde)|"
                    r"en\s+\d+\s+(?:minutos?|horas?|dias?)|dentro\s+de\s+\d+|el\s+(?:lunes|martes|miercoles|jueves|"
                    r"viernes|sabado|domingo)|tomorrow|tonight|later|at\s+\d|in\s+\d+\s+(?:minutes?|hours?|days?)|"
                    r"on\s+(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday))\b")
_QUESTION = re.compile(r"^(?:como|que|por\s*que|cuando|donde|cual|quien|how|what|why|when|where|which|who)\b")
_URL = re.compile(r"(\bhttps?://(?:localhost|127\.0\.0\.1|\[::1\])(?::\d{2,5})?(?:/[^\s«»\"']*)?"
                  r"|\b(?:https?://)?(?:[a-z0-9-]+\.)+(?:com|org|net|mx|io|dev|app|edu|gob|es|ai|co|me|info|tv)"
                  r"(?::\d{2,5})?(?:/[^\s«»\"']*)?)", re.I)
# Comillas de cita (no el apóstrofo: «it's», «I'm» no delimitan nada).
_QUOTED = re.compile(r"[«\"“]([^«»\"“”]{1,4000})[»\"”]")
_ABS_PATH = re.compile(r"[a-zA-Z]:\\[^\s\"«»<>|?*]*")

_OPEN = re.compile(r"^(?:abre|abreme|abrir|abrirme|abras|inicia|iniciar|lanza|ejecuta|arranca|open|launch|start)\s+(?P<rest>.+)$")
_TYPE = re.compile(r"^(?:escribe|escribir|escribas|teclea|redacta\s+el\s+texto|type|write)\s+(?P<rest>.+)$")
_WHICH = (r"segund[oa]|2|primer[oa]?|1|principal|secundari[oa]|otr[oa]|tercer[oa]?|3|second|first|"
          r"primary|main|secondary|other|third")
_ARRANGE = re.compile(
    r"^(?:acomoda|acomodar|acomodes|mueve|mover|muevas|pon|coloca|lleva|manda|pasa|move|put|send)\s+"
    r"(?P<what>.+?)\s+(?:en|al|a\s+la|a|hacia|to|on|onto|in)\s+(?:el\s+|la\s+|the\s+)?"
    r"(?:(?P<which>" + _WHICH + r")\s+(?:monitor|pantalla|screen|display)"
    r"|(?:monitor|pantalla|screen|display)\s+(?P<which2>" + _WHICH + r"))(?P<tail>.*)$")
_STATE = re.compile(r"^(?P<verb>maximiza|minimiza|restaura|maximize|minimize|restore)\s+(?P<what>.+)$")
_ARRANGE_IT = re.compile(
    r"^(?:acomodala|acomodalas|acomodalo|acomodalos|ponla|ponlas|ponlo|ponlos|muevela|muevelas|muevelo|muevelos|"
    r"llevala|llevalas|llevalo|llevalos|mandala|mandalo|pasala|pasalo|move\s+it|put\s+it|move\s+them)\s+"
    r"(?:en|al|a\s+la|a|hacia|to|on|onto|in)\s+(?:el\s+|la\s+|the\s+)?"
    r"(?:(?P<which>" + _WHICH + r")\s+(?:monitor|pantalla|screen|display)"
    r"|(?:monitor|pantalla|screen|display)\s+(?P<which2>" + _WHICH + r"))(?P<tail>.*)$")
_SEARCH = re.compile(r"^(?:busca|buscar|busques|search(?:\s+for)?|look\s+up)\s+(?P<q>.+?)"
                     r"(?:\s+en\s+(?:el\s+navegador|internet|la\s+web|google|duckduckgo|bing)|"
                     r"\s+(?:in|on)\s+(?:the\s+)?(?:browser|web|internet))?$")
_GOTO = re.compile(r"^(?:ve\s+a|entra\s+a|navega\s+a|abre\s+la\s+pagina|abre\s+el\s+sitio|go\s+to|visit|navigate\s+to)\s+(?P<rest>.+)$")

_ORGANIZE = re.compile(
    r"^(?:organiza|ordena|acomoda|clasifica|organize|sort|tidy(?:\s+up)?)\s+"
    r"(?:(?:los|mis|estos|las|sus|todos\s+los|the|my|these|its|all)\s+)*"
    r"(?P<noun>archivos|ficheros|documentos|descargas|files|downloads|documents)(?P<rest>.*)$")
_ORDER_BY = re.compile(r"\b(?:por|by)\s+(?:tipo|type|fecha|date|mes|month|extension)\b")
_TESTS = re.compile(
    r"^(?:ejecuta|corre|lanza|pasa|run|correr|ejecutar|prueba)\s+(?:(?:las|los|the|todas\s+las)\s+)?"
    r"(?:pruebas|tests?|test\s+suite)(?P<rest>.*)$")
_START = re.compile(
    r"^(?:levanta|inicia|arranca|corre|ejecuta|start|run|launch|serve)\s+"
    r"(?:(?:la|el|the|mi|my|esta|este|this)\s+)?(?:aplicacion|app|servidor|server|proyecto|project|sitio|web)"
    r"(?P<rest>.*)$")
_OPEN_PROJECT = re.compile(
    r"^(?:abre|abrir|open)\s+(?:(?:el|este|mi|the|this|my)\s+)?(?:proyecto|project|repo|repositorio)(?P<rest>.*)$")
_OPEN_FOLDER = re.compile(
    r"^(?:abre|abrir|muestra|open|show)\s+(?:(?:la|esta|mi|the|this|my)\s+)?(?:carpeta|folder|directorio|directory)(?P<rest>.*)$")
_DOWNLOAD = re.compile(r"^(?:descarga|baja|bajate|download)\s+(?P<rest>.+)$")
_CHECK = re.compile(r"^(?:comprueba|compruebalo|verifica|verificalo|revisa|asegurate|check|verify|make\s+sure)"
                    r"(?:\s+(?:que|de\s+que|that|it))?\s*(?:funciona|responde|sirve|carga|arranca|works|runs|loads|responds)?")
_FIX = re.compile(r"\b(?:investiga|busca|encuentra|revisa|diagnostica|depura|find|investigate|debug|look\s+into)\b.*"
                  r"\b(?:error|errores|bug|bugs|fallo|falla|fallos|fallan|fallando|problema|issue|failure|"
                  r"failing|fails)\b.*"
                  r"\b(?:corrigelo|arreglalo|corrigela|arreglala|corrige|arregla|soluciona|fix|repair|solve)\b"
                  r"|\b(?:corrige|arregla|soluciona|fix)\b.*\b(?:error|bug|fallo|falla|pruebas\s+que\s+fallan|failing\s+tests)\b")
# Para trabajar sobre un PROYECTO hace falta nombrarlo: «este código» o «this
# code» en el chat es ayuda de programación, no una carpeta de la PC.
_PROJECT_REF = re.compile(r"\b(?:proyecto|project|repo|repositorio|carpeta|folder|directorio|directory)\b")
# Deixis de carpeta: «esta carpeta», «estos archivos», «este proyecto», «aquí».
_DEICTIC_FOLDER = re.compile(r"\b(?:esta|este|estos|estas|this|these)\s+(?:carpeta|carpetas|proyecto|proyectos|"
                             r"folder|project|repo|repositorio|directorio|archivos|ficheros|files|aplicacion|app)\b"
                             r"|\b(?:aqui|here)\b")
# Todo el código de un mensaje con bloque o varias líneas de código: es chat.
_CODE_BLOCK = re.compile(r"```|\n\s*(?:def |class |function |import |from |#include|public |const |let |var )")
_KNOWN_FOLDERS = {
    "descargas": "Downloads", "downloads": "Downloads", "escritorio": "Desktop", "desktop": "Desktop",
    "documentos": "Documents", "documents": "Documents", "imagenes": "Pictures", "pictures": "Pictures",
}

# «Parece una tarea de PC» (para gastar una llamada al intérprete) exige un
# verbo de ACCIÓN sobre la PC y un objeto que solo existe en la PC. Verbos de
# chat («escribe», «revisa», «busca», «crea») y objetos de chat («código»,
# «página», «pruebas») no bastan: ahí se conversa.
_PC_VERBS = re.compile(
    r"^(?:abre|abrir|cierra|cerrar|mueve|mover|acomoda|organiza|ordena|clasifica|renombra|copia|"
    r"descarga|instala|ejecuta|corre|levanta|arranca|inicia|lanza|haz\s+clic|hacer\s+clic|pulsa|pulsar|presiona|"
    r"minimiza|maximiza|compila|llena|rellena|navega|elimina|borra|open|close|move|arrange|organize|"
    r"rename|copy|download|install|run|start|launch|click|press|minimize|maximize|build|fill|delete)\b")
_PC_NOUNS = re.compile(
    r"\b(?:ventana|ventanas|aplicacion|aplicaciones|programa|archivo|archivos|carpeta|carpetas|"
    r"proyecto|navegador|pestana|monitor|pantalla|escritorio|terminal|servidor|repo|repositorio|formulario|"
    r"boton|campo|descargas|window|windows|file|files|folder|project|browser|tab|screen|desktop|server|form|button|field)\b")

_MONITOR = {"segundo": 2, "segunda": 2, "2": 2, "second": 2, "otro": None, "otra": None, "other": None,
            "secundario": 2, "secundaria": 2, "secondary": 2,
            "primer": 1, "primero": 1, "primera": 1, "1": 1, "principal": 1, "first": 1, "primary": 1,
            "main": 1, "tercer": 3, "tercero": 3, "tercera": 3, "3": 3, "third": 3}
# Deixis de VARIAS ventanas («estas ventanas», «todas mis ventanas»); una
# ventana en singular sin nombre no autoriza a mover todo el escritorio.
_DEICTIC = re.compile(r"\b(?:estas|mis|todas\s+(?:las|mis)|las|these|all(?:\s+(?:the|my))?|my)\s+(?:ventanas|windows)\b")


@dataclass
class HandsRequest:
    """Lectura de una petición: `spec` si la gramática la entendió; si no,
    `looks_like_pc` indica que conviene la interpretación con modelo."""

    spec: TaskSpec | None
    looks_like_pc: bool
    apps: tuple[str, ...] = ()
    notes: list[str] = field(default_factory=list)


def normalize(text: str) -> str:
    return catalog.normalize(text).replace("¿", "").replace("¡", "").strip(" .!?")


def _strip_prefix(norm: str) -> tuple[str, bool]:
    explicit = False
    match = _EXPLICIT.match(norm)
    if match:
        norm, explicit = norm[match.end():], True
    return _PREFIX.sub("", norm, count=1).strip(" ,.:"), explicit


def _quoted(original: str) -> str | None:
    match = _QUOTED.search(original)
    return match.group(1) if match else None


def deferred_request(text: str) -> bool:
    # Dates inside the literal text to type/search are payload, not scheduling.
    return bool(_LATER.search(normalize(_QUOTED.sub(" ", text))))


_SPLIT_ORIGINAL = re.compile(r"\s*(?:,\s*)?(?:\by\s+(?:luego|despu[eé]s)\b|\by\b|\bluego\b|\bdespu[eé]s\b|"
                             r"\band\s+then\b|\band\b|\bthen\b)\s+|"
                             r",\s*(?=(?:abre|mira|lee|revisa|organiza|ordena|reproduce|pausa|"
                             r"open|look|read|organize|sort|play|pause)\b)", re.I)
_TYPE_ORIGINAL = re.compile(r"^(?:escribe|escribir|escribas|teclea|redacta\s+el\s+texto|type|write)\s+(?P<rest>.+)$",
                            re.I | re.S)
_TYPE_TAIL = re.compile(r"\s+(?:en|dentro\s+de|in|into)\s+(?P<target>(?:la\s+|el\s+|esa\s+|esta\s+|the\s+|that\s+)?"
                        r"\S.*)$", re.I | re.S)
_WINDOW_TARGET = re.compile(r"^(?:la\s+|esa\s+|esta\s+|the\s+|that\s+)?(?:ventana|window|campo|field)\b", re.I)


def type_target(tail: str) -> str | None:
    """«en el bloc de notas» → "notepad"; «en la ventana» → "window"; otro
    destino («en la app de siempre», «en inglés») → None: es parte del texto."""
    entry = catalog.find_app(tail)
    if entry is not None and entry.gui_input:
        return entry.app_id
    return "window" if _WINDOW_TARGET.match(tail.strip()) else None


def _strip_type_tail(rest: str) -> tuple[str, str | None]:
    match = _TYPE_TAIL.search(rest)
    while match is not None:
        target = type_target(match.group("target"))
        if target is not None:
            return rest[:match.start()], target
        # Ese «en …» es parte del texto; se busca un destino más a la derecha.
        match = _TYPE_TAIL.search(rest, match.start() + 1)
    return rest, None


def _trim_final_punctuation(text: str) -> str:
    """El punto final de la ORACIÓN no es parte del texto; «¡Hola!» o
    «a las 5 p.m.» sí conservan sus signos."""
    text = text.strip()
    if text.endswith("!") and "¡" in text or text.endswith("?") and "¿" in text:
        return text
    if text.endswith(".") and text.count(".") == 1:
        return text[:-1].rstrip()
    return text


def _type_text(clause_norm: str, original: str, original_clause: str | None = None) -> str | None:
    # Solo cuenta la cita que está DENTRO de la cláusula de escribir.
    quoted = _quoted(original_clause) if original_clause else _quoted(original)
    if quoted:
        return quoted
    if original_clause:
        # El texto a escribir sale del mensaje ORIGINAL: con mayúsculas,
        # acentos y signos tal cual (la gramática trabaja en minúsculas).
        match = _TYPE_ORIGINAL.match(original_clause.strip())
        if match:
            rest, _ = _strip_type_tail(match.group("rest"))
            return _trim_final_punctuation(rest) or None
    match = _TYPE.match(clause_norm)
    if not match:
        return None
    rest, _ = _strip_type_tail(match.group("rest"))
    return rest.strip() or None


def _targets(what: str) -> tuple[list[str], bool]:
    apps: list[str] = []
    deictic = bool(_DEICTIC.search(what))
    for part in re.split(r"\s*(?:,|\by\b|\band\b)\s*", what):
        entry = catalog.find_app(part)
        if entry is not None and entry.app_id not in apps:
            apps.append(entry.app_id)
    return apps, deictic


def resolve_location(rest_norm: str, original: str, workspaces: tuple = ()) -> dict[str, Any]:
    """Carpeta o proyecto de una petición: ruta absoluta escrita por el usuario,
    nombre de un espacio registrado, carpeta conocida de Windows o deixis
    («esta carpeta»), que el núcleo resuelve después con el Explorador."""
    import os

    quoted_path = _quoted(original)
    if quoted_path and re.fullmatch(r"[A-Za-z]:\\[^\r\n<>|?*\"]+", quoted_path):
        return {"folder": quoted_path}
    path = _ABS_PATH.search(original)
    if path:
        return {"folder": path.group(0).rstrip(".,;:)»\"'")}
    for ws in workspaces:
        if re.search(rf"\b{re.escape(catalog.normalize(ws.name))}\b", rest_norm):
            return {"folder": str(ws.path), "workspace_name": ws.name, "kind": ws.kind}
    for word, known in _KNOWN_FOLDERS.items():
        if re.search(rf"\b{word}\b", rest_norm):
            home = os.environ.get("USERPROFILE")
            if home:
                return {"folder": os.path.join(home, known)}
    if _DEICTIC_FOLDER.search(rest_norm) or not rest_norm.strip():
        return {"deictic": True}
    return {"folder_hint": rest_norm.strip()[:120]}


def _clause(clause: str, original: str, state: dict) -> tuple[TaskIntent, dict[str, Any]] | None:
    """Una cláusula → (intención, parámetros) o None si no es de la gramática."""
    workspaces = state.get("workspaces", ())
    from asuna.hands.spotify_tasks import parse_spotify
    music = parse_spotify(clause, original)
    if music is not None:
        return music.intents[0], music.params[0]
    if _CHECK.fullmatch(clause):
        return TaskIntent.GENERAL, {"_noop_check": True}
    if m := _OPEN_PROJECT.match(clause):
        rest = m.group("rest")
        return TaskIntent.OPEN_PROJECT, {**resolve_location(rest, original, workspaces), "kind": "project"}
    if m := _OPEN_FOLDER.match(clause):
        return TaskIntent.OPEN_FOLDER, {**resolve_location(m.group("rest"), original, workspaces),
                                        "kind": "folder", "app": "explorer"}
    if m := _ORGANIZE.match(clause):
        rest = m.group("rest")
        where = _ORDER_BY.sub(" ", rest).strip()
        if m.group("noun") in _KNOWN_FOLDERS and not _ABS_PATH.search(original):
            # «organiza mis descargas (en documentos)»: la carpeta que se
            # organiza es la propia palabra; un «en X» detrás no amplía el alcance.
            where = m.group("noun")
        params = {**resolve_location(where, original, workspaces), "kind": "folder"}
        if params.get("deictic") and state.get("folder_context"):
            params = {**state["folder_context"], "kind": "folder"}
        if re.search(r"\bpor\s+fecha\b|\bby\s+date\b|\bpor\s+mes\b", rest):
            params["by_date"] = True
        return TaskIntent.ORGANIZE_FILES, params
    if m := _TESTS.match(clause):
        return TaskIntent.RUN_TESTS, {**resolve_location(m.group("rest"), original, workspaces), "kind": "project"}
    if m := _START.match(clause):
        return TaskIntent.START_APP_SERVER, {**resolve_location(m.group("rest"), original, workspaces),
                                             "kind": "project"}
    if m := _DOWNLOAD.match(clause):
        url = _URL.search(m.group("rest"))
        if url:
            return TaskIntent.DOWNLOAD, {"url": _full_url(_original_url(url.group(1), original))}
        return None
    if m := _ARRANGE_IT.match(clause):
        if not state.get("opened"):
            return None  # «ponla…» sin nada abierto antes: ambiguo
        tail = m.group("tail")
        which = m.group("which") or m.group("which2")
        return TaskIntent.ARRANGE_WINDOWS, {
            "targets": ["task"], "deictic": False, "monitor": _MONITOR[which],
            **({"other_monitor": True} if which in ("otro", "otra", "other") else {}),
            "state": "maximized" if re.search(r"maximizad|pantalla\s+completa|maximized|full\s*screen", tail) else None}
    if m := _ARRANGE.match(clause):
        apps, deictic = _targets(m.group("what"))
        if not apps and not deictic and not (state.get("opened") and re.search(r"\b(?:ventanas?|windows?)\b",
                                                                              m.group("what"))):
            # «mueve la ventana al segundo monitor» sin decir cuál ni haber
            # abierto nada: ambiguo (no se mueven todas las ventanas).
            return None
        tail = m.group("tail")
        state_value = None
        if re.search(r"maximizad|pantalla\s+completa|maximized|full\s*screen", tail):
            state_value = "maximized"
        which = m.group("which") or m.group("which2")
        # «Abre el navegador y acomoda estas ventanas…»: «estas» son las que la
        # tarea acaba de abrir; solo sin nada abierto antes se refiere a las
        # ventanas visibles del usuario (y la propuesta lo dice).
        opened = bool(state.get("opened"))
        return TaskIntent.ARRANGE_WINDOWS, {
            "targets": apps or (["task"] if opened else []),
            "deictic": (deictic or not apps) and not opened, "monitor": _MONITOR[which], "state": state_value,
            **({"other_monitor": True} if which in ("otro", "otra", "other") else {})}
    if m := _STATE.match(clause):
        apps, deictic = _targets(m.group("what"))
        verb = m.group("verb")
        target_state = "maximized" if verb.startswith("maxim") else "minimized" if verb.startswith("minim") else "normal"
        if not apps and not deictic:
            return None
        return TaskIntent.ARRANGE_WINDOWS, {"targets": apps or ["task"], "deictic": deictic,
                                            "monitor": None, "state": target_state}
    from asuna.hands.browser_tasks import parse_browser_visual
    visual = parse_browser_visual(clause)
    if visual is not None:
        return TaskIntent.OBSERVE_BROWSER, visual
    if re.fullmatch(r"(?:mira|lee|revisa|observa|read|look\s+at|check)\s+(?:(?:mi|la|esta|my|the|this|current)\s+)?"
                    r"(?:pestana|pagina|tab|page)(?:\s+(?:conectada|actual|abierta|del\s+navegador|connected|open))?", clause):
        return TaskIntent.OBSERVE_BROWSER, {}
    from asuna.hands.browser_tasks import parse_tab_action
    tab_action = parse_tab_action(clause, original)
    if tab_action is not None:
        return TaskIntent.BROWSER_TABS, tab_action
    if m := _GOTO.match(clause):
        url = _URL.search(m.group("rest"))
        if url:
            return TaskIntent.BROWSE, {"url": _full_url(_original_url(url.group(1), original))}
        return None
    if m := _OPEN.match(clause):
        rest = m.group("rest")
        url = _URL.search(rest)
        entry = catalog.find_app(rest)
        if url and (entry is None or entry.kind == "browser"):
            return TaskIntent.BROWSE, {"url": _full_url(_original_url(url.group(1), original))}
        if entry is None:
            return None
        state["opened"] = True
        if entry.kind == "browser":
            return TaskIntent.OPEN_APP, {"app": "browser", "url": None}
        return TaskIntent.OPEN_APP, {"app": entry.app_id}
    if m := _TYPE.match(clause):
        # «Escribe un poema», «escribe la respuesta en inglés»: sin una
        # aplicación o ventana de destino (nombrada o recién abierta) es una
        # petición de redacción para el chat, no de teclear en la PC.
        rest = m.group("rest")
        if state.get("original_clause"):  # sin comillas, el texto sigue hasta el final
            mo = _TYPE_ORIGINAL.match(state["original_clause"].strip())
            rest = mo.group("rest") if mo else rest
        _, target = _strip_type_tail(rest)
        if not state.get("opened") and target in (None, "window"):
            return None
        text = _type_text(clause, original, state.get("original_clause"))
        if not text:
            return None
        params: dict[str, Any] = {"text": text}
        if target not in (None, "window"):
            params["app"] = target
        return TaskIntent.TYPE_TEXT, params
    if m := _SEARCH.match(clause):
        if state.get("browser") or re.search(r"\ben\s+el\s+navegador\b|\bin\s+the\s+browser\b", clause):
            query = _quoted(original) or m.group("q")
            return TaskIntent.WEB_SEARCH, {"query": query.strip()}
        return None
    return None


def _original_url(norm_url: str, original: str) -> str:
    """La URL tal como la escribió el usuario (la gramática trabaja en minúsculas)."""
    for match in _URL.finditer(original):
        if catalog.normalize(match.group(1)) == norm_url:
            return match.group(1)
    return norm_url


def _full_url(raw: str) -> str:
    return raw if raw.startswith(("http://", "https://")) else "https://" + raw


_PREFIX_ORIGINAL = re.compile(
    r"^\s*[¿¡]?\s*(?:(?:en\s+la\s+(?:pc|computadora|compu)|usa\s+la\s+(?:pc|computadora)|tarea|manos)\s*[:,]\s*)?"
    r"(?:(?:oye|hey|ok|okay|bueno|well|so)[\s,]+)*(?:shoko[\s,:]+)?[¿¡]?\s*(?:por\s+favor[\s,]+)?"
    r"(?:(?:puedes|podr[ií]as|me\s+puedes|me\s+podr[ií]as|quiero\s+que|necesito\s+que|ay[uú]dame\s+a|"
    r"can\s+you|could\s+you|please|would\s+you)\s+)?(?:por\s+favor[\s,]+)?", re.I)


def _original_clauses(text: str) -> list[str]:
    """Las mismas cláusulas que ve la gramática, pero del texto ORIGINAL."""
    raw = text.strip()
    body = _PREFIX_ORIGINAL.sub("", raw, count=1).strip()
    if raw.startswith("¿"):
        body = body.rstrip("?").strip()
    elif raw.startswith("¡"):
        body = body.rstrip("!").strip()
    quoted = []
    def protect(match):
        quoted.append(match.group(0))
        return f"\u0000Q{len(quoted) - 1}\u0000"
    body = _QUOTED.sub(protect, body)
    parts = [p.strip(" ,.;") for p in _SPLIT_ORIGINAL.split(body) if p and p.strip(" ,.;")]
    for index, value in enumerate(quoted):
        parts = [p.replace(f"\u0000Q{index}\u0000", value) for p in parts]
    return parts


def parse(text: str, workspaces: tuple = ()) -> HandsRequest | None:
    """Lee el texto del usuario. None = no es una petición de PC."""
    if not isinstance(text, str) or not text.strip() or len(text) > 2000:
        return None
    norm_full = normalize(text)
    if _NO_HANDS.search(norm_full):
        return None
    norm, explicit = _strip_prefix(norm_full)
    study = re.fullmatch(r"(?:prepara|organiza|prepare|set up)\s+(?:(?:una|mi|la|a|my|the)\s+)?"
                         r"(?:sesion de estudio|study session)\s*:\s*(.+)", norm)
    if study and not deferred_request(text) and not _CODE_BLOCK.search(text):
        # The label adds no hidden actions: only the explicitly listed steps.
        nested = parse(text.split(":", 1)[1].strip(), workspaces)
        if nested is not None and nested.spec is not None:
            nested.spec = nested.spec.model_copy(update={"goal": text.strip()[:2000]})
        return nested
    from asuna.hands.browser_tasks import parse_browser_document, parse_button_download, parse_popup
    popup = parse_popup(_PREFIX_ORIGINAL.sub("", text, count=1))
    if popup is not None and not deferred_request(text) and not _CODE_BLOCK.search(text):
        return HandsRequest(spec=popup, looks_like_pc=True)
    document = parse_browser_document(_PREFIX_ORIGINAL.sub("", text, count=1))
    if document is not None and not deferred_request(text) and not _CODE_BLOCK.search(text):
        return HandsRequest(spec=document, looks_like_pc=True)
    download_button = parse_button_download(_PREFIX_ORIGINAL.sub("", text, count=1))
    if download_button is not None and not deferred_request(text) and not _CODE_BLOCK.search(text):
        return HandsRequest(spec=download_button, looks_like_pc=True)
    from asuna.hands.research import parse_research
    research = parse_research(_PREFIX_ORIGINAL.sub("", text, count=1), workspaces)
    if research is not None and not deferred_request(text) and not _CODE_BLOCK.search(text):
        return HandsRequest(spec=research, looks_like_pc=True)
    from asuna.hands.spotify_tasks import parse_spotify
    music = parse_spotify(norm, text)
    if music is not None and not deferred_request(text) and not _CODE_BLOCK.search(text):
        return HandsRequest(spec=music, looks_like_pc=True, apps=("spotify",))
    from asuna.hands.observation import parse_observation
    observed = parse_observation(norm, text)
    if observed is not None and not deferred_request(text) and not _CODE_BLOCK.search(text):
        return HandsRequest(spec=observed, looks_like_pc=True)
    from asuna.hands.browser_tasks import parse_attachment
    attachment = parse_attachment(_PREFIX_ORIGINAL.sub("", text, count=1))
    if attachment is not None and not deferred_request(text) and not _CODE_BLOCK.search(text):
        return HandsRequest(spec=attachment, looks_like_pc=True)
    from asuna.hands.file_observation import parse_file_read
    file_read = parse_file_read(_PREFIX_ORIGINAL.sub("", text, count=1))
    if file_read is not None and not deferred_request(text) and not _CODE_BLOCK.search(text):
        return HandsRequest(spec=file_read, looks_like_pc=True)
    from asuna.hands.forms import parse_form
    form = parse_form(_PREFIX_ORIGINAL.sub("", text, count=1))
    if form is not None and not deferred_request(text):
        return HandsRequest(spec=form, looks_like_pc=True)
    if not explicit and _QUESTION.match(norm):
        return None
    if _CODE_BLOCK.search(text):
        return None  # código pegado en el mensaje: ayuda de programación en el chat
    looks = explicit or (bool(_PC_VERBS.match(norm)) and (bool(_PC_NOUNS.search(norm))
                                                         or catalog.find_app(norm) is not None))
    if _FIX.search(norm) and (_PROJECT_REF.search(norm) or _ABS_PATH.search(text)
                              or any(re.search(rf"\b{re.escape(catalog.normalize(w.name))}\b", norm)
                                     for w in workspaces)):
        if deferred_request(text):
            return None
        params = {**resolve_location(norm, text, workspaces), "kind": "project", "goal": text.strip()[:2000]}
        spec = TaskSpec(goal=text.strip()[:2000], intents=(TaskIntent.FIX_PROJECT,), params=(params,),
                        interpreted_by="grammar")
        return HandsRequest(spec=spec, looks_like_pc=True)
    originals = _original_clauses(text)
    clauses = [normalize(part) for part in originals]
    intents: list[TaskIntent] = []
    params: list[dict[str, Any]] = []
    state: dict[str, Any] = {"workspaces": workspaces}
    original_by_clause = text
    for index, (clause, original_clause) in enumerate(zip(clauses, originals)):
        if not _quoted(text) and _TYPE.match(clause):
            # Sin comillas en la petición, lo que sigue a «escribe» es el texto (incluidas
            # sus «y»/«and», tal cual); la propuesta muestra qué se escribirá.
            start = text.find(original_clause)
            original_clause = (text[start:].strip() if start >= 0
                               else " y ".join(o for o in originals[index:] if o))
            opener = text.strip()[:1]
            if opener in ("¿", "¡") and original_clause.endswith({"¿": "?", "¡": "!"}[opener]):
                original_clause = original_clause[:-1].rstrip()  # cierra la pregunta del usuario, no el texto
            state["original_clause"] = original_clause
            parsed = _clause(clause, original_by_clause, state)
            if parsed is not None:
                intents.append(parsed[0])
                params.append(parsed[1])
            break
        state["original_clause"] = original_clause
        if not _TYPE.match(clause) and deferred_request(original_clause):
            return None  # «abre chrome mañana a las 9»: eso se programa, no se hace ahora
        parsed = _clause(clause, original_clause, state)
        if parsed is None and not intents and (_ARRANGE.match(clause) or _STATE.match(clause)):
            return None  # «mueve la ventana…» sin decir cuál: ambiguo, se conversa
        if parsed is None:
            if intents and len(clause) <= 3:
                continue
            if not (looks or intents):
                return None  # no es una petición de PC: conversación normal
            return HandsRequest(spec=None, looks_like_pc=True)
        intent, p = parsed
        if p.get("_noop_check"):
            if not intents:
                return HandsRequest(spec=None, looks_like_pc=looks)
            continue  # «y comprueba que funciona»: la comprobación ya es parte de la receta
        if intent is TaskIntent.OPEN_APP and p.get("app") == "browser":
            state["browser"] = True
        if p.get("folder"):
            state["folder_context"] = {key: value for key, value in p.items()
                                       if key in ("folder", "workspace_name", "kind")}
        intents.append(intent)
        params.append(p)
    if not intents:
        return HandsRequest(spec=None, looks_like_pc=looks) if looks else None
    apps = tuple(dict.fromkeys(p["app"] for p in params if p.get("app") and p["app"] != "browser"))
    spec = TaskSpec(goal=text.strip()[:2000], intents=tuple(intents), params=tuple(params),
                    interpreted_by="grammar")
    return HandsRequest(spec=spec, looks_like_pc=True, apps=apps)


def routes_for(spec: TaskSpec) -> tuple[str, ...]:
    routes: list[str] = []
    for intent, p in zip(spec.intents, spec.params or tuple({} for _ in spec.intents)):
        if intent is TaskIntent.GENERAL and (uses_selected_window(p) or (p.get("app") and p.get("app") != "browser")):
            routes.append("desktop")
        elif intent in (TaskIntent.OPEN_APP,) and p.get("app") == "browser":
            routes.append("browser")
            routes.append("desktop")  # acomodar su ventana si se pide
        elif intent in (TaskIntent.OPEN_APP, TaskIntent.TYPE_TEXT, TaskIntent.ARRANGE_WINDOWS,
                        TaskIntent.OBSERVE_WINDOW, TaskIntent.SPOTIFY):
            routes.append("desktop")
        elif intent in (TaskIntent.BROWSE, TaskIntent.WEB_SEARCH, TaskIntent.FILL_FORM, TaskIntent.DOWNLOAD,
                        TaskIntent.OBSERVE_BROWSER, TaskIntent.BROWSER_TABS):
            routes.append("browser")
        elif intent in (TaskIntent.ATTACH_FILE, TaskIntent.RESEARCH_WEB):
            routes.extend(["browser", "files"])
        elif intent in (TaskIntent.ORGANIZE_FILES, TaskIntent.FILE_OPERATION, TaskIntent.READ_FILE):
            routes.append("files")
        elif intent in (TaskIntent.RUN_TESTS, TaskIntent.RUN_COMMAND, TaskIntent.START_APP_SERVER):
            routes.extend(["terminal", "files"])
        elif intent in (TaskIntent.FIX_PROJECT,):
            routes.extend(["files", "terminal"])
        elif intent in (TaskIntent.OPEN_PROJECT, TaskIntent.OPEN_FOLDER):
            routes.extend(["desktop", "files"])
        elif intent is TaskIntent.REVERT:
            routes.append("files")
        else:
            routes.extend(["desktop", "browser", "files", "terminal"])
    return tuple(dict.fromkeys(routes))
