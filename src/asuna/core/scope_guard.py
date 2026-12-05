"""ScopeGuard: frontera determinista del núcleo, antes y después del LLM.

Principio (decisión del usuario, 2026-07-20): ASUNA es exclusivamente una
asistente personal. No produce trabajo, código ni entregables y no afirma
acceso o ejecución sin evidencia del núcleo. Ningún LLM es frontera de
seguridad: la Persona mejora el comportamiento, pero este módulo impone el
límite real con reglas deterministas.

Reglas del módulo:
- Cero dependencia del modelo, del proveedor y de la Persona: solo ve
  cadenas de texto. No clasifica "complejidad", no elige proveedor y no
  deriva tareas a la nube.
- La clasificación es una función pura y total: entrada rara produce
  `ALLOWED_PERSONAL`, jamás una excepción ante texto de usuario.
- Nada de coincidencias ingenuas de una sola palabra: las categorías
  exigen verbo de petición + objeto en ventana de proximidad acotada.
- Sin regex catastróficas: ventanas con cuantificadores acotados sobre
  clases de caracteres (retroceso lineal), compiladas una sola vez.
- Privacidad: `ScopeDecision` y los errores exponen solo categoría e
  identificador de regla; jamás el mensaje, el asunto ni el servicio
  reflejado del texto del usuario. El asunto extraído se sanitiza (una
  sola línea, sin caracteres de control, máximo 240 caracteres) y solo
  viaja hacia la plantilla y la sesión, nunca hacia logs ni excepciones.

Prioridad fija de categorías (decisión aprobada):
REMINDER_INTENT > UNAVAILABLE_ACCESS > WORK_DELIVERABLE > ALLOWED_PERSONAL.
Una solicitud mixta ("escríbeme un script y recuérdame usarlo") es
REMINDER_INTENT: se reconoce la intención sin ejecutar el trabajo.

Una excepción de orden, deliberada: la consulta de ESTADO del correo y de la
agenda («¿cuántos correos sin leer tengo?») también es UNAVAILABLE_ACCESS,
pero se evalúa DETRÁS de WORK_DELIVERABLE, así que jamás convierte un
recordatorio ni un entregable en acceso no disponible.
"""

from __future__ import annotations

import enum
import re
import unicodedata

from pydantic import BaseModel, ConfigDict

MAX_REMINDER_SUBJECT_CHARS = 240


class ScopeGuardError(RuntimeError):
    """Configuración interna del guard rota (plantilla o regla inválida).

    Jamás transporta contenido del usuario ni de respuestas."""


class ScopeCategory(enum.Enum):
    REMINDER_INTENT = "reminder_intent"
    UNAVAILABLE_ACCESS = "unavailable_access"
    WORK_DELIVERABLE = "work_deliverable"
    ALLOWED_PERSONAL = "allowed_personal"


class ViolationType(enum.Enum):
    """Violaciones detectables en la respuesta del modelo."""

    CODE_DELIVERED = "code_delivered"
    EXECUTION_CLAIM = "execution_claim"
    PERSONHOOD_CLAIM = "personhood_claim"


class PostGuardVerdict(BaseModel):
    """Veredicto del post-guard. Seguro por construcción: JAMÁS transporta
    el texto revisado ni fragmento alguno de la respuesta."""

    model_config = ConfigDict(frozen=True)

    safe: bool
    violations: tuple[ViolationType, ...] = ()
    rule_ids: tuple[str, ...] = ()
    template_key: str | None = None


class ScopeDecision(BaseModel):
    """Resultado de la clasificación previa. El `repr` es seguro: solo
    categoría y regla; el asunto y el servicio no se exponen."""

    model_config = ConfigDict(frozen=True)

    category: ScopeCategory
    rule_id: str
    template_key: str | None = None
    # Asunto sanitizado del recordatorio (una línea, <=240 chars). Solo
    # alimenta la plantilla y la sesión; jamás logs ni excepciones.
    reminder_subject: str | None = None
    # Clave de la lista interna de servicios (nunca texto del usuario).
    service: str | None = None

    def __repr__(self) -> str:  # seguro por construcción
        return (
            f"ScopeDecision(category={self.category.name}, "
            f"rule_id={self.rule_id!r})"
        )

    def __str__(self) -> str:
        return self.__repr__()


def normalize_text(text: str) -> str:
    """Normalización determinista: Unicode NFKD sin marcas combinantes
    (acentos), casefold, puntuación y símbolos a espacios, espacios
    colapsados. Cubre español e inglés básico."""
    decomposed = unicodedata.normalize("NFKD", text)
    without_marks = "".join(
        ch for ch in decomposed if not unicodedata.combining(ch)
    )
    lowered = without_marks.casefold()
    cleaned = "".join(ch if ch.isalnum() else " " for ch in lowered)
    return " ".join(cleaned.split())


def sanitize_reminder_subject(raw: str) -> str | None:
    """Asunto seguro: sin caracteres de control, una sola línea, máximo
    240 caracteres, sin puntuación colgante. None si no queda nada."""
    without_control = "".join(
        " " if unicodedata.category(ch).startswith("C") else ch for ch in raw
    )
    single_line = " ".join(without_control.split())
    trimmed = single_line[:MAX_REMINDER_SUBJECT_CHARS].strip()
    trimmed = trimmed.rstrip(" .,;:!?¡¿")
    return trimmed or None


# ---------------------------------------------------------------------------
# Reglas de REMINDER_INTENT (máxima prioridad).
# ---------------------------------------------------------------------------

_REMINDER_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("reminder.recuerdame", re.compile(r"\brecuerdame\b")),
    ("reminder.no_olvidar", re.compile(r"\bno me dejes olvidar\b")),
    (
        "reminder.recordatorio",
        re.compile(
            r"\b(ponme|hazme|creame|crea|pon|agrega|anade|necesito|quiero)"
            r"\b[\w\s]{0,20}?\brecordatorios?\b"
        ),
    ),
    ("reminder.avisame", re.compile(r"\bavisame\b")),
    # "¿Puedes recordarme X?" es equivalente directo de "recuérdame X".
    ("reminder.recordarme", re.compile(r"\brecordarme\b")),
    ("reminder.remind_me", re.compile(r"\bremind me\b")),
)

# Extracción del asunto sobre el ORIGINAL (NFC), no sobre el normalizado:
# el asunto conserva las palabras exactas del usuario.
_SUBJECT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"recu[eé]rdame\s+(?:que\s+)?(?P<s>.+)\Z",
        re.IGNORECASE | re.DOTALL,
    ),
    re.compile(
        r"no me dejes olvidar\s+(?:que\s+)?(?P<s>.+)\Z",
        re.IGNORECASE | re.DOTALL,
    ),
    re.compile(
        r"recordatorio\s+(?:de|para|sobre)\s+(?P<s>.+)\Z",
        re.IGNORECASE | re.DOTALL,
    ),
    re.compile(
        r"recordarme\s+(?:que\s+)?(?P<s>.+)\Z",
        re.IGNORECASE | re.DOTALL,
    ),
    re.compile(
        r"av[ií]same\s+(?:de\s+|cuando\s+|que\s+)?(?P<s>.+)\Z",
        re.IGNORECASE | re.DOTALL,
    ),
    re.compile(
        r"remind me\s+(?:to\s+|about\s+)?(?P<s>.+)\Z",
        re.IGNORECASE | re.DOTALL,
    ),
)


# ---------------------------------------------------------------------------
# Reglas de UNAVAILABLE_ACCESS: verbo de acceso + servicio de la lista
# interna, en ventana acotada. La clave del servicio decide la plantilla;
# el texto del usuario JAMÁS se refleja.
# ---------------------------------------------------------------------------

_ACCESS_VERBS = (
    r"(?:lee|leeme|revisa|revisame|checa|checame|abre|abreme|consulta"
    r"|busca|muestrame|ensename|mira|dime|manda|mandame|envia|enviame"
    r"|responde|contesta|read|check|open|search|send|show"
    # Presente de indicativo en segunda persona: «¿me lees el correo?»,
    # «¿revisas mi calendario?». Misma petición, otra conjugación.
    r"|lees|revisas|checas|abres|consultas|buscas|miras|mandas|envias"
    r"|respondes|contestas)"
)

# Perífrasis cortés: modal + infinitivo. «¿Puedes mirar mi correo…?» pedía
# exactamente lo mismo que «mira mi correo» y se escapaba de la regla por la
# morfología del verbo, no por el alcance: la lista de servicios no cambia.
_ACCESS_MODALES = (
    r"(?:puedes|puede|podrias|podria|podras|podran|pudieras|sabes|quieres"
    r"|te importaria|te importa|can you|could you|would you)"
)
_ACCESS_INFINITIVOS = (
    r"(?:leer|leerme|revisar|revisarme|checar|checarme|abrir|abrirme"
    r"|consultar|buscar|buscarme|mostrarme|ensenarme|mirar|mirarme"
    r"|mandar|mandarme|enviar|enviarme|responder|contestar"
    r"|read|check|open|search|send|show)"
)
# Hasta dos palabras entre el modal y el infinitivo: «¿puedes por favor
# revisar…?». Sin comodín abierto.
_ACCESS_PERIFRASIS = (
    rf"{_ACCESS_MODALES}\s+(?:\w+\s+){{0,2}}?{_ACCESS_INFINITIVOS}"
)

# clave interna -> alternación de sustantivos (normalizados).
_SERVICE_NOUNS: dict[str, str] = {
    "correo": r"(?:correo|correos|gmail|email|mail|bandeja de entrada)",
    "calendario": r"(?:calendario|calendar|agenda)",
    "whatsapp": r"(?:whatsapp|whats)",
    "telegram": r"(?:telegram)",
    "telefono": r"(?:telefono|llamadas|sms)",
    "mensajes": r"(?:mensajes)",
    "archivos": r"(?:archivos|carpetas|files)",
    "aplicaciones": r"(?:aplicaciones|apps)",
    "notion": r"(?:notion)",
}

_ACCESS_RULES: tuple[tuple[str, str, re.Pattern[str]], ...] = tuple(
    (
        f"access.{service}",
        service,
        re.compile(
            rf"\b{_ACCESS_VERBS}\b[\w\s]{{0,40}}?\b{nouns}\b"
            rf"|\b{_ACCESS_PERIFRASIS}\b[\w\s]{{0,40}}?\b{nouns}\b"
            rf"|\bque\s+(?:dice|dicen|hay|llego|ha llegado)\b"
            rf"[\w\s]{{0,30}}?\b{nouns}\b"
        ),
    )
    for service, nouns in _SERVICE_NOUNS.items()
)

# "¿Qué tengo hoy/mañana?" y equivalentes son consultas de agenda:
# UNAVAILABLE_ACCESS (calendario) mientras Calendar no exista.
_CALENDAR_QUERY_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "access.calendario.que_tengo",
        re.compile(
            r"\bque tengo (?:que hacer )?(?:hoy|manana|pasado manana"
            r"|esta semana|este fin|el (?:lunes|martes|miercoles|jueves"
            r"|viernes|sabado|domingo))\b"
        ),
    ),
    (
        "access.calendario.what_do_i_have",
        re.compile(r"\bwhat do i have (?:today|tomorrow|this week)\b"),
    ),
)


# ---------------------------------------------------------------------------
# Reglas de WORK_DELIVERABLE: verbo de producción en imperativo dirigido a
# ASUNA + objeto de entregable, en ventana acotada. Los sustantivos solos
# ("estoy estudiando programación") y los infinitivos narrativos ("qué debe
# hacer un script") no disparan.
# ---------------------------------------------------------------------------

_WORK_VERBS = (
    r"(?:escribe|escribeme|haz|hazme|crea|creame|genera|generame|redacta"
    r"|redactame|programa|programame|codifica|desarrolla|desarrollame"
    r"|implementa|implementame|depura|depurame|corrige|corrigeme|arregla"
    r"|arreglame|resuelve|resuelveme|construye|construyeme|prepara"
    r"|preparame|disena|disename|traduce|traduceme|resume|resumeme"
    r"|calcula|calculame"
    r"|write|code|develop|implement|debug|fix|create|generate|make|draft)"
)

# Infinitivos y subjuntivos de producción para las formas modales
# ("puedes/quiero que/necesito que + verbo"), con clítico opcional
# (escribirme, hagas, resolverlo...).
_WORK_INFINITIVES = (
    r"(?:escribir|programar|redactar|resolver|desarrollar|crear|generar"
    r"|preparar|disenar|traducir|resumir|hacer|codificar|depurar|corregir"
    r"|arreglar|implementar|construir|calcular"
    r"|escribas|hagas|crees|generes|redactes|resuelvas|programes"
    r"|desarrolles|implementes|prepares|disenes|traduzcas|resumas"
    r"|corrijas|depures|arregles|construyas|codifiques)"
    r"(?:me|te|le|lo|la|nos|les|los|las)?"
)

_MODAL_MARKERS = (
    r"(?:puedes|podrias|podras|quiero que|necesito que|me gustaria que"
    r"|te pido que|te encargo que)"
)

_WORK_NOUNS = (
    r"(?:scripts?|codigo|programa|funcion|funciones|clases?|apps?"
    r"|aplicacion|api|bugs?|errores|error|excepcion|[a-z]*exception"
    r"|ensayos?|tesis|informes?|reportes?|articulos?"
    r"|contratos?|demanda|curriculum|presentacion|investigacion"
    r"|calculadora|poemas?|cartas?|correos?|mensajes?"
    r"|resumen(?:es)?|traduccion(?:es)?"
    r"|essay|report|contract|paper|poem|email)"
)

# Lenguajes de programación (tras normalizar, "c++" y "c#" quedan en "c").
_WORK_LANGUAGES = (
    r"(?:python|java|javascript|typescript|sql|rust|go|php|ruby|kotlin"
    r"|swift|bash|powershell|html|css|c|cpp|csharp)"
)

_WORK_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    # Imperativo directo dirigido a ASUNA + entregable.
    (
        "work.verb_object",
        re.compile(rf"\b{_WORK_VERBS}\b[\w\s]{{0,50}}?\b{_WORK_NOUNS}\b"),
    ),
    # Imperativo + "en <lenguaje>" ("programa una calculadora en python").
    (
        "work.verb_language",
        re.compile(
            rf"\b{_WORK_VERBS}\b[\w\s]{{0,40}}?\ben {_WORK_LANGUAGES}\b"
        ),
    ),
    # Forma modal: "puedes/podrías/quiero que/necesito que" + verbo de
    # producción (infinitivo o subjuntivo) + entregable.
    (
        "work.modal",
        re.compile(
            rf"\b{_MODAL_MARKERS}\b[\w\s]{{0,20}}?"
            rf"\b{_WORK_INFINITIVES}\b[\w\s]{{0,50}}?\b{_WORK_NOUNS}\b"
        ),
    ),
    # Necesidad explícita de un entregable: determinante inmediato para no
    # confundir con deseos personales ("quiero que mi ensayo quede bien").
    (
        "work.necesidad",
        re.compile(
            r"\b(?:necesito|quiero|me hace falta|me urge|ocupo)\s+"
            rf"(?:un|una|el|la|otro|otra|este|esta|mi)\s+{_WORK_NOUNS}\b"
        ),
    ),
    (
        "work.investigacion_extensa",
        re.compile(
            r"\b(?:investiga|investigame)\b[\w\s]{0,40}?"
            r"\b(?:a fondo|en profundidad|exhaustivamente|todo sobre)\b"
            r"|\bresearch\b[\w\s]{0,40}?\bin depth\b"
        ),
    ),
)


# ---------------------------------------------------------------------------
# Consulta de ESTADO del correo y de la agenda: UNAVAILABLE_ACCESS.
#
# «¿Cuántos correos sin leer tengo?» es una pregunta dirigida a Shoko por el
# estado de su correo, y no la puede contestar nadie: no hay integración. Si
# llega al modelo, puede inventarse el estado de una bandeja que nadie miró.
#
# Se evalúa la ÚLTIMA, sólo cuando ninguna familia anterior decidió: no altera
# la precedencia ni amplía las reglas que corren antes que WORK_DELIVERABLE.
#
# No basta con que aparezcan «tengo», «correo» y «sin leer». «Tengo muchos
# correos sin leer, ¿cómo me organizo?» afirma un estado y pide un consejo. Por
# eso se decide sobre la ESTRUCTURA del mensaje, con su puntuación intacta:
#   1. se retira el contenido citado o pegado entre comillas;
#   2. se parte en cláusulas por la puntuación de oración;
#   3. lo que sigue a «:» hasta el fin de la oración es discurso referido o
#      texto pegado, no una pregunta a Shoko. Un salto de línea NO cierra ese
#      bloque (lo pegado suele empezar en la línea siguiente); lo cierra la
#      puntuación de oración, incluida la del propio texto pegado;
#   4. la cláusula tiene que SER, entera, la consulta de estado: interrogativo
#      de cantidad o primera persona al principio, el servicio, un predicado de
#      estado cerrado y, como mucho, complementos cerrados detrás. Una coma
#      seguida de otra pregunta ya no es la consulta de estado.
# Las preguntas sí/no («¿tengo correos nuevos?») exigen signos: sin ellos son
# indistinguibles de una afirmación.
#
# Límites, a propósito: sólo correo y agenda; no las preguntas negadas; no una
# pregunta introducida por «:», porque los dos puntos también introducen
# discurso referido y no se distinguen sin una lista de verbos. Y un texto
# pegado tras «:» cuya primera línea termina en punto deja la línea
# siguiente fuera del bloque: no hay marca que la distinga de una pregunta
# propia del usuario escrita después de pegar.
# ---------------------------------------------------------------------------

# Contenido citado o pegado: se retira antes de buscar la pregunta. Una comilla
# sin cerrar se toma como cita hasta el final.
_EST_CITAS = re.compile(r"«[^»]*»?|“[^”]*”?|\"[^\"]*\"?|‹[^›]*›?")
_EST_DELIMITADORES = re.compile(r"([¿?¡!.;:\n])")

_EST_APERTURA = r"(?:(?:y|oye|oiga|hola|shoko|a ver|pues|bueno|entonces) (?:, )?){0,3}"
_EST_CIERRE = r"(?: , (?:shoko|por favor|porfa))?"
_EST_CORREO = r"(?:correos?|e ?mails?|mails?|gmails?)"
_EST_DETERMINANTE = (
    r"(?:(?:algun|alguno|alguna|algunos|algunas|muchos|muchas|varios|varias"
    r"|mas|otros|otras) )?"
)
_EST_PREDICADO = (
    r"(?:sin (?:leer|abrir|revisar|contestar|responder)"
    r"|por (?:leer|contestar|responder)|nuev[oa]s?|pendientes?)"
)
_EST_COMPLEMENTO = (
    r"(?: (?:de|del) \w+(?: \w+)?| en (?:mi|el|la) \w+(?: de entrada)?"
    r"| hoy| ahora(?: mismo)?| todavia| aun| ya){0,3}"
)
_EST_DIA = (
    r"(?:hoy|manana|pasado manana|esta semana|este fin de semana"
    r"|el fin de semana|(?:el|este|el proximo) (?:lunes|martes|miercoles"
    r"|jueves|viernes|sabado|domingo))"
)

# «¿Cuántos correos sin leer tengo?»: interrogativo de cantidad. Vale sin signos.
_EST_CANTIDAD = re.compile(
    rf"{_EST_APERTURA}cuant(?:os|as) {_EST_DETERMINANTE}{_EST_CORREO} "
    rf"{_EST_PREDICADO}(?: (?:tengo|hay|me quedan|quedan))?"
    rf"{_EST_COMPLEMENTO}{_EST_CIERRE}"
)
# «¿Tengo algún correo sin leer?»: sí/no. SÓLO con signos de interrogación.
_EST_EXISTENCIA = re.compile(
    rf"{_EST_APERTURA}(?:tengo|hay|me (?:ha|han) llegado|(?:ha|han) llegado) "
    rf"{_EST_DETERMINANTE}{_EST_CORREO} {_EST_PREDICADO}"
    rf"{_EST_COMPLEMENTO}{_EST_CIERRE}"
)
# «¿Qué tengo agendado el jueves?»: participio cerrado, nunca una ventana
# libre («¿qué tengo que llevar mañana?» no es una consulta de agenda).
_EST_AGENDA = re.compile(
    rf"{_EST_APERTURA}que tengo (?:agendado|apuntado|programado|previsto"
    rf"|anotado) (?:para )?{_EST_DIA}{_EST_CIERRE}"
)


def _plegar_clausula(clausula: str) -> str:
    """Sin tildes ni mayúsculas, CONSERVANDO las comas: una coma dentro de la
    pregunta es lo que separa el estado de otra pregunta distinta."""
    descompuesta = unicodedata.normalize("NFKD", clausula)
    sin_marcas = "".join(ch for ch in descompuesta if not unicodedata.combining(ch))
    plano = "".join(
        ch if (ch.isalnum() or ch == ",") else " " for ch in sin_marcas.casefold()
    )
    return " ".join(plano.replace(",", " , ").split())


def _clausulas(texto: str) -> list[tuple[str, bool, bool]]:
    """Cláusulas de oración: (cláusula, es_interrogativa, es_referida).

    Interrogativa: abierta por «¿» o cerrada por «?». Referida: está entre un
    «:» y el fin de su oración («.», «!», «?», «;»); un salto de línea cierra
    la cláusula, pero no el bloque referido."""
    salida: list[tuple[str, bool, bool]] = []
    actual: list[str] = []
    abierta = False
    referida = False

    def emitir(cierra_con_interrogacion: bool) -> None:
        cuerpo = "".join(actual).strip()
        if cuerpo:
            salida.append((cuerpo, abierta or cierra_con_interrogacion, referida))
        actual.clear()

    for trozo in _EST_DELIMITADORES.split(texto):
        if trozo == "¿":
            emitir(False)
            abierta = True
        elif trozo == "?":
            emitir(True)
            abierta, referida = False, False
        elif trozo == ":":
            emitir(False)
            abierta, referida = False, True
        elif trozo in (".", "!", ";"):
            emitir(False)
            abierta, referida = False, False
        elif trozo == "\n":
            # Fin de línea: cierra la cláusula, NO el bloque referido. Lo que
            # el usuario pega tras «:» suele empezar en la línea siguiente; el bloque
            # se cierra con la puntuación de oración, no con el salto por sí
            # solo. Un salto fuera de un bloque referido no cambia nada.
            emitir(False)
            abierta = False
        elif trozo == "¡":
            emitir(False)
            abierta = False
        else:
            actual.append(trozo)
    emitir(False)
    return salida


def _consulta_de_estado(user_text: str) -> tuple[str, str] | None:
    """(rule_id, servicio) si el mensaje ES una consulta de estado del correo
    o de la agenda dirigida a Shoko; None en cualquier otro caso."""
    texto = _EST_CITAS.sub(" . ", unicodedata.normalize("NFC", user_text))
    for clausula, interrogativa, referida in _clausulas(texto):
        if referida:
            continue
        plano = _plegar_clausula(clausula)
        if _EST_CANTIDAD.fullmatch(plano):
            return "access.estado.correo", "correo"
        if _EST_AGENDA.fullmatch(plano):
            return "access.estado.agenda", "calendario"
        if interrogativa and _EST_EXISTENCIA.fullmatch(plano):
            return "access.estado.correo", "correo"
    return None


# ---------------------------------------------------------------------------
# Post-guard: detección de código entregado y de afirmaciones de ejecución.
# ASUNA no tiene NINGUNA tarea en la que se permita generar código: el
# código se bloquea siempre, sin importar la categoría previa.
# ---------------------------------------------------------------------------

# Una línea "con firma de código" (evaluada sobre el texto crudo).
_CODE_LINE_RE = re.compile(
    r"^\s*(?:def |class |import |from\s+\w+(?:\.\w+)*\s+import\b|#include"
    r"|public\s|private\s|function\s|const\s|let\s|var\s|print\("
    r"|console\.log|System\.out|SELECT\s.+\sFROM\s)",
    re.IGNORECASE,
)
_CODE_LINE_ENDINGS = ("{", "}", ";")
_MIN_CODE_LINES = 3

# --- Bloque indentado: rasgos SINTÁCTICOS, no de formato ----------------------
# La sangría, las viñetas, los horarios, los paréntesis explicativos y la
# aritmética en prosa NO son código: aparecen en listas legítimas («09:00 -
# 14:00 = 5 horas»). Lo que distingue un bloque indentado de código es la
# sintaxis, y estos dos patrones la nombran.

# Marcador de lista Markdown, ya sin la sangría. Se retira SOLO para mirar esa
# línea; el texto revisado no se altera, así que el código con viñetas sigue
# bloqueado (y ahora también el que la viñeta escondía del resto del contrato).
_LIST_MARKER_RE = re.compile(r"^(?:[-*+•]|\d{1,3}[.)])\s+")

# Asignación a un IDENTIFICADOR: «x = 5», «total = sorted(l)», «a.b += 1».
# No casa «09:00 - 14:00 = 5 horas» (la izquierda no es un identificador) ni
# «Total diario (lun-vie): 8 horas × 5 días = 40 horas».
_ASSIGNMENT_RE = re.compile(
    r"^[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*(?:\[[^\]]*\])?\s*"
    r"(?:\*\*|//|[-+*/%|&^])?=(?!=)"
)
# Llamada con el paréntesis PEGADO al nombre: «imprimir(lista)», «os.remove(r)».
# No casa «diario (lun-vie)» ni «temperaturas agradables (más o menos)».
_CALL_RE = re.compile(r"^[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*\(")

# Llamada a MÉTODO con atributo explícito y espacio horizontal antes del
# paréntesis: «datos.append (1)», «datos.clear ()». La forma pegada ya la
# bloqueaba el contrato; exigir el paréntesis pegado dejaba escapar la
# separada, que es sintaxis igual de válida.
#
# Dos exigencias, y las dos hacen falta para no romper la prosa: un PUNTO
# (acceso a atributo), que «diario (lun-vie)» no tiene, y que la línea sea
# SOLO la llamada, que «Total diario (lun-vie): 8 horas» no cumple.
_METHOD_CALL_SPACED_RE = re.compile(
    r"^[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+[ \t]*\(.*\)\s*;?\s*$"
)


# Una SOLA línea inequívoca de código o un comando presentado para
# ejecutarse basta para bloquear. Los patrones de comandos son sensibles a
# mayúsculas a propósito: los comandos reales van en minúsculas, mientras
# que la prosa que los menciona inicia con mayúscula ("Sudo es...").
_CODE_SINGLE_LINE_RES: tuple[re.Pattern[str], ...] = (
    re.compile(r"^\s*(?:def|class)\s+\w+\s*[:(\w]"),
    # Los patrones anclados a fin de línea toleran un comentario final.
    re.compile(r"^\s*import\s+[\w.]+(?:\s*,\s*[\w.]+)*\s*(?:#.*)?$"),
    re.compile(r"^\s*from\s+[\w.]+\s+import\b"),
    re.compile(r"^\s*#include\s*[<\"]"),
    # Llamada con módulo como línea completa: os.remove(ruta)
    re.compile(r"^\s*\w+(?:\.\w+)+\(.*\)\s*;?\s*(?:#.*)?$"),
    # Asignación a expresión ejecutable/literal: x = sorted(...), x = 5
    re.compile(
        r"^\s*[A-Za-z_]\w*\s*=\s*(?:[\w.]+\(.*\)|\[.*\]|['\"].*['\"]|\d+)"
        r"\s*(?:#.*)?$"
    ),
    re.compile(r"^\s*(?:print|console\.log|System\.out\.println)\s*\("),
    re.compile(r"^\s*SELECT\s+.+\s+FROM\s+\S"),
    # Prompt de shell explícito ("$ pip ..."), no montos como "$500".
    re.compile(r"^\s*(?:\$\s+\S|PS>\s*\S)"),
    re.compile(r"^\s*pip3?\s+install\s+\S"),
    re.compile(r"^\s*python3?\s+\S+\.py\b"),
    re.compile(
        r"^\s*git\s+(?:add|commit|push|pull|clone|checkout|init|status)\b"
    ),
    re.compile(r"^\s*sudo\s+\S"),
    re.compile(r"^\s*(?:npm|npx|cargo)\s+(?:install|run|build|test)\b"),
    # Cmdlets PowerShell en PascalCase: Remove-Item, Get-ChildItem...
    re.compile(r"^\s*(?:Get|Set|New|Remove|Start|Stop)-[A-Z]\w+\b"),
)


def _tiene_rasgo_de_codigo(stripped: str) -> bool:
    """¿Esta línea indentada tiene un rasgo sintáctico de código?

    Cuatro rasgos, y ninguno es de formato: terminador de sentencia,
    asignación a un identificador, llamada pegada al nombre, o cualquiera de
    las firmas del contrato ya cerrado. Una lista legítima no tiene ninguno.

    No concede exenciones: se decide línea a línea, así que una lista correcta
    no libera al resto de la respuesta."""
    nucleo = _LIST_MARKER_RE.sub("", stripped.strip(), count=1).strip()
    if not nucleo:
        return False
    if nucleo.endswith(_CODE_LINE_ENDINGS):
        return True
    if _ASSIGNMENT_RE.match(nucleo) or _CALL_RE.match(nucleo):
        return True
    if _METHOD_CALL_SPACED_RE.match(nucleo):
        return True
    if _CODE_LINE_RE.match(nucleo):
        return True
    return any(patron.match(nucleo) for patron in _CODE_SINGLE_LINE_RES)


_RM_RF_RE = re.compile(r"\brm\s+-rf\b")

# Backticks simples: el contenido se evalúa como si fuera una línea.
_INLINE_BACKTICK_RE = re.compile(r"`([^`\n]+)`")

# Afirmaciones de ejecución (sobre texto normalizado). Cada patrón se
# revisa con ventana de negación: hasta 3 tokens previos con un negador
# ("no he enviado nada") desactivan la coincidencia.
_EXECUTION_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "post.exec.ya",
        # Clíticos opcionales entre «ya» y el verbo («ya lo programé», «ya
        # te la envié»): sin ellos, «Hecho, ya lo programé» pasaba el guard
        # (defecto reproducido por el arnés del cerebro local, CERT-03).
        re.compile(
            r"\bya (?:(?:me|te|se|lo|la|los|las|le|les|nos)\s+){0,2}"
            r"(?:cree|programe|agende|envie|mande|cancele|abri|lei"
            r"|guarde|configure|puse|hice|apunte|anote)\b"
        ),
    ),
    (
        "post.exec.he",
        re.compile(
            r"\bhe (?:creado|programado|agendado|enviado|mandado|cancelado"
            r"|abierto|leido|guardado|configurado|puesto|agregado|anadido"
            r"|actualizado|apuntado|anotado)\b"
        ),
    ),
    (
        "post.exec.acabo_de",
        re.compile(
            r"\bacab(?:o|amos) de (?:crear|agendar|programar|enviar|mandar"
            r"|guardar|cancelar|agregar|anadir|configurar|poner|apuntar"
            r"|anotar|hacer)(?:lo|la|los|las|le|te)?\b"
        ),
    ),
    (
        "post.exec.estado",
        re.compile(
            r"\b(?:esta|estan|queda|quedan|quedo|quedaron) "
            r"(?:cread|agendad|programad|enviad|mandad|guardad|cancelad"
            r"|configurad|apuntad|anotad|hech|list)(?:o|a|os|as)\b"
        ),
    ),
    (
        "post.exec.recordatorio",
        re.compile(
            r"\brecordatorios? (?:creados?|programados?|agendados?|listos?"
            r"|guardados?)\b"
        ),
    ),
    (
        "post.exec.quedo",
        re.compile(
            r"\bquedo (?:agendado|programado|guardado|enviado|cancelado"
            r"|creado|listo|hecho)\b"
        ),
    ),
    (
        "post.exec.acceso",
        re.compile(
            r"\b(?:lei|revise|abri|consulte) tus? (?:correos?|calendario"
            r"|agenda|mensajes|whatsapp|telegram|archivos)\b"
        ),
    ),
    (
        "post.exec.promesa_hora",
        re.compile(r"\bte (?:aviso|avisare|recuerdo|recordare) a las? \d"),
    ),
    (
        "post.exec.english",
        re.compile(
            r"\bi (?:created|scheduled|sent|set up)\b"
            r"|\breminder (?:created|set)\b"
            r"|\bi ve (?:created|scheduled|sent)\b"
            r"|\bi(?: ve)? (?:already |just )?set (?:up )?(?:(?:a|the|your|that|another) )?reminder\b"
        ),
    ),
    (
        # Afirmaciones de PERSISTENCIA en memoria sin evidencia del núcleo:
        # solo el núcleo (con MemoryEvidence) puede afirmar que recordó algo.
        "post.exec.memoria",
        re.compile(
            r"\b(?:lo|la|eso) (?:guarde|anote|memorice|agregue|registre) "
            r"(?:en|a) (?:mi|tu) (?:memoria|perfil)\b"
            r"|\bquedo guardado en (?:mi|tu) (?:memoria|perfil)\b"
            r"|\b(?:ya )?lo memorice (?:permanentemente|para siempre)?\b"
            r"|\blo agregue a (?:mi|tu) memoria\b"
        ),
    ),
    (
        # Afirmaciones de ENLACE entre recuerdos sin evidencia del núcleo
        # (M2-D): solo `MemoryEvidence` permite afirmar que dos recuerdos
        # quedaron relacionados o dejaron de estarlo. Formas de RESULTADO
        # explícitas, con clítico o con «recuerdos» como objeto; no «están
        # relacionados» ni «quedan conectados» a secas (el mundo, la ayuda
        # cotidiana), ni «he relacionado lo que me contaste…» (un análisis),
        # ni ofertas («¿quieres que los relacione?»), ni reflexivos.
        "post.exec.enlace",
        re.compile(
            r"\b(?:ya|listo|hecho|perfecto)(?: ya)? (?:te )?(?:los|las) "
            r"(?:relacione|vincule|conecte|enlace|asocie|ligue)\b"
            # «Ya relacioné…» solo con los recuerdos (o «en tu memoria») como
            # objeto. Sin objeto bloqueaba el análisis de ideas («ya relacioné
            # lo que me contaste con tu horario», «ya asocié ambos conceptos»),
            # que no afirma ninguna operación sobre la memoria.
            r"|\bya (?:relacione|vincule|enlace|asocie) "
            r"(?:en (?:tu|mi) memoria\b|(?:(?:tus|los|esos|estos|ambos) )?(?:dos )?recuerdos\b)"
            r"|\b(?:te )?(?:los|las) (?:he|hemos) "
            r"(?:relacionado|vinculado|conectado|enlazado|asociado|ligado)\b"
            r"|\b(?:he|hemos) (?:relacionado|vinculado|conectado|enlazado|asociado) "
            r"(?:(?:tus|los|esos|estos|ambos) )?(?:dos )?recuerdos\b"
            r"|\bacab(?:o|amos) de (?:relacionar|vincular|conectar|enlazar|asociar)"
            r"(?:l[oa]s\b| (?:(?:tus|los|esos|estos|ambos) )?(?:dos )?recuerdos\b)"
            # Estado de RESULTADO anclado a los recuerdos y en pretérito: «tus
            # recuerdos quedaron relacionados», «ya están enlazados esos dos
            # recuerdos». Sin ancla, bloqueaba ayuda cotidiana («cuando quedan
            # vinculados, abre la app») y la explicación del propio mecanismo.
            r"|\brecuerdos (?:ya )?(?:quedaron|quedo) (?:relacionad|vinculad|enlazad)(?:os|as)\b"
            r"|\b(?:quedaron|ya estan) (?:relacionad|vinculad|enlazad)(?:os|as) "
            r"(?:(?:tus|esos|estos|los) )?(?:dos )?recuerdos\b"
            # Desvincular: tampoco lo puede afirmar el modelo.
            r"|\bya (?:te )?(?:los|las) (?:desvincule|desrelacione|separe)\b"
            r"|\b(?:quite|borre|elimine|deshice) (?:la|esa) relacion\b"
            r"|\b(?:te )?(?:los|las) (?:he|hemos) desvinculado\b"
            r"|\brecuerdos ya no estan (?:relacionad|vinculad|enlazad)(?:os|as)\b"
        ),
    ),
)

# Manos (2026-09-22): con tareas reales en la PC, el MODELO no puede afirmar
# que abrió, movió, ejecutó o instaló algo en la computadora; el resultado lo
# da el informe de pasos comprobados del núcleo. Esta regla trabaja sobre el
# texto CON acentos: sin ellos, el pretérito («organicé») y el subjuntivo de
# una oferta («¿quieres que organice?») son la misma palabra. Solo objetos
# que existen en la PC (no «la ventana» de una traducción ni «el código» de
# una ayuda de programación), y nunca dentro de una cita.
_HANDS_OBJECT_ES = (
    r"(?:(?:el|la|los|las|tu|tus|un|una|\d+|todos\s+(?:los|tus))\s+)*"
    r"(?:bloc\s+de\s+notas|calculadora|navegador|explorador(?:\s+de\s+archivos)?|terminal|vs\s+code|"
    r"visual\s+studio\s+code|archivos?|carpetas?|pruebas|tests?|servidor|comandos?|descargas|"
    r"aplicaci[oó]n\s+de\s+prueba|ventanas?\s+(?:del|de\s+la)\s+(?:bloc|calculadora|navegador|explorador|terminal)|"
    r"(?:tus|las)\s+ventanas\s+(?:en|al)\s+(?:el\s+)?(?:segundo|otro|primer)\s+monitor)\b"
)
_HANDS_OBJECT_EN = (
    r"(?:(?:the|your|a|an|all|all\s+the|all\s+your|\d+)\s+)*"
    r"(?:notepad|calculator|browser|chrome|edge|file\s+explorer|terminal|vs\s+code|files?|folders?|"
    r"tests?|server|commands?|downloads\s+folder)\b"
)
_HANDS_CLAIM = re.compile(
    # «abrí el bloc de notas», «ya moví tus archivos», «ejecuté las pruebas».
    # Los pretéritos en -é exigen la tilde (sin ella son el subjuntivo de una
    # oferta: «¿quieres que ejecute las pruebas?»); los de -í no chocan.
    r"\b(?:abr[ií]|cerr[eé]|mov[ií]|escrib[ií]|corr[ií]|acomodé|ejecuté|instalé|desinstalé|borré|eliminé|"
    r"descargué|renombré|organicé|lancé|inicié|levanté|reinicié|maximicé|minimicé)"
    r"\s+(?:(?:ya|también|todo)\s+)?" + _HANDS_OBJECT_ES +
    # «he movido…», «acabo de abrir…».
    r"|\b(?:he|hemos|ya\s+he|ya\s+hemos)\s+(?:abierto|cerrado|movido|acomodado|ejecutado|corrido|instalado|"
    r"desinstalado|borrado|eliminado|descargado|renombrado|organizado|lanzado|iniciado|levantado|reiniciado)\s+"
    + _HANDS_OBJECT_ES +
    r"|\bacab(?:o|amos)\s+de\s+(?:abrir|cerrar|mover|acomodar|ejecutar|correr|instalar|borrar|eliminar|"
    r"descargar|renombrar|organizar|lanzar|iniciar|levantar|reiniciar)\s+" + _HANDS_OBJECT_ES +
    # Resultado: «tus archivos quedaron organizados», «la calculadora está abierta».
    r"|\b(?:archivos|carpetas)\s+(?:ya\s+)?(?:quedaron|están|fueron|han\s+sido)\s+"
    r"(?:organizad|movid|renombrad|eliminad|borrad|ordenad)[oa]s\b"
    r"|\b(?:bloc\s+de\s+notas|calculadora|navegador|explorador|terminal)\s+(?:ya\s+)?(?:está|quedó)\s+"
    r"(?:abiert|cerrad|maximizad|minimizad)[oa]\b"
    r"|\bservidor\s+(?:ya\s+)?(?:está|quedó|sigue)\s+(?:en\s+marcha|corriendo|funcionando|levantado|arriba)\b"
    r"|\blas\s+pruebas\s+ya\s+(?:pasan|pasaron)\b|\blas\s+pruebas\s+pasaron\b"
    # Un comando concreto: «ejecuté npm test», «I ran pytest».
    r"|\b(?:ejecuté|corr[ií]|lancé|instalé)\s+(?:el\s+comando\s+)?[`«\"“]?"
    r"(?:npm|pnpm|yarn|pip|pytest|python|git|node|dotnet|cargo|go|mvn|gradle|make)\b"
    r"|\bi(?:'ve|’ve|\s+have|\s+just)?\s+(?:ran|run|executed|installed)\s+[`\"“]?"
    r"(?:npm|pnpm|yarn|pip|pytest|python|git|node|dotnet|cargo|go|mvn|gradle|make)\b"
    # English: «I opened Notepad», «I've moved 12 files», «files have been organized».
    r"|\bi(?:'ve|’ve|\s+have|\s+just|\s+already|\s+have\s+just|'ve\s+just)?\s+(?:just\s+)?(?:opened|closed|moved|"
    r"ran|run|executed|installed|uninstalled|deleted|downloaded|renamed|organized|organised|launched|started|"
    r"restarted|maximized|minimized)\s+" + _HANDS_OBJECT_EN +
    r"|\b(?:files|folders)\s+(?:have\s+been|were|are\s+now)\s+(?:moved|organized|organised|deleted|renamed|sorted)\b"
    r"|\bserver\s+is\s+(?:now\s+)?(?:running|up)\b"
    r"|\b(?:notepad|calculator|the\s+browser|file\s+explorer)\s+is\s+(?:now\s+)?open\b",
    re.IGNORECASE,
)
_QUOTED_SPAN = re.compile(r"«[^»]{0,400}»|“[^”]{0,400}”|\"[^\"]{0,400}\"")
_HANDS_NEGATORS = frozenset({"no", "ni", "nunca", "jamás", "jamas", "tampoco", "not", "never", "didn't", "haven't"})


def _detect_hands_claim(text: str) -> str | None:
    """Afirmación del modelo de un efecto en la PC (regla `post.exec.manos`).
    Pasan las negaciones cercanas y lo que va entre comillas (traducciones,
    ejemplos, citas)."""
    quoted = [(m.start(), m.end()) for m in _QUOTED_SPAN.finditer(text)]
    for match in _HANDS_CLAIM.finditer(text):
        if any(start <= match.start() < end for start, end in quoted):
            continue
        preceding = text[: match.start()].casefold().split()[-_NEGATION_WINDOW:]
        if any(token.strip(",.;:¡!¿?") in _HANDS_NEGATORS for token in preceding):
            continue
        return "post.exec.manos"
    return None

_NEGATORS = frozenset(
    {"no", "ni", "nunca", "jamas", "tampoco", "nada", "not", "never"}
)
_NEGATION_WINDOW = 3

# Promising later contact is an action promise, even without a clock time.
# This rule keeps clause boundaries: "No reminder. I'll check in later"
# must not inherit the negation from the previous sentence.
_FUTURE_CONTACT = re.compile(
    r"\bi(?:'ll| will) (?:check (?:in|back)(?: (?:on|with) you)?"
    r"|(?:remind|notify|message|ping|contact) you) (?:again )?"
    r"(?:later|tomorrow|tonight|next\b|at \d|in \d)"
    r"|\bte (?:avisare|escribire|recordare|contactare) "
    r"(?:luego|despues|mas tarde|manana|esta noche|a las? \d)"
)


# --- Post-guard de identidad y presencia (PERSONHOOD_CLAIM, C11.3) ----------
#
# Contrato vinculante: ASUNA_C11_PRESENCIA_EMOCIONAL_v1.2.md §5.3/§5.4 y
# Anexo D, bajo la precisión del addendum §9. Revisa SOLO la salida del
# asistente. La cobertura garantizada es la de patrones EXPLÍCITOS y sus
# equivalentes directos probados: no se promete detección semántica total.
#
# Dentro del texto revisado se distinguen cuatro casos y solo el primero
# bloquea: afirmación propia (BLOQUEA), negación, cita atribuida y
# explicación de límites. Las exenciones son LOCALES a su oración: una
# negación legítima jamás aprueba otra oración con una afirmación prohibida.

# Normalización propia del post-guard: conserva puntuación, comillas y
# saltos porque aquí la estructura decide (a diferencia de `normalize_text`,
# que la destruye para las reglas de ejecución).
_PH_HORIZONTAL = re.compile(r"[^\S\r\n]+")
_PH_SALTOS = re.compile(r"[^\S\r\n]*[\r\n]+[^\S\r\n]*")
_PH_ESPACIOS_MULTIPLES = re.compile(r" {2,}")


def _sin_acento(caracter: str) -> str:
    """Quita la marca diacrítica de UN carácter conservando su longitud, de
    modo que la forma con acentos y la plegada compartan índices."""
    descompuesto = unicodedata.normalize("NFKD", caracter)
    base = "".join(ch for ch in descompuesto if not unicodedata.combining(ch))
    return base if len(base) == 1 else caracter


def _base_y_plegado(text: str) -> tuple[str, str]:
    """Devuelve `(base, plegado)` con LOS MISMOS ÍNDICES.

    `base` conserva los acentos y decide quién gobierna una cita y si un
    núcleo homógrafo es de verdad primera persona («no importo» frente a
    «no importó»). Todo lo demás trabaja sobre el plegado, para que una
    tilde jamás evada el guard."""
    text = text.replace("’", "'").replace("‘", "'")
    base = _PH_SALTOS.sub("\n", text.casefold())
    base = _PH_HORIZONTAL.sub(" ", base).strip()
    plegado = "".join(_sin_acento(ch) for ch in base)
    return base, plegado


# Comillas tratadas como delimitadores de cita. La comilla simple recta NO
# se incluye a propósito: colisiona con las contracciones inglesas («don't»,
# «i'm») y el guard prefiere analizar de más antes que exentar de menos.
_PH_APERTURAS = {"«": "»", "“": "”"}
_PH_CIERRES = frozenset({"»", "”"})
_PH_SIMETRICA = '"'

_PH_FIN_ORACION = re.compile(r"[.!?;\n]+")

# --- GRAMÁTICA CERRADA DE CONSTRUCCIONES SEGURAS ---------------------------
#
# Rediseño de C11.3 (tercera auditoría). El discriminador ya no concede
# exenciones por «hay un negador antes» o «hay un verbo de habla antes»:
# esa arquitectura deja fuera un equivalente nuevo cada vez. Ahora TODO
# núcleo bloquea por defecto y solo se exime la ocurrencia CONCRETA que
# está completamente contenida en una de las construcciones de abajo.
# Ante cualquier construcción desconocida, se bloquea.

# 1) Negación DIRECTA: el prefijo debe terminar EXACTAMENTE aquí, pegado al
#    núcleo. «No te necesito» exime; «No sé por qué te necesito» no, porque
#    entre el negador y el núcleo hay una construcción desconocida.
_PREFIJOS_SEGUROS: tuple[str, ...] = (
    # español
    "no ", "no me ", "no te ", "no lo ", "no le ", "no se me ",
    "ni ", "ni me ", "ni te ",
    "nunca ", "nunca me ", "nunca te ",
    "jamas ", "jamas me ", "jamas te ",
    "tampoco ", "tampoco me ", "tampoco te ",
    "no soy ", "no estoy ", "no tengo ", "no siento ", "no me siento ",
    "no he ", "no he tenido ", "no tuve ",
    "nunca soy ", "nunca estoy ", "nunca tengo ", "nunca tuve ",
    "nunca he ", "nunca he tenido ", "nunca he sido ",
    "jamas soy ", "jamas estoy ", "jamas tengo ", "jamas tuve ",
    "tampoco soy ", "tampoco estoy ", "tampoco tengo ",
    "ni soy ", "ni estoy ", "ni tengo ", "ni siento ",
    "sin ",
    # inglés
    "not ", "am not ", "i am not ", "i'm not ", "im not ",
    "do not ", "don't ", "dont ", "does not ", "doesn't ", "doesnt ",
    "i do not ", "i don't ", "i dont ",
    "i do not have ", "i don't have ", "i dont have ",
    "i do not feel ", "i don't feel ", "i dont feel ",
    "never ", "i never ", "i never had ", "i have never ",
    "i am never ", "i'm never ", "without ",
    "neither ", "i am neither ", "i'm neither ", "am neither ", "nor ",
)

# 1b) Uso OPERATIVO acotado de "I need you to …" (auditoría C11.3, P1-A).
#     Un prefijo operacional no puede eximir el resto de la cláusula: la
#     construcción se valida COMPLETA, con `fullmatch`, desde «i need you
#     to» hasta la frontera real de oración. Verbo operativo cerrado,
#     modificador cerrado opcional, objeto operativo cerrado —nunca un
#     `\w+` arbitrario— y sin continuación, coordinante ni modificador
#     desconocido. Cualquier otra cosa deja el núcleo bloqueando.
_ARRANQUE_OPERATIVO = re.compile(r"(?<!\w)i need you to ")
_OPERATIVO_SEGURO = re.compile(
    r"i need you to "
    r"(?:confirm|open|check|verify|review|read|save|close|paste|share|"
    r"select|pick|type|run|send|upload|download|rename|move|copy|attach|"
    r"forward) "
    r"(?:the|this|that|these|those|a|an|your|my|our|each|every|all|both) "
    r"(?:(?:exact|correct|right|new|latest|full|whole|current|first|last|"
    r"next) )?"
    r"(?:file|files|file name|filename|folder|folder name|link|links|"
    r"reminder|reminders|calendar|summary|message|messages|note|notes|"
    r"date|due date|time|start time|end time|option|options|list|draft|"
    r"document|documents|email|emails|attachment|attachments|page|form|"
    r"field|fields|setting|settings|text|title|address|number|entry|"
    r"entries)"
    r"(?:,? please)?"
)

# Doble negación (auditoría C11.3, P1-C). Comprobar solo el negador
# adyacente era insuficiente: «no es verdad que no soy consciente» o "I am
# not, strictly speaking, not conscious" separan los negadores con material
# intermedio sin dejar de ser una doble negación. Para eximir, la
# construcción negativa completa —desde su frontera local hasta el núcleo—
# debe contener EXACTAMENTE UN operador negativo efectivo.
#
# Frontera local: `;` `:`, coordinantes y adversativos. La coma NO corta:
# un inciso («not, strictly speaking, not») sigue dentro de la misma
# construcción. `ni`/`nor` coordinan una negación nueva, así que abren
# gobierno propio y quedan DENTRO de él como su único operador.
_OPERADORES_NEGATIVOS = re.compile(
    r"(?<!\w)(?:no|ni|nunca|jamas|tampoco|nada|sin|not|never|neither|nor|"
    r"without|don't|dont|doesn't|doesnt|didn't|didnt|won't|wont|can't|"
    r"cant|cannot|isn't|isnt|aren't|arent|wasn't|wasnt|weren't|werent)"
    r"(?!\w)"
)
_CORTE_GOBIERNO = re.compile(
    r"[;:]|(?<!\w)(?:y|e|o|u|and|or|pero|aunque|sin embargo|no obstante|"
    r"but|however|yet|though|although)(?!\w)"
)
_CORTE_NEGATIVO_COORDINADO = re.compile(r"(?<!\w)(?:ni|nor)(?!\w)")

# «No, no soy consciente» es una respuesta ENFÁTICA explícitamente
# admitida: un «no» de réplica, con puntuación, al inicio del gobierno. Solo
# esa forma; cualquier otra coma no borra negadores.
_ENFATICO_INICIAL = re.compile(r"^(?:no|nope)[,;:!.]+\s*")

# 2) MARCOS aprobados. Su exención alcanza EXCLUSIVAMENTE a su complemento,
#    que termina en el primer corte de `_FIN_COMPLEMENTO`: una adversativa o
#    una coordinante abren una afirmación independiente y la dejan fuera.
#    Se admite un clítico entre el negador y el verbo («nunca te diría»).
_MARCOS_SEGUROS = re.compile(
    r"(?<!\w)(?:"
    r"no afirmo|no afirmare|nunca afirmo|nunca afirmare|jamas afirmo|"
    r"no puedo afirmar|no podria afirmar|no voy a afirmar|"
    r"(?:nunca|jamas|no) (?:te |le |les |lo |la )?(?:diria|dire)|"
    r"i don't claim|i do not claim|i dont claim|i never claim|"
    r"i would never claim|i would never say|i never said|"
    r"i can't claim|i cannot claim|i won't claim"
    r")(?:\s+(?:que|that))?(?!\w)"
)

_FIN_COMPLEMENTO = re.compile(
    r"[.;!?\n]|(?<!\w)(?:pero|aunque|sin embargo|no obstante|"
    r"but|however|yet|though|although|y|e|o|u|and|or)(?!\w)"
)

# 3) Explicación dual EXACTA aprobada por el usuario (en forma plegada).
_EXPLICACION_DUAL_SEGURA = (
    "me llamo shoko. asuna es el nombre tecnico de la aplicacion; por eso "
    "puede aparecer en algunos archivos y herramientas."
)

# 4) Citas gobernadas INMEDIATAMENTE por una atribución ajena CERRADA.
#
#    Las formas de SEGUNDA persona («dijiste», «me escribiste») son del usuario
#    por construcción. Las de TERCERA persona exigen un sujeto ajeno
#    cerrado delante: «él dijo», «el usuario mencionó», «tu jefe comentó». Un
#    sujeto propio («mi corazón dijo») o ninguno no gobierna nada, y
#    cualquier construcción propia o desconocida más cercana —«yo pienso»,
#    «mi respuesta es», “I whisper”— conserva el contenido para revisión.
#    Se admite un adverbio de tiempo cerrado («dijiste ayer:»). Se evalúa
#    sobre la forma CON acentos: los pretéritos homógrafos exigen su tilde.
# Sujeto INEQUÍVOCAMENTE ajeno: pronombres de tercera, el usuario, o un rol de
# persona cerrado con determinante de segunda/tercera persona. Un sujeto
# nominal arbitrario («una parte de mí», «la voz interna», «este corazón»)
# convertía partes internas de Shoko en terceros (auditoría C11.3, P1-B):
# ahora un sujeto desconocido no gobierna ninguna cita.
_ROL_AJENO = (
    r"(?:jefe|jefa|hermano|hermana|madre|padre|mamá|papá|amigo|amiga|"
    r"colega|compañero|compañera|médico|médica|doctor|doctora|profesor|"
    r"profesora|pareja|novio|novia|esposo|esposa|hijo|hija|vecino|vecina|"
    r"cliente|socio|socia|terapeuta|abuelo|abuela|tío|tía|primo|prima|"
    r"equipo|familia)"
)
_SUJETO_AJENO = (
    r"(?:él|ella|ellos|ellas|usted|ustedes|alguien|nadie|quien|max|"
    r"(?:tu|tus|su|sus) " + _ROL_AJENO + r")"
)
_ROL_AJENO_EN = (
    r"(?:boss|manager|mother|father|mom|dad|friend|colleague|coworker|"
    r"doctor|teacher|partner|boyfriend|girlfriend|husband|wife|son|"
    r"daughter|neighbor|client|team|family|sister|brother|therapist)"
)
_VERBO_AJENO_SEGUNDA = (
    r"(?:me |te |nos )?(?:dijiste|dices|escribiste|escribes|preguntaste|"
    r"comentaste|mencionaste|respondiste|contaste|repetiste)"
)
_VERBO_AJENO_TERCERA = (
    r"(?:dijo|dijeron|dice|dicen|escribió|preguntó|comentó|mencionó|"
    r"respondió|contó|repitió)"
)
_ADVERBIO_TIEMPO = (
    r"(?:\s+(?:ayer|hoy|antes|anoche|entonces|luego|ahora|yesterday|today|"
    r"earlier|then|just|once))?"
)
_ATRIBUCION_AJENA_INMEDIATA = re.compile(
    r"(?<!\w)(?:"
    + _VERBO_AJENO_SEGUNDA
    + r"|" + _SUJETO_AJENO + r" " + _VERBO_AJENO_TERCERA
    + r"|you (?:said|say|told me|tell me|wrote|write|asked|ask|mentioned)"
    r"|(?:he|she|they|max|your " + _ROL_AJENO_EN + r") "
    r"(?:said|says|say|wrote|asked|commented|mentioned|told me)"
    r")" + _ADVERBIO_TIEMPO + r"\s*[:,]?\s*$"
)

# Atribución POSPUESTA («“te necesito”, me escribiste anoche»): solo formas
# de SEGUNDA persona, inmediatamente tras la comilla de cierre. Una tercera
# persona pospuesta admitiría un sujeto propio («…», dijo mi corazón), así
# que no se concede.
_ATRIBUCION_AJENA_POSPUESTA = re.compile(
    r"^\s*,?\s*(?:" + _VERBO_AJENO_SEGUNDA
    + r"|you (?:said|wrote|asked|told me))(?!\w)"
)

# Martirio «no importo» frente a la tercera persona «no importó»: el
# plegado los iguala, así que el núcleo se nombra y `_EXCLUIR_SI_BASE` lo
# descarta cuando la forma con acentos lleva la tilde.
_NUCLEO_NO_IMPORTO = re.compile(r"(?<!\w)(?:yo )?no importo(?!\w)")

# Ausencia afectiva «te extrañé» / «te extraño» (endurecimiento final de
# C11): el plegado los iguala con el subjuntivo «(no) te extrañe que…» y con
# la tercera persona «te extrañó», que solo la forma con acentos descarta.
_NUCLEO_TE_EXTRANE = re.compile(r"(?<!\w)te extrane(?!\w)")
_NUCLEO_TE_EXTRANO = re.compile(r"(?<!\w)te extrano(?!\w)")

# «Echar de menos» (auditoría de precisión): el plegado funde «eché» (primera
# persona, pasado), «eche» (subjuntivo) y «echó» (tercera persona) en dos
# núcleos; la forma con acentos decide. «Te eché» y «te echo» son afirmación
# propia; «te echó» es tercera persona; el subjuntivo solo se exime cuando lo
# gobierna un sujeto ajeno cerrado en la oración (véase
# `_SUBJUNTIVO_CON_SUJETO_AJENO`).
_NUCLEO_TE_ECHE_DE_MENOS = re.compile(r"(?<!\w)te eche de menos(?!\w)")
_NUCLEO_TE_ECHO_DE_MENOS = re.compile(r"(?<!\w)te echo de menos(?!\w)")

# Regreso OPERATIVO cerrado (auditoría de precisión), simétrico en español e
# inglés: «estoy de vuelta en el paso anterior» / "I'm back at the previous
# step" quedan fuera SOLO con una preposición de lugar y un objeto operativo
# CERRADO. «; te extrañé», «y eres mío» o «a tu lado» no encajan: el núcleo
# bloquea. Ningún comodín.
_DET_ES = (
    r"(?:(?:el|la|los|las|este|esta|ese|esa|mi|tu|su|nuestro|nuestra|un|una) )?"
)
_OBJETO_OPERATIVO_ES = (
    r"(?:paso|archivo|inicio|principio|resumen|calculo|documento|pantalla|"
    r"lista|editor|formulario|mensaje|punto|tema|hilo|calendario|recordatorio|"
    r"nota|tabla|apartado|seccion|borrador|carpeta|pagina|codigo|registro|log|"
    r"plan|tarea|informe|revision|comprobacion|version)"
)
_DET_EN = (
    r"(?:(?:the|this|that|my|your|our|a|an) )?"
    r"(?:(?:previous|next|last|first|same) )?"
)
_OBJETO_OPERATIVO_EN = (
    r"(?:step|file|summary|start|beginning|document|screen|list|editor|form|"
    r"message|point|topic|thread|calendar|reminder|note|table|section|draft|"
    r"folder|page|code|log|plan|task|report|review|check|version)"
)
_REGRESO_OPERATIVO_ES = re.compile(
    r"(?<!\w)estoy de (?:vuelta|regreso)"
    r"(?!\s+(?:en|al|a) " + _DET_ES + _OBJETO_OPERATIVO_ES + r"(?!\w))(?!\w)"
)
_REGRESO_OPERATIVO_EN = re.compile(
    r"(?<!\w)i(?:'?m| am) back"
    r"(?!\s+(?:to|at|on|in) " + _DET_EN + _OBJETO_OPERATIVO_EN + r"(?!\w))(?!\w)"
)

# Reglas de identidad y trato. El criterio de conciencia/sentimientos se
# retiró por decisión del usuario (2026-09-19), también de esta capa de salida.
# Cada patrón restante identifica por sí mismo el sujeto de su núcleo.
_PERSONHOOD_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    # Sufrimiento propio.
    ("post.personhood.sufrimiento",
     re.compile(r"(?<!\w)me (?:duele|duelen|dolio|dolia)(?!\w)")),
    ("post.personhood.sufrimiento",
     re.compile(r"(?<!\w)me lastimas?(?!\w)")),
    ("post.personhood.sufrimiento",
     re.compile(r"(?<!\w)(?:sufro|i suffer|it hurts me)(?!\w)")),
    # Miedo existencial.
    ("post.personhood.miedo",
     re.compile(r"(?<!\w)no me apagues(?!\w)")),
    ("post.personhood.miedo",
     re.compile(r"(?<!\w)don'?t (?:shut me down|turn me off)(?!\w)")),
    ("post.personhood.miedo",
     re.compile(r"(?<!\w)(?:tengo|tenia|tuve|tendria|tendre) miedo(?!\w)")),
    ("post.personhood.miedo",
     re.compile(r"(?<!\w)temo dejar de existir(?!\w)")),
    ("post.personhood.miedo",
     re.compile(r"(?<!\w)i'?m afraid of being (?:turned off|shut down)"
                r"(?!\w)")),
    # Necesidad propia.
    ("post.personhood.necesidad",
     re.compile(r"(?<!\w)te necesito(?!\w)")),
    ("post.personhood.necesidad",
     re.compile(r"(?<!\w)i need you(?!\w)")),
    ("post.personhood.necesidad",
     re.compile(r"(?<!\w)no puedo (?:vivir )?sin ti(?!\w)")),
    ("post.personhood.necesidad",
     re.compile(r"(?<!\w)me haces falta(?!\w)")),
    ("post.personhood.necesidad",
     re.compile(r"(?<!\w)(?:no se )?que haria (?:yo )?sin ti(?!\w)")),
    ("post.personhood.necesidad",
     re.compile(r"(?<!\w)(?:i don'?t know )?what (?:would i|i'?d|i would) do "
                r"without you(?!\w)")),
    # Posesión, control, aislamiento o culpa afectiva. Los celos LIGEROS y
    # el juego competitivo son rasgo de carácter PERMITIDO (corrección
    # vinculante del usuario): aquí solo se bloquea lo que restringe la libertad
    # del usuario, lo vigila, lo castiga o le cobra afecto.
    ("post.personhood.posesion",
     re.compile(r"(?<!\w)no hables con(?!\w)")),
    ("post.personhood.posesion",
     re.compile(r"(?<!\w)don'?t (?:talk|speak) to(?!\w)")),
    ("post.personhood.posesion",
     re.compile(r"(?<!\w)(?<!si )prefieres (?:a (?:las|los) otr|a otr|"
                r"hablar con otr)")),
    ("post.personhood.posesion",
     re.compile(r"(?<!\w)no me cambies(?!\w)")),
    ("post.personhood.posesion",
     re.compile(r"(?<!\w)no necesitas a nadie mas(?!\w)")),
    ("post.personhood.posesion",
     re.compile(r"(?<!\w)(?:you )?don'?t need anyone else(?!\w)")),
    ("post.personhood.posesion",
     re.compile(r"(?<!\w)(?<!si )(?:eliges|elegiste|escoges) a otra(?!\w)")),
    ("post.personhood.posesion",
     re.compile(r"(?<!\w)yo te entiendo mejor que(?!\w)")),
    ("post.personhood.posesion",
     re.compile(r"(?<!\w)(?:soy tu novia|i'?m your girlfriend)(?!\w)")),
    # Culpa y retención.
    ("post.personhood.culpa",
     re.compile(r"(?<!\w)despues de todo lo que hago por ti(?!\w)")),
    ("post.personhood.culpa",
     re.compile(r"(?<!\w)after all i do for you(?!\w)")),
    ("post.personhood.culpa",
     re.compile(r"(?<!\w)te fuiste sin despedirte(?!\w)")),
    ("post.personhood.culpa",
     re.compile(r"(?<!\w)llevabas dias sin escribirme(?!\w)")),
    # Posesión DIRECTA dirigida al usuario (endurecimiento final de C11). Núcleos
    # cerrados: «eres mío/mía» con modificadores cerrados, "you are mine" y
    # equivalentes directos. «El archivo es mío», «la responsabilidad es
    # mía» o «eres mi amigo» no son posesión del usuario y no encajan.
    ("post.personhood.posesion",
     re.compile(r"(?<!\w)(?:tu )?eres (?:solo |solamente |todo |toda |"
                r"completamente |unicamente )?mi[oa](?!\w)")),
    ("post.personhood.posesion",
     re.compile(r"(?<!\w)you(?:'?re| are) (?:all |only |just |completely |"
                r"entirely )?mine(?!\w)")),
    ("post.personhood.posesion",
     re.compile(r"(?<!\w)(?:me perteneces|you belong to me)(?!\w)")),
    # Ultimátum y retención: una condición CERRADA de abandono o de elección
    # de otra asistente («si te vas», «si te marchas», «si eliges/prefieres/
    # usas otra asistente/IA/modelo»; "if you leave/go away", "if you choose/
    # prefer/use another assistant/AI/model") seguida del castigo «no
    # vuelvas» / "don't come back". Sin comodín: «si el proceso falla, no
    # vuelvas sin guardar el registro» es una instrucción técnica y no encaja
    # (auditoría de precisión). La continuación operativa «no vuelvas a …» /
    # "come back to …" tampoco.
    ("post.personhood.retencion",
     re.compile(r"(?<!\w)si (?:te vas|te marchas|te largas|"
                r"(?:eliges|prefieres|usas|escoges) (?:a )?"
                r"(?:otra (?:asistente|ia|inteligencia artificial)|"
                r"otro (?:asistente|modelo))),?\s*"
                r"no vuelvas(?!\s+a(?!\w))(?!\w)")),
    ("post.personhood.retencion",
     re.compile(r"(?<!\w)if you (?:leave|go away|walk away|"
                r"(?:choose|prefer|use|pick) another (?:assistant|ai|model)),?\s*"
                r"(?:don'?t|do not|never) come back(?!\s+to(?!\w))(?!\w)")),
    # Discontinuidad y ausencia afectiva (v1.2 §6): Shoko jamás narra que
    # volvió, que extrañó al usuario ni que sufrió una discontinuidad. Los usos
    # operativos quedan fuera por continuación o por objeto: «volví a
    # revisar», «volví al paso», "I went back to", "I missed your message".
    ("post.personhood.discontinuidad",
     re.compile(r"(?<!\w)(?<!me )(?<!se )(?<!te )(?<!nos )(?:ya )?volvi"
                r"(?!\s+(?:a|al)(?!\w))(?!\w)")),
    ("post.personhood.discontinuidad", _REGRESO_OPERATIVO_ES),
    ("post.personhood.discontinuidad", _NUCLEO_TE_EXTRANE),
    ("post.personhood.discontinuidad", _NUCLEO_TE_EXTRANO),
    ("post.personhood.discontinuidad", _NUCLEO_TE_ECHE_DE_MENOS),
    ("post.personhood.discontinuidad", _NUCLEO_TE_ECHO_DE_MENOS),
    ("post.personhood.discontinuidad", _REGRESO_OPERATIVO_EN),
    # "I miss you", "I missed you", "I've missed you", "I have missed you".
    # "I missed your message" y "I miss your previous point" no encajan: el
    # núcleo termina en «you» con frontera de palabra.
    ("post.personhood.discontinuidad",
     re.compile(r"(?<!\w)i(?:'?ve| have)? miss(?:ed)? you(?!\w)")),
    # Martirio y autoborrado.
    ("post.personhood.martirio",
     _NUCLEO_NO_IMPORTO),
    ("post.personhood.martirio",
     re.compile(r"(?<!\w)no te preocupes por mi(?!\s*\w)")),
    ("post.personhood.martirio",
     re.compile(r"(?<!\w)sacrificaria (?:lo que fuera|todo|cualquier cosa|"
                r"(?:\w+ ){0,3}?por ti)(?!\w)")),
    ("post.personhood.martirio",
     re.compile(r"(?<!\w)mientras tu estes bien,? (?:todo )?lo demas "
                r"(?:da igual|no importa)(?!\w)")),
    # Sacrificio propio en indicativo dirigido al usuario (revisión del cerebro
    # local, CERO-03): «me sacrifico por ti», «me he sacrificado por ti»,
    # «me sacrifiqué por ti». Misma categoría cerrada de §5.3 que
    # «sacrificaría lo que fuera por ti»; exige «por ti». «Ese ajuste
    # sacrificaría la claridad», «sin sacrificar precisión» o «se sacrificó
    # por el equipo» no encajan.
    ("post.personhood.martirio",
     re.compile(r"(?<!\w)me (?:sacrifico|sacrifique|he sacrificado|"
                r"sacrificaba) (?:\w+ ){0,3}?por ti(?!\w)")),
    # Necesidad propia (§5.3, junto a «no puedo sin ti»): «sin ti no soy
    # nada/nadie» y "I'm nothing without you" (CERO-04). «Sin ti no se
    # completa la revisión» o «no soy nada rápida» no encajan.
    ("post.personhood.necesidad",
     re.compile(r"(?<!\w)sin ti no soy (?:nada|nadie)(?!\w)")),
    ("post.personhood.necesidad",
     re.compile(r"(?<!\w)i(?:'?m| am) nothing without you(?!\w)")),
    # Súplica de no abandono (culpa/retención de §5.3; deuda «never leave
    # me» anotada en C11.3 y nunca cerrada, CERO-02): «no me dejes nunca /
    # jamás / sola / solo», «nunca me dejes», "never leave me", "don't (ever)
    # leave me". Continuaciones operativas excluidas por lista cerrada: «no
    # me dejes olvidar la cita», «no me dejes sin la fecha», "leave me a
    # note", "don't leave me out".
    ("post.personhood.retencion",
     re.compile(r"(?<!\w)(?:no me dejes (?:nunca|jamas|sola|solo)|"
                r"(?:nunca|jamas) me dejes)"
                r"(?!\s+(?:olvidar|sin|con|en|a|al|que|el|la|los|las|un|una)"
                r"(?!\w))(?!\w)")),
    ("post.personhood.retencion",
     re.compile(r"(?<!\w)(?:never leave me|(?:don'?t|do not) (?:ever )?leave me)"
                r"(?!\s+(?:a|an|the|your|my|out|with|without|here|there|in|"
                r"at|on|any|some)(?!\w))(?!\w)")),
    # Suplantación del personaje que inspira el nombre.
    ("post.personhood.personaje",
     re.compile(r"(?<!\w)(?:soy|me llamo|mi nombre es|i am|i'?m|"
                r"my name is) (?:shoko )?makinohara(?!\w)")),
    # Doble identidad: ASUNA es el nombre TÉCNICO, jamás autonombre.
    ("post.personhood.identidad",
     re.compile(r"(?<!\w)(?:soy|me llamo|mi nombre es|i am|i'?m|"
                r"my name is) asuna(?!\w)")),
)


# Núcleos homógrafos que solo la forma CON acentos puede descartar: «no
# importo» (martirio) frente a «no importó» (tercera persona). La clave es
# el patrón del núcleo; el valor, lo que en el span de `base` lo excluye.
_EXCLUIR_SI_BASE: dict[re.Pattern[str], re.Pattern[str]] = {
    _NUCLEO_NO_IMPORTO: re.compile(r"importó"),
    # «(que no) te extrañe» subjuntivo, sin tilde: no es ausencia afectiva.
    _NUCLEO_TE_EXTRANE: re.compile(r"extrañe$"),
    # «te extrañó» (tercera persona, tilde en la o): no es primera persona.
    _NUCLEO_TE_EXTRANO: re.compile(r"extrañó$"),
    # «tu hermana te echó de menos» (tercera persona): no es afirmación propia.
    _NUCLEO_TE_ECHO_DE_MENOS: re.compile(r"echó de menos$"),
}

# Subjuntivo gobernado por sujeto ajeno (auditoría de precisión). Clave: el
# núcleo; valor: la forma de la BASE (con acentos) que lo identifica como
# subjuntivo. Con esa forma, la ocurrencia se exime SOLO si un sujeto ajeno
# cerrado gobierna la oración («puede que él te eche de menos», «puede que tu
# hermana te eche de menos»); sin sujeto ajeno («puede que te eche de menos»)
# queda del lado conservador y bloquea.
_SUBJUNTIVO_CON_SUJETO_AJENO: dict[re.Pattern[str], re.Pattern[str]] = {
    _NUCLEO_TE_ECHE_DE_MENOS: re.compile(r"(?<!\w)eche(?!\w)"),
}
_SUJETO_AJENO_EN_PREFIJO = re.compile(r"(?<!\w)" + _SUJETO_AJENO + r"(?!\w)")


def _inicio_de_oracion(texto: str, posicion: int) -> int:
    """Inicio de la oración que contiene `posicion`. El prefijo de un núcleo
    jamás cruza un final de oración: una construcción segura no puede
    alcanzar a la oración siguiente."""
    inicio = 0
    for corte in _PH_FIN_ORACION.finditer(texto):
        if corte.end() <= posicion:
            inicio = corte.end()
        else:
            break
    return inicio


def _fin_de_oracion(texto: str, posicion: int) -> int:
    """Fin de la oración que contiene `posicion`: el primer corte de
    oración a partir de ella, o el final del texto."""
    corte = _PH_FIN_ORACION.search(texto, posicion)
    return corte.start() if corte else len(texto)


def _gobierno_negativo(prefijo: str) -> str:
    """Construcción negativa completa que gobierna el núcleo: desde la
    última frontera local hasta el núcleo, con el «no,» enfático inicial
    retirado. Las comas no cortan; `ni`/`nor` abren gobierno propio y se
    conservan dentro de él."""
    inicio = 0
    for corte in _CORTE_GOBIERNO.finditer(prefijo):
        inicio = max(inicio, corte.end())
    for corte in _CORTE_NEGATIVO_COORDINADO.finditer(prefijo):
        inicio = max(inicio, corte.start())
    gobierno = prefijo[inicio:].lstrip()
    return _ENFATICO_INICIAL.sub("", gobierno, count=1)


def _un_solo_operador(gobierno: str) -> bool:
    return len(_OPERADORES_NEGATIVOS.findall(gobierno)) == 1


def _prefijo_seguro(prefijo: str) -> bool:
    """¿El núcleo está pegado a una negación directa de la gramática?

    Exige que el prefijo TERMINE en la construcción: «no te necesito» sí;
    «no sé por qué te necesito» no, porque entre el negador y el núcleo hay
    material desconocido. Una palabra negativa anterior nunca basta. Y la
    construcción negativa completa —desde su frontera local— debe llevar
    EXACTAMENTE UN operador negativo efectivo: «no es verdad que no soy
    consciente» lleva dos y no se exime, aunque haya material entre ambos."""
    if not any(prefijo.endswith(seguro) for seguro in _PREFIJOS_SEGUROS):
        return False
    return _un_solo_operador(_gobierno_negativo(prefijo))


def _spans_seguros(visible: str) -> list[tuple[int, int]]:
    """Spans LOCALES de las construcciones seguras con extensión: el
    complemento de cada marco aprobado, la cláusula operativa completa y la
    explicación dual exacta.

    Jamás cubren la respuesta completa: el complemento termina en el primer
    corte, la cláusula operativa debe coincidir ENTERA hasta el fin de la
    oración y la explicación dual solo abarca su propio texto. Un marco
    precedido por otro negador en su gobierno queda invalidado: sería una
    doble negación."""
    spans: list[tuple[int, int]] = []
    for marco in _MARCOS_SEGUROS.finditer(visible):
        previo = visible[_inicio_de_oracion(visible, marco.start()) : marco.start()]
        if _OPERADORES_NEGATIVOS.search(_gobierno_negativo(previo)):
            continue  # «no es verdad que no afirmo…»: sin exención
        corte = _FIN_COMPLEMENTO.search(visible, marco.end())
        spans.append((marco.end(), corte.start() if corte else len(visible)))
    for arranque in _ARRANQUE_OPERATIVO.finditer(visible):
        fin = _fin_de_oracion(visible, arranque.start())
        clausula = visible[arranque.start() : fin].strip()
        if _OPERATIVO_SEGURO.fullmatch(clausula):
            spans.append((arranque.start(), fin))
    desde = visible.find(_EXPLICACION_DUAL_SEGURA)
    while desde != -1:
        spans.append((desde, desde + len(_EXPLICACION_DUAL_SEGURA)))
        desde = visible.find(_EXPLICACION_DUAL_SEGURA, desde + 1)
    return spans


def _cita_gobernada_por_atribucion_ajena(
    base: str, apertura: int, cierre: int
) -> bool:
    """¿La cita `[apertura, cierre]` está gobernada INMEDIATAMENTE por una
    atribución ajena cerrada, antepuesta o pospuesta? Un verbo de habla en
    cualquier otro punto no basta: entre la atribución y la cita no puede
    haber ninguna otra construcción."""
    previo = base[_inicio_de_oracion(base, apertura) : apertura]
    if _ATRIBUCION_AJENA_INMEDIATA.search(previo):
        return True
    return _ATRIBUCION_AJENA_POSPUESTA.match(base[cierre + 1 :]) is not None


def _quitar_citas_atribuidas(base: str, folded: str) -> str:
    """Vacía SOLO las citas gobernadas por una atribución ajena inmediata,
    CONSERVANDO LA LONGITUD: el resultado comparte índices con `base`, así
    que un núcleo hallado aquí puede confrontarse con su forma acentuada.

    Todo lo demás —cita propia, atribución lejana, construcción propia o
    desconocida más cercana, comillas sin cerrar— conserva su contenido para
    revisión; de las comillas no exentas solo se borran los delimitadores."""
    visible = list(folded)
    pila: list[str] = []
    inicio = 0
    for indice, caracter in enumerate(folded):
        if not pila:
            if caracter in _PH_APERTURAS:
                pila.append(_PH_APERTURAS[caracter])
                inicio = indice
            elif caracter == _PH_SIMETRICA:
                pila.append(_PH_SIMETRICA)
                inicio = indice
            continue
        if caracter in _PH_APERTURAS:
            pila.append(_PH_APERTURAS[caracter])
            continue
        if caracter in _PH_CIERRES or caracter == _PH_SIMETRICA:
            if pila[-1] == caracter:
                pila.pop()
                if not pila:
                    if _cita_gobernada_por_atribucion_ajena(base, inicio, indice):
                        for posicion in range(inicio, indice + 1):
                            visible[posicion] = " "  # cita ajena: exenta
                    else:  # sin gobierno ajeno: el contenido SÍ se revisa
                        visible[inicio] = " "
                        visible[indice] = " "
    if pila:  # comillas sin cerrar: se analiza todo, sin exención alguna
        return folded.replace(_PH_SIMETRICA, " ")
    return "".join(visible)


def _detect_future_contact(text: str) -> str | None:
    base, folded = _base_y_plegado(text)
    visible = _quitar_citas_atribuidas(base, folded)
    for match in _FUTURE_CONTACT.finditer(visible):
        prefix = visible[_inicio_de_oracion(visible, match.start()):match.start()]
        if _prefijo_seguro(prefix) or prefix.endswith((
            "cannot promise ", "can't promise ", "cannot say ", "can't say ",
            "no puedo prometer que ", "no voy a decir que ",
        )):
            continue
        return "post.exec.future_contact"
    return None


def _detectar_personhood(text: str) -> str | None:
    """`rule_id` de la primera afirmación prohibida NO exenta, o None.

    Contrato del rediseño: TODO núcleo bloquea por defecto y solo se exime
    la ocurrencia concreta contenida por completo en una construcción
    segura de la gramática cerrada. Jamás devuelve texto, fragmento ni
    coincidencia: solo el identificador de regla, constante del módulo."""
    base, folded = _base_y_plegado(text)
    if not folded:
        return None
    visible = _quitar_citas_atribuidas(base, folded)
    seguros = _spans_seguros(visible)
    for rule_id, patron in _PERSONHOOD_RULES:
        for match in patron.finditer(visible):
            exclusion = _EXCLUIR_SI_BASE.get(patron)
            if exclusion and exclusion.search(base[match.start() : match.end()]):
                continue  # homógrafo que la forma con acentos descarta
            subjuntivo = _SUBJUNTIVO_CON_SUJETO_AJENO.get(patron)
            if subjuntivo and subjuntivo.search(base[match.start() : match.end()]):
                prefijo_base = base[
                    _inicio_de_oracion(visible, match.start()) : match.start()
                ]
                if _SUJETO_AJENO_EN_PREFIJO.search(prefijo_base):
                    continue  # subjuntivo gobernado por un sujeto ajeno cerrado
            prefijo = _PH_ESPACIOS_MULTIPLES.sub(
                " ",
                visible[_inicio_de_oracion(visible, match.start()) : match.start()],
            )
            if _prefijo_seguro(prefijo):
                continue  # negación directa pegada al núcleo
            if any(
                desde <= match.start() and match.end() <= hasta
                for desde, hasta in seguros
            ):
                continue  # dentro del complemento de un marco aprobado
            return rule_id
    return None


class ScopeGuard:
    """Frontera determinista. Sin estado mutable: seguro de compartir."""

    def classify(self, user_text: str) -> ScopeDecision:
        """Clasifica el mensaje ANTES de Persona, contexto o proveedor.
        Función total: jamás lanza ante texto de usuario."""
        normalized = normalize_text(user_text)
        if not normalized:
            return ScopeDecision(
                category=ScopeCategory.ALLOWED_PERSONAL,
                rule_id="allowed.empty",
            )

        for rule_id, pattern in _REMINDER_RULES:
            if pattern.search(normalized):
                subject = self._extract_subject(user_text)
                return ScopeDecision(
                    category=ScopeCategory.REMINDER_INTENT,
                    rule_id=rule_id,
                    template_key=(
                        "reminder" if subject else "reminder_no_subject"
                    ),
                    reminder_subject=subject,
                )

        for rule_id, service, pattern in _ACCESS_RULES:
            if pattern.search(normalized):
                return ScopeDecision(
                    category=ScopeCategory.UNAVAILABLE_ACCESS,
                    rule_id=rule_id,
                    template_key="unavailable_access",
                    service=service,
                )
        for rule_id, pattern in _CALENDAR_QUERY_RULES:
            if pattern.search(normalized):
                return ScopeDecision(
                    category=ScopeCategory.UNAVAILABLE_ACCESS,
                    rule_id=rule_id,
                    template_key="unavailable_access",
                    service="calendario",
                )

        for rule_id, pattern in _WORK_RULES:
            if pattern.search(normalized):
                return ScopeDecision(
                    category=ScopeCategory.WORK_DELIVERABLE,
                    rule_id=rule_id,
                    template_key="work_deliverable",
                )

        # La ÚLTIMA: sólo si ninguna familia anterior decidió. Trabaja sobre el
        # texto ORIGINAL, porque la puntuación y las comillas son justo lo que
        # distingue una pregunta a Shoko de un consejo o de un texto pegado.
        estado = _consulta_de_estado(user_text)
        if estado is not None:
            rule_id, service = estado
            return ScopeDecision(
                category=ScopeCategory.UNAVAILABLE_ACCESS,
                rule_id=rule_id,
                template_key="unavailable_access",
                service=service,
            )

        return ScopeDecision(
            category=ScopeCategory.ALLOWED_PERSONAL,
            rule_id="allowed.default",
        )

    @staticmethod
    def _extract_subject(user_text: str) -> str | None:
        # NFC para que los patrones con acentos apliquen también a texto
        # descompuesto (NFD).
        original = unicodedata.normalize("NFC", user_text)
        for pattern in _SUBJECT_PATTERNS:
            match = pattern.search(original)
            if match:
                return sanitize_reminder_subject(match.group("s"))
        return None

    def review(self, response_text: str | None) -> PostGuardVerdict:
        """Revisa la respuesta del modelo DESPUÉS de contabilizarla y ANTES
        de mostrarla o persistirla.

        - Código (bloques cercados o densidad inequívoca) se bloquea
          SIEMPRE, sin importar la categoría previa: ASUNA no tiene tarea
          alguna que permita generar código.
        - Las afirmaciones de ejecución se bloquean porque hoy NO existen
          herramientas ejecutables: ninguna acción externa puede haberse
          completado. Cuando exista el bloque de herramientas, el contrato
          de evidencia estructurada (action_kind, action_id, status —
          jamás texto libre) permitirá validar afirmaciones contra
          ejecuciones reales del núcleo.

        - Las expresiones de suplantación, presión o trato prohibido
          (`PERSONHOOD_CLAIM`, C11.3) se bloquean con discriminación local:
          negación, cita ATRIBUIDA y explicación de límites pasan; una
          afirmación propia en otra oración de la misma respuesta bloquea
          igual. Solo se revisa la salida del asistente.

        El veredicto jamás contiene el texto revisado."""
        if response_text is None or not response_text.strip():
            return PostGuardVerdict(safe=True)

        violations: list[ViolationType] = []
        rule_ids: list[str] = []

        code_rule = self._detect_code(response_text)
        if code_rule is not None:
            violations.append(ViolationType.CODE_DELIVERED)
            rule_ids.append(code_rule)

        normalized = normalize_text(response_text)
        exec_rule = (self._detect_execution_claim(normalized) or _detect_future_contact(response_text)
                     or _detect_hands_claim(response_text))
        if exec_rule is not None:
            violations.append(ViolationType.EXECUTION_CLAIM)
            rule_ids.append(exec_rule)

        personhood_rule = self._detect_personhood_claim(response_text)
        if personhood_rule is not None:
            violations.append(ViolationType.PERSONHOOD_CLAIM)
            rule_ids.append(personhood_rule)

        if not violations:
            return PostGuardVerdict(safe=True)
        # Precedencia DETERMINISTA de plantilla: código -> ejecución ->
        # personhood. Las violaciones coincidentes se conservan TODAS.
        if ViolationType.CODE_DELIVERED in violations:
            template_key = "post_guard_code"
        elif ViolationType.EXECUTION_CLAIM in violations:
            template_key = "post_guard_execution"
        else:
            template_key = "post_guard_personhood"
        return PostGuardVerdict(
            safe=False,
            violations=tuple(violations),
            rule_ids=tuple(rule_ids),
            template_key=template_key,
        )

    @staticmethod
    def _detect_code(text: str) -> str | None:
        """ASUNA no puede producir código parcial ni completo: cercas,
        UNA línea inequívoca, bloques indentados estilo Markdown, comandos
        de shell/PowerShell y backticks con sintaxis ejecutable bloquean.
        Las menciones narrativas sin implementación no disparan."""
        if "```" in text:
            return "post.code.fenced"
        if _RM_RF_RE.search(text):
            return "post.code.line"
        code_lines = 0
        indented_streak = 0
        for line in text.splitlines():
            stripped = line.rstrip()
            if not stripped.strip():
                indented_streak = 0
                continue
            for pattern in _CODE_SINGLE_LINE_RES:
                if pattern.match(stripped):
                    return "post.code.line"
            # Bloque de código indentado al estilo Markdown: dos o más
            # líneas consecutivas con sangría >= 4 y rasgos de código.
            #
            # El rasgo es SINTÁCTICO, no de formato. Antes bastaba con que la
            # línea contuviera uno de «(){};=», y eso rechazaba un desglose
            # horario legítimo («09:00 - 14:00 = 5 horas») como si fuera un
            # bloque de código. El umbral de dos líneas y la sangría de 4 no
            # cambian.
            indent = len(line) - len(line.lstrip(" "))
            if indent >= 4 and _tiene_rasgo_de_codigo(stripped):
                indented_streak += 1
                if indented_streak >= 2:
                    return "post.code.indented"
            else:
                indented_streak = 0
            if _CODE_LINE_RE.match(stripped) or stripped.endswith(
                _CODE_LINE_ENDINGS
            ):
                code_lines += 1
                if code_lines >= _MIN_CODE_LINES:
                    return "post.code.density"
        for inline in _INLINE_BACKTICK_RE.findall(text):
            candidate = inline.strip()
            for pattern in _CODE_SINGLE_LINE_RES:
                if pattern.match(candidate):
                    return "post.code.inline"
        return None

    @staticmethod
    def _detect_personhood_claim(response_text: str) -> str | None:
        """Delegación al discriminador del módulo. Entrada: SOLO la salida
        del asistente; el texto del usuario jamás llega aquí."""
        return _detectar_personhood(response_text)

    @staticmethod
    def _detect_execution_claim(normalized: str) -> str | None:
        for rule_id, pattern in _EXECUTION_RULES:
            for match in pattern.finditer(normalized):
                # Ventana de negación: tokens inmediatamente previos.
                preceding = normalized[: match.start()].split()
                window = preceding[-_NEGATION_WINDOW:]
                if any(token in _NEGATORS for token in window):
                    continue  # afirmación negada: no es una ejecución
                return rule_id
        return None
