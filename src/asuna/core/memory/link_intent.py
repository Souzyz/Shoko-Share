"""Detección determinista de peticiones explícitas de relacionar dos recuerdos
(M2-D1).

Solo el texto del usuario; jamás el del modelo, recuerdos recuperados, documentos
ni citas. Detectar NO autoriza nada: después hay que resolver los dos
recuerdos bajo la puerta de sensibilidad y el usuario tiene que confirmar la
propuesta que ve.

No es comprensión general del lenguaje. Se reconoce una gramática CERRADA con
la misma estructura que la consulta de estado de `UNAVAILABLE_ACCESS`: se
retira el contenido citado, se parte en cláusulas por la puntuación de oración
y se ignora el bloque referido tras «:». La cláusula tiene que SER, entera,
una de estas formas:

- orden: `relaciona/conecta/vincula/enlaza/asocia/liga` A `con` B («junta»
  y «une» quedan fuera: también piden sumar o fusionar); volitiva o cortés
  (`quiero/quisiera/me gustaría/necesito/ocupo` o `(me) puedes/podrías` +
  infinitivo; `¿me relacionas…?`); A `y` B con marcador en los dos;
- declarativa: A `está/va/anda/queda relacionado/conectado/vinculado/ligado/
  asociado con/a` B; A `tiene que ver con` B; A `y` B `están relacionados`;
  solo cuenta si es lo único que dice el mensaje (más cortesías), salvo que
  termine en una orden («…, relaciónalos»);
- sin referencias («quiero vincular estos dos recuerdos», «relaciónalos»,
  «relaciona eso con …»): hay que preguntar cuáles;
- desvincular: se reconoce para responder con honestidad; no se ejecuta.

Una referencia necesita un MARCADOR de recuerdo («lo de/del», «eso de», «lo
que te conté de», «mi recuerdo de»…) en al menos un lado (en A para la
declarativa, en los dos para «y»), o «en tu memoria». Sin marcador es
conversación: «relaciona la Revolución Francesa con la Ilustración» no es una
operación sobre la memoria del usuario.

El módulo también clasifica la RESPUESTA del usuario a una propuesta de enlace
pendiente (`clasificar_respuesta`), con una gramática cerrada sobre el
mensaje completo: solo un sí entero confirma y solo un no entero rechaza; lo
demás pide aclaración.
"""

from __future__ import annotations

import enum
import re
import unicodedata
from dataclasses import dataclass, replace

from asuna.core.scope_guard import (
    _EST_CITAS,  # noqa: PLC2701 - la MISMA retirada de citas de UNAVAILABLE_ACCESS
    _clausulas,  # noqa: PLC2701 - la MISMA partición en cláusulas
    sanitize_reminder_subject,
)

# Una petición de enlace es corta. Una cláusula más larga no se analiza: acota
# el trabajo de las expresiones perezosas y no hay orden real que la necesite.
MAX_CLAUSE_CHARS = 300


class TipoPeticionEnlace(str, enum.Enum):
    RELACIONAR = "relacionar"  # dos referencias
    SIN_REFERENCIAS = "sin_referencias"  # hay que preguntar cuáles
    VARIAS = "varias"  # más de una petición en el mensaje
    CORTE_AMBIGUO = "corte_ambiguo"  # no se sabe dónde termina la primera
    DESVINCULAR = "desvincular"  # se reconoce; no se ejecuta aquí


@dataclass(frozen=True)
class PeticionDeEnlace:
    """Petición detectada. `a` y `b` son las referencias tal como las escribió
    el usuario, sin el marcador; son texto del usuario, no autoridad sobre ningún id."""

    tipo: TipoPeticionEnlace
    regla: str
    a: str | None = None
    b: str | None = None
    otras_clausulas: bool = False
    declarativa: bool = False
    # Marcador inequívoco de memoria («mi recuerdo de», «lo que te conté de»,
    # «en tu memoria»), no solo el coloquial «lo de». Con solo el coloquial y
    # sin ningún recuerdo que encaje, probablemente es un tema, no memoria.
    marcador_fuerte: bool = False

    def __repr__(self) -> str:  # sin referencias: son texto del usuario
        return f"PeticionDeEnlace(tipo={self.tipo.value}, regla={self.regla!r})"

    def __str__(self) -> str:
        return self.__repr__()


# --- Plegado que CONSERVA longitudes ------------------------------------------
# Las referencias se recortan del texto ORIGINAL por las mismas posiciones: el
# índice de términos conserva acentos, así que buscar con la forma plegada
# («sabado») no encontraría lo guardado como «sábado».


def _plegar(texto: str) -> str:
    salida: list[str] = []
    for ch in texto:
        base = "".join(
            c for c in unicodedata.normalize("NFKD", ch) if not unicodedata.combining(c)
        ).casefold()
        if len(base) != 1:
            base = ch.lower() if len(ch.lower()) == 1 else " "
        salida.append(base if (base.isalnum() or base == ",") else " ")
    return "".join(salida)


# --- Vocabulario cerrado (forma plegada) --------------------------------------

_AP = r"(?:(?:oye|oiga|shoko|hola|bueno|pues|entonces|ahora|y|a +ver|por +favor|porfa)[ ,]+)*"
_CI = r"(?:[ ,]+(?:por +favor|porfa|shoko|gracias|plis))*"
# «juntar» y «unir» quedan fuera a propósito: también piden sumar o fusionar
# («junta lo de la renta con lo del súper y dime cuánto es»).
_V_IMP = r"(?:relaciona|conecta|vincula|enlaza|asocia|liga)"
_V_INF = r"(?:relacionar|conectar|vincular|enlazar|asociar|ligar)"
_V_TU = r"(?:relacionas|conectas|vinculas|enlazas|asocias|ligas)"
_VOL = r"(?:quiero|quisiera|me +gustaria|necesito|ocupo)"
_PODER = r"(?:(?:me +)?(?:puedes|podrias))"
_PEDIDO = rf"(?:{_V_IMP}|{_VOL} +{_V_INF}|{_PODER} +{_V_INF}|me +{_V_TU})"
_PEDIDO_INTERROGATIVO = rf"(?:{_PODER} +{_V_INF}|me +{_V_TU})"
_CLITICO = (
    r"(?:relacional[oa]s|conectal[oa]s|vinculal[oa]s|enlazal[oa]s|asocial[oa]s"
    r"|ligal[oa]s)"
)
# Un clítico SUELTO («relaciónalos») solo cuenta con los verbos inequívocos de
# memoria: «conéctalos» o «asócialas» suelen hablar de otra cosa (la
# respuesta anterior del modelo, unos cables).
_CLITICO_SUELTO = r"(?:relacional[oa]s|vinculal[oa]s|enlazal[oa]s)"
_MARCA_FUERTE = (
    r"(?:lo +que +te +(?:dije|conte|comente|platique|mencione) +(?:de|del|sobre)"
    r"|(?:el|mi|tu) +recuerdo +(?:de|del|sobre))"
)
_MARCA = rf"(?:(?:lo|eso|esto|aquello) +(?:de|del|sobre)|{_MARCA_FUERTE})"
_EN_MEMORIA = r"(?:en +tu +memoria|en +tus +recuerdos)"
_PARTICIPIO = r"(?:relacionad|conectad|vinculad|ligad|asociad)"

_MARCA_RE = re.compile(rf"{_MARCA} +")
_MARCA_FUERTE_RE = re.compile(rf"{_MARCA_FUERTE} +")
_EN_MEMORIA_INICIO = re.compile(rf"{_EN_MEMORIA} +")
_EN_MEMORIA_FIN = re.compile(rf" +{_EN_MEMORIA}$")
_ENTRE_SI_FIN = re.compile(r" +(?:entre +si|juntos|juntas)$")
_CON = re.compile(r" +con +")
_Y = re.compile(r" +y +")
# Una referencia es abierta, así que tiene que TERMINAR en algún sitio: en la
# primera coma o antes de «y» + un imperativo de lista cerrada («…con lo del
# traje y dime qué me falta»). Lo que sigue es otro contenido del mensaje.
_IMPERATIVO_TRAS_Y = re.compile(
    r" +y +(?:dime|dame|avisame|recuerdame|hazme|haz|ponme|pon|explicame|cuentame"
    r"|ayudame|busca|buscame|manda|mandame|escribe|escribeme|agenda|agendame"
    r"|guarda|anota|apunta|recomiendame|dile|llama|llamame|revisa|abre)\b"
)
# Fusionar dos recuerdos en uno NO es relacionarlos (y no existe).
_FUSION = re.compile(
    r"\b(?:en +un +solo +recuerdo|en +uno +solo|fusiona|fusionar|fusional[oa]s"
    r"|combina|combinar|combinal[oa]s)\b"
)
# Citas con comillas SIMPLES (tipográficas o rectas, sin pegarse a una
# palabra, para no confundirlas con un apóstrofo): también son texto de otro.
_CITAS_SIMPLES = re.compile(r"‘[^’\n]*’?|(?<!\w)'[^'\n]*'(?!\w)")
# Lo que sigue a la orden en la MISMA frase la anula o la atribuye a otro:
# una retractación («…, no, mejor no») o un verbo de decir («…, dice mi
# terapeuta»). Lista cerrada, sobre el texto plegado y colapsado.
_RETRACTACION = re.compile(
    r"(?:no +mejor +no|mejor +no|pero +(?:todavia +|aun +)?no|todavia +no|aun +no"
    r"|espera|olvidalo|no +olvidalo|cancela(?:lo)?|no +espera|no +no)(?: |$)|no$"
)
_ATRIBUCION = re.compile(
    r"(?:(?:eso|esto|asi) +)?(?:(?:me|nos|le|te|les) +)?"
    r"(?:dice|dijo|decia|comenta|comento|escribio|escribe|mando|manda|pidio|pide"
    r"|sugiere|sugirio|recomendo|recomienda)\b|segun\b"
)
# Coletilla de pregunta sin signos al final de una afirmación («… o no»).
_COLETILLA = re.compile(r"(?: +o +no| +o +que| +verdad| +cierto| +no +crees| +o +si| +no)$")


def _anula(resto: str) -> bool:
    """¿El resto de la frase tras la orden la retracta o la atribuye a otro?"""
    plano = _colapsar(resto)
    return bool(plano) and (
        _RETRACTACION.match(plano) is not None or _ATRIBUCION.match(plano) is not None
    )


def _fin_de_referencia(tramo: str) -> int | None:
    """Posición donde termina el texto que puede contener referencias: la
    primera coma o el primer «y» + imperativo. None si no hay ninguno."""
    cortes = [i for i in (tramo.find(","),) if i >= 0]
    imperativo = _IMPERATIVO_TRAS_Y.search(tramo)
    if imperativo is not None:
        cortes.append(imperativo.start())
    return min(cortes) if cortes else None


def _entera(cuerpo: str) -> re.Pattern[str]:
    return re.compile(rf"[ ,]*{_AP}{cuerpo}{_CI}[ ,]*")


_ORDEN = _entera(rf"(?P<pedido>{_PEDIDO}) +(?P<resto>.+?)")
_ORDEN_INTERROGATIVA = _entera(rf"(?P<pedido>{_PEDIDO_INTERROGATIVO}) +(?P<resto>.+?)")
_SIN_REFERENCIAS = (
    _entera(
        rf"{_PEDIDO} +(?:(?:estos|esos|aquellos|los|ambos|mis)(?: +dos)?|dos) +recuerdos"
        r"(?: +(?:entre +si|juntos))?"
    ),
    _entera(rf"{_CLITICO_SUELTO}(?: +(?:entre +si|juntos))?"),
    _entera(rf"{_PEDIDO} +(?:eso|esto|aquello) +(?:con|y) +(?:eso|esto|aquello)"),
)
_SIN_REFERENCIAS_INTERROGATIVA = _entera(
    rf"{_PEDIDO_INTERROGATIVO} +(?:(?:estos|esos|aquellos|los|ambos|mis)(?: +dos)?|dos) +recuerdos"
    r"(?: +(?:entre +si|juntos))?"
)
_CIERRE_ORDEN = rf"(?:[ ,]+(?P<orden>{_CLITICO}))?"
_DECLARATIVAS = (
    ("enlace.declarativa.participio", _entera(
        rf"(?P<a>{_MARCA} +.+?) +(?:esta|va|anda|queda) +{_PARTICIPIO}[oa] +(?:con|a) +(?P<b>.+?)"
        + _CIERRE_ORDEN)),
    ("enlace.declarativa.tiene_que_ver", _entera(
        rf"(?P<a>{_MARCA} +.+?) +tiene +que +ver +con +(?P<b>.+?)" + _CIERRE_ORDEN)),
    ("enlace.declarativa.estan", _entera(
        rf"(?P<a>{_MARCA} +.+?) +y +(?P<b>{_MARCA} +.+?) +(?:estan|van) +"
        rf"(?:{_PARTICIPIO}[oa]s|juntos|juntas|de +la +mano)" + _CIERRE_ORDEN)),
)
# Desvincular: verbos inequívocos o «quita/borra/elimina/deshaz la relación
# entre/de», y DOS referencias con marcador en el resto. «Separa lo del
# proyecto en tareas» o «elimina la relación de gastos» no son desvincular.
_DESV_VERBO = r"(?:desvincula|desrelaciona|desenlaza|desasocia)"
_DESV_INF = r"(?:desvincular|desrelacionar|desenlazar|desasociar)"
_DESV_RELACION = r"(?:quita|borra|elimina|deshaz) +la +relacion +(?:entre|de)"
_DESV_RELACION_INF = r"(?:quitar|borrar|eliminar|deshacer) +la +relacion +(?:entre|de)"
_DESVINCULAR = _entera(
    rf"(?:{_DESV_VERBO}|(?:{_VOL}|{_PODER}) +{_DESV_INF}|{_DESV_RELACION}"
    rf"|(?:{_VOL}|{_PODER}) +{_DESV_RELACION_INF}|ya +no +relaciones) +(?P<resto>.+?)"
)
_DESVINCULAR_INTERROGATIVA = _entera(
    rf"{_PODER} +(?:{_DESV_INF}|{_DESV_RELACION_INF}) +(?P<resto>.+?)"
)
_OTRA_REFERENCIA = re.compile(r" +(?:con|y|de|del|a) +\S")
_MENCIONA_MEMORIA = re.compile(rf"{_MARCA}|\brecuerdos?\b|\brelacion(?:es)?\b")


def _dos_referencias(resto: str) -> bool:
    """El resto de un «desvincula…» nombra DOS recuerdos: empieza con un
    marcador y sigue con otra referencia («lo del jazz de la tienda»)."""
    marca = _MARCA_RE.match(resto.lstrip(" ,"))
    if marca is None:
        return False
    return _OTRA_REFERENCIA.search(resto.lstrip(" ,")[marca.end():]) is not None

_CORTESIAS = frozenset({
    "gracias", "muchas gracias", "por favor", "porfa", "plis", "please", "oye",
    "oiga", "shoko", "oye shoko", "hola", "hola shoko", "ok", "okay", "va",
    "sale", "bueno", "listo",
})
_NEGADORES = frozenset({"no", "nunca", "jamas", "tampoco", "ni", "nada"})
_DEICTICOS = frozenset({
    "", "eso", "esto", "aquello", "esos", "estos", "aquellos", "ambos",
    "los dos", "las dos", "ellos", "ellas", "lo otro", "el otro", "la otra",
})

# Palabras funcionales: no identifican un recuerdo. Sin quitarlas, «la clase
# del martes» buscaría también todo lo que contiene «del» (el índice toma
# cualquier palabra de 3 letras o más).
_FUNCIONALES = frozenset({
    "del", "las", "los", "con", "que", "por", "para", "una", "uno", "unos",
    "unas", "mis", "tus", "sus", "nos", "les", "ese", "esa", "eso", "esos",
    "esas", "este", "esta", "esto", "estos", "estas", "aquel", "aquella",
    "aquello", "aquellos", "aquellas", "como", "cuando", "donde", "pero",
    "mas", "muy", "sobre", "entre", "hacia", "desde", "hasta", "sin", "segun",
    "tambien", "todo", "toda", "todos", "todas", "otro", "otra", "otros",
    "otras", "algo", "nada", "cual", "cuales", "quien", "mio", "mia", "mios",
    "mias", "tuyo", "tuya", "suyo", "suya", "aqui", "ahi", "alla", "recuerdo",
    "recuerdos", "cosa", "cosas", "tema", "temas", "asunto",
})
_BORDES = " .,;:!?¡¿()[]{}\"'«»-_"


def terminos_de_busqueda(referencia: str) -> str:
    """Palabras de la referencia que sí identifican un recuerdo, en su forma
    ORIGINAL (con acentos) y en orden. Vacío si no queda ninguna."""
    utiles: list[str] = []
    for token in referencia.split():
        limpio = token.strip(_BORDES)
        if len(limpio) < 3:
            continue
        if _plegar(limpio).strip() in _FUNCIONALES:
            continue
        utiles.append(limpio)
    return " ".join(utiles)


# --- Análisis de una cláusula -------------------------------------------------


@dataclass(frozen=True)
class _Hallazgo:
    tipo: TipoPeticionEnlace
    regla: str
    a: str | None = None
    b: str | None = None
    declarativa: bool = False
    extra: bool = False  # la cláusula sigue después de la segunda referencia
    fuerte: bool = False  # marcador inequívoco de memoria


def _colapsar(plegado: str) -> str:
    return " ".join(plegado.replace(",", " ").split())


# --- Frontera de preguntas y citas (compartida por las dos rutas) -------------
#
# Ni una pregunta ni una cita autorizan nada: ni confirmar o rechazar una
# propuesta de enlace (M2-D1) ni elegir en una aclaración (M2-D2). Las dos
# rutas plegan el texto para casar su vocabulario, y el plegado DESTRUYE la
# puntuación, así que la comprobación se hace antes, sobre el texto original.
# Vivía duplicada: la confirmación miraba un conjunto fijo («¿», «?» y unas
# comillas) y la elección miraba categorías Unicode. Resultado: «sí？» y
# «´sí´» activaban el enlace, y «｢la segunda｣» elegía. Aquí hay UNA sola
# comprobación, pura y sin estado, que consumen las dos.
#
# FAMILIAS CUBIERTAS, declaradas (no es cobertura universal de Unicode):
#   1. interrogación: «?» y «¿», y todo carácter cuya forma NFKC se reduce a
#      ellos (por ejemplo «？» U+FF1F o «⁇» U+2047);
#   2. comillas por categoría Unicode `Pi` (inicial) y `Pf` (final): «», ‹›,
#      “”, ‘’, „, ‚, ‟, ‛, 〝, 〞…;
#   3. un conjunto cerrado que no lleva esas categorías: `"`, `'`, la tilde
#      invertida y el acento agudo sueltos, 〟, y sus formas NFKC;
#   4. las comillas de ESQUINA 「」, 『』 y ｢｣: son `Ps`/`Pe`, no `Pi`/`Pf`, y
#      NFKC no las convierte en comillas ASCII (｢ solo se normaliza a 「), así
#      que ninguna de las dos reglas anteriores las alcanzaba. Por eso el
#      conjunto lista las DOS anchuras y la regla 1 no las necesita.
#
# Los paréntesis y los corchetes ordinarios NO se tratan como cita: convertir
# toda la puntuación de apertura y cierre en comillas cambiaría la conducta de
# mensajes legítimos. Un signo SIN PAREJA tampoco autoriza nada: basta con que
# aparezca uno. La normalización se aplica carácter a carácter y solo para
# RECONOCER el signo; nunca se reinterpreta ni se borra el mensaje antes de
# decidir si es una pregunta o una cita.

_SIGNOS_CITA = frozenset("?¿`´„‚‟‛〝〞〟«»‹›“”‘’\"'")
_SIGNOS_NORMALIZADOS = frozenset({"?", "¿", '"', "'", "`"})
_SIGNOS_ESQUINA = frozenset("「」『』｢｣")


def es_signo_de_pregunta_o_cita(ch: str) -> bool:
    """¿Este carácter es interrogación o comilla, según las familias
    declaradas arriba? Puro: no depende de nada más que del carácter."""
    if ch in _SIGNOS_CITA or ch in _SIGNOS_ESQUINA:
        return True
    if unicodedata.category(ch) in ("Pi", "Pf"):
        return True
    nfkc = unicodedata.normalize("NFKC", ch)
    if not nfkc:  # un carácter que NFKC elimina no es un signo
        return False
    return set(nfkc) <= _SIGNOS_NORMALIZADOS


def contiene_pregunta_o_cita(texto: str) -> bool:
    """¿El mensaje lleva alguna interrogación o comilla? Se llama con el texto
    ORIGINAL, antes de plegar. Una sola aparición basta: un signo sin pareja
    tampoco autoriza a confirmar, rechazar ni elegir."""
    return any(es_signo_de_pregunta_o_cita(ch) for ch in texto)


def _referencia(original: str, plegado: str) -> str | None:
    """Recorta el marcador y los complementos de cierre; devuelve el texto
    ORIGINAL de la referencia, o None si no queda contenido que la
    identifique («eso», «estos», vacío)."""
    inicio, fin = 0, len(plegado)
    while inicio < fin and plegado[inicio] in " ,":
        inicio += 1
    while fin > inicio and plegado[fin - 1] in " ,":
        fin -= 1
    marca = _MARCA_RE.match(plegado, inicio, fin)
    if marca is not None:
        inicio = marca.end()
    for patron in (_EN_MEMORIA_FIN, _ENTRE_SI_FIN):
        cola = patron.search(plegado[inicio:fin])
        if cola is not None:
            fin = inicio + cola.start()
    if _colapsar(plegado[inicio:fin]) in _DEICTICOS:
        return None
    return sanitize_reminder_subject(original[inicio:fin])


def _con_marca(plegado: str) -> bool:
    return _MARCA_RE.match(plegado.lstrip(" ,")) is not None


def _con_marca_fuerte(plegado: str) -> bool:
    return _MARCA_FUERTE_RE.match(plegado.lstrip(" ,")) is not None


def _partir(resto: str) -> tuple[str, int, int] | None:
    """Dónde termina A: ('con' | 'y' | 'ambiguo', inicio, fin) del separador,
    o None si no hay separador. Nunca se elige un corte entre varios."""
    cortes = list(_CON.finditer(resto))
    if len(cortes) == 1:
        return "con", cortes[0].start(), cortes[0].end()
    if len(cortes) > 1:
        marcados = [c for c in cortes if _con_marca(resto[c.end():])]
        if len(marcados) == 1:
            return "con", marcados[0].start(), marcados[0].end()
        return "ambiguo", 0, 0
    ys = [
        y for y in _Y.finditer(resto)
        if _con_marca(resto[:y.start()]) and _con_marca(resto[y.end():])
    ]
    if len(ys) == 1:
        return "y", ys[0].start(), ys[0].end()
    return None


def _analizar_orden(original: str, plegado: str, m: re.Match[str]) -> _Hallazgo | None:
    ini, fin = m.span("resto")
    en_memoria = False
    delante = _EN_MEMORIA_INICIO.match(plegado[ini:fin])
    if delante is not None:
        en_memoria, ini = True, ini + delante.end()
    extra = False
    termina = _fin_de_referencia(plegado[ini:fin])
    if termina is not None:
        sobrante = plegado[ini + termina:fin].strip(" ,")
        if _anula(sobrante):
            return None  # «…, no, mejor no» / «…, dice mi terapeuta»
        extra = bool(sobrante)
        fin = ini + termina
    detras = _EN_MEMORIA_FIN.search(plegado[ini:fin])
    if detras is not None:
        en_memoria, fin = True, ini + detras.start()
    resto = plegado[ini:fin]
    corte = _partir(resto)
    if corte is None:
        return None
    clase, sep_ini, sep_fin = corte
    if clase == "ambiguo":
        if en_memoria or _MENCIONA_MEMORIA.search(resto):
            return _Hallazgo(TipoPeticionEnlace.CORTE_AMBIGUO, "enlace.corte_ambiguo", extra=extra)
        return None
    a_plano, b_plano = resto[:sep_ini], resto[sep_fin:]
    if not (en_memoria or _con_marca(a_plano) or _con_marca(b_plano)):
        return None
    fuerte = en_memoria or _con_marca_fuerte(a_plano) or _con_marca_fuerte(b_plano)
    a = _referencia(original[ini:ini + sep_ini], a_plano)
    b = _referencia(original[ini + sep_fin:fin], b_plano)
    if a is None or b is None:
        return _Hallazgo(TipoPeticionEnlace.SIN_REFERENCIAS, "enlace.sin_referencias.deictico", extra=extra)
    return _Hallazgo(
        TipoPeticionEnlace.RELACIONAR, f"enlace.orden.{clase}", a, b, extra=extra, fuerte=fuerte
    )


def _analizar(clausula: str, interrogativa: bool) -> _Hallazgo | None:
    if len(clausula) > MAX_CLAUSE_CHARS:
        return None
    plegado = _plegar(clausula)
    if _FUSION.search(plegado):
        return None
    desvincular = (_DESVINCULAR_INTERROGATIVA if interrogativa else _DESVINCULAR).fullmatch(plegado)
    if desvincular is not None:
        if _dos_referencias(desvincular.group("resto")):
            return _Hallazgo(TipoPeticionEnlace.DESVINCULAR, "enlace.desvincular")
        return None
    sin_ref = (_SIN_REFERENCIAS_INTERROGATIVA,) if interrogativa else _SIN_REFERENCIAS
    if any(p.fullmatch(plegado) for p in sin_ref):
        return _Hallazgo(TipoPeticionEnlace.SIN_REFERENCIAS, "enlace.sin_referencias")
    orden = (_ORDEN_INTERROGATIVA if interrogativa else _ORDEN).fullmatch(plegado)
    if orden is not None:
        hallazgo = _analizar_orden(clausula, plegado, orden)
        if hallazgo is not None:
            return hallazgo
    if interrogativa:
        return None  # una pregunta sobre una relación no es una orden
    for regla, patron in _DECLARATIVAS:
        m = patron.fullmatch(plegado)
        if m is None:
            continue
        a_plano = plegado[m.start("a"):m.end("a")]
        if a_plano.split() and a_plano.split()[-1] in _NEGADORES:
            return None  # «lo de X no tiene que ver con Y»
        if "," in a_plano:
            return None  # un inciso en A: no es una afirmación limpia
        declarativa = m.group("orden") is None
        b_ini, b_fin = m.span("b")
        extra = False
        termina = _fin_de_referencia(plegado[b_ini:b_fin])
        if termina is not None:
            sobrante = plegado[b_ini + termina:b_fin].strip(" ,")
            if _anula(sobrante):
                return None
            extra = bool(sobrante)
            b_fin = b_ini + termina
        if declarativa and _COLETILLA.search(plegado[b_ini:b_fin].rstrip(" ,")):
            return None  # «lo de X tiene que ver con Y o no»: es una pregunta
        b_plano = plegado[b_ini:b_fin]
        fuerte = _con_marca_fuerte(a_plano) or _con_marca_fuerte(b_plano)
        a = _referencia(clausula[m.start("a"):m.end("a")], a_plano)
        b = _referencia(clausula[b_ini:b_fin], b_plano)
        if a is None or b is None:
            return _Hallazgo(
                TipoPeticionEnlace.SIN_REFERENCIAS, "enlace.sin_referencias.deictico",
                declarativa=declarativa, extra=extra,
            )
        return _Hallazgo(
            TipoPeticionEnlace.RELACIONAR, regla, a, b, declarativa=declarativa, extra=extra,
            fuerte=fuerte,
        )
    return None


def detectar_enlace(texto: str) -> PeticionDeEnlace | None:
    """La petición de enlace del mensaje del usuario, o None si no la hay."""
    limpio = _EST_CITAS.sub(" . ", unicodedata.normalize("NFC", texto or ""))
    limpio = _CITAS_SIMPLES.sub(" . ", limpio)
    sustantivas: list[str] = []  # cláusulas con contenido, plegadas y colapsadas
    hallazgos: list[tuple[int, _Hallazgo]] = []  # (posición en `sustantivas`, hallazgo)
    for clausula, interrogativa, referida in _clausulas(limpio):
        plano = _colapsar(_plegar(clausula))
        if not plano or plano in _CORTESIAS:
            continue
        sustantivas.append(plano)
        if referida:
            continue  # texto pegado o discurso referido: nunca es una orden
        hallazgo = _analizar(clausula, interrogativa)
        if hallazgo is not None:
            hallazgos.append((len(sustantivas) - 1, hallazgo))
    ordenes = [(i, h) for i, h in hallazgos if not h.declarativa]
    declarativas = [h for _, h in hallazgos if h.declarativa]
    if not ordenes:
        # Solo afirmaciones: cuentan si hay UNA y es lo único que dice el
        # mensaje; varias afirmaciones o una dentro de una narración son
        # conversación, no una orden.
        if len(declarativas) == 1 and len(sustantivas) == 1 and not declarativas[0].extra:
            unica = declarativas[0]
            return PeticionDeEnlace(
                unica.tipo, unica.regla, unica.a, unica.b, declarativa=True,
                marcador_fuerte=unica.fuerte,
            )
        return None
    # Una orden seguida de una retractación en la cláusula siguiente
    # («Relaciona lo de X con Y. No, mejor no.») no es una orden.
    for i, _ in ordenes:
        if i + 1 < len(sustantivas) and _anula(sustantivas[i + 1]):
            return None
    # Con órdenes, cualquier afirmación del mensaje es narración: otro
    # contenido, no otra orden.
    otras = len(sustantivas) > len(ordenes) or any(h.extra for _, h in ordenes)
    if len(ordenes) > 1:
        return PeticionDeEnlace(TipoPeticionEnlace.VARIAS, "enlace.varias", otras_clausulas=otras)
    unica = ordenes[0][1]
    return replace(
        PeticionDeEnlace(unica.tipo, unica.regla, unica.a, unica.b, marcador_fuerte=unica.fuerte),
        otras_clausulas=otras,
    )


# --- Respuesta a una propuesta de enlace (correctivo A, revisión de Pixel) ---
#
# Con una propuesta pendiente, solo un «sí» COMPLETO e inequívoco la activa y
# solo un «no» completo la descarta. La ruta miraba la primera de una o dos
# palabras normalizadas, así que «sí, no», «sí cancela», «sí mañana», «¿sí?» y
# «“sí”» activaban el enlace. Aquí se clasifica el MENSAJE ENTERO con una
# gramática cerrada, mirando la interrogación y las comillas ANTES de plegar
# el texto (el plegado las destruye). Lo que no es un sí ni un no inequívocos
# no autoriza nada: se pide aclaración. Solo para la ruta de enlaces; el
# léxico compartido de recuerdos y recordatorios no cambia.


class RespuestaAPropuesta(str, enum.Enum):
    CONFIRMAR = "confirmar"
    RECHAZAR = "rechazar"
    ACLARAR = "aclarar"  # parece una respuesta, pero no es un sí ni un no inequívocos
    OTRA = "otra"  # no responde a la propuesta (otro tema)


_R_SI = (
    r"(?:claro +que +si|por +supuesto|de +acuerdo|si|yes|claro|dale|ok|okay|va|sale"
    r"|adelante|confirmo|confirma|confirmalo|hazlo|relacionalos|vinculalos|enlazalos)"
)
_R_NO = (
    r"(?:no +los +relaciones|no +lo +hagas|mejor +no|no|cancela|cancelalo|olvidalo"
    r"|descartalo|nada)"
)
_R_CORTESIA = r"(?:muchas +gracias|gracias|por +favor|porfa|porfis|plis|shoko)"
_R_CONFIRMAR = re.compile(rf"(?:{_R_CORTESIA} +)?{_R_SI}(?: +{_R_SI})*(?: +{_R_CORTESIA})*")
_R_RECHAZAR = re.compile(rf"(?:{_R_CORTESIA} +)?{_R_NO}(?: +{_R_NO})*(?: +{_R_CORTESIA})*")
# Antes de plegar: una pregunta («¿sí?», «sí？») o una cita («“sí”», «'sí'»,
# «｢sí｣») no es una respuesta. Se mira sobre el texto original con la
# comprobación COMPARTIDA con la elección de M2-D2.
# ¿Contiene algún lexema de sí o de no? Distingue «pedir aclaración» (parecía
# una respuesta) de «otro texto» (otro tema); los dos vuelven a mostrar.
_R_LEXEMA = re.compile(rf"(?<![a-z0-9])(?:{_R_SI}|{_R_NO})(?![a-z0-9])")


def clasificar_respuesta(texto: str) -> RespuestaAPropuesta:
    """Clasificación CERRADA del mensaje completo del usuario ante una propuesta de
    enlace pendiente. CONFIRMAR y RECHAZAR solo con un mensaje que, entero,
    sea un sí o un no (más cortesías); cualquier otra cosa, ACLARAR u OTRA."""
    original = unicodedata.normalize("NFC", texto or "").strip()
    plano = _colapsar(_plegar(original))
    if not plano:
        return RespuestaAPropuesta.OTRA
    inequivoca = not contiene_pregunta_o_cita(original)
    if inequivoca and _R_CONFIRMAR.fullmatch(plano):
        return RespuestaAPropuesta.CONFIRMAR
    if inequivoca and _R_RECHAZAR.fullmatch(plano):
        return RespuestaAPropuesta.RECHAZAR
    if _R_LEXEMA.search(plano):
        return RespuestaAPropuesta.ACLARAR
    return RespuestaAPropuesta.OTRA


# --- Elección en una aclaración de enlace (M2-D2) ------------------------------
#
# Con una aclaración pendiente (varios candidatos para un lado de una orden de
# relacionar), el usuario puede responder «la segunda» o «la de guitarra». Esta es la
# PRIMERA de dos operaciones separadas: interpretar, con una gramática cerrada
# sobre el mensaje ENTERO, si hay una elección explícita y de qué clase. La
# segunda (extraer términos de una referencia ya aceptada) es
# `terminos_de_busqueda`, sin cambios, y nunca demuestra la primera: quitaría
# «no» y «sin» de «no guitarra» o «sin guitarra» y dejaría «guitarra».
# Tabla vinculante: ASUNA_MEMORIA_M2D_001/informes/GRAMATICA_ELECCION_M2D2.md.


class TipoEleccion(str, enum.Enum):
    ORDINAL = "ordinal"  # posición dentro de 1..n
    FUERA_DE_RANGO = "fuera_de_rango"  # ordinal explícito fuera de 1..n
    PALABRA = "palabra"  # referencia aceptada: se busca SOLO entre los mostrados
    CANCELAR = "cancelar"
    CONFIRMAR = "confirmar"  # prematuro: todavía no hay propuesta
    DELEGAR = "delegar"  # «las dos», «tú elige»: nunca se elige por el usuario
    AMBIGUA = "ambigua"  # parece una elección, pero no es inequívoca
    OTRA = "otra"  # otro tema


@dataclass(frozen=True)
class Eleccion:
    tipo: TipoEleccion
    posicion: int | None = None  # ORDINAL / FUERA_DE_RANGO, desde 1
    referencia: str | None = None  # PALABRA: texto ORIGINAL aceptado, sin prefijo

    def __repr__(self) -> str:  # sin la referencia: es texto del usuario
        return f"Eleccion(tipo={self.tipo.value}, posicion={self.posicion!r})"

    def __str__(self) -> str:
        return self.__repr__()


# Vocabulario cerrado, en forma plegada.
_ORDINALES = {
    "uno": 1, "dos": 2, "tres": 3, "cuatro": 4, "cinco": 5,
    "primer": 1, "primero": 1, "primera": 1, "segundo": 2, "segunda": 2,
    "tercer": 3, "tercero": 3, "tercera": 3, "cuarto": 4, "cuarta": 4,
    "quinto": 5, "quinta": 5, "sexto": 6, "sexta": 6, "septimo": 7, "septima": 7,
    "octavo": 8, "octava": 8, "noveno": 9, "novena": 9, "decimo": 10, "decima": 10,
}
_E_NEGADORES = frozenset({
    "no", "sin", "ni", "nunca", "jamas", "tampoco", "excepto", "salvo", "menos", "nada",
    "nop", "nope", "nel", "nah", "negativo",
})
_E_ALTERNATIVAS = frozenset({"o", "u", "y", "e", "ni"})
_E_POSICION = frozenset({
    "otra", "otro", "otras", "otros", "arriba", "abajo", "antes", "despues", "anterior",
    "siguiente", "penultima", "penultimo", "antepenultima", "antepenultimo", "esa", "ese",
    "esas", "esos", "esta", "este", "aquella", "aquel", "misma", "mismo",
})
_E_DELEGACION = frozenset({
    "ambas", "ambos", "cualquiera", "elige", "eligela", "eligelo", "escoge", "escogela",
    "escogelo", "sorprendeme",
})
# Una palabra aislada que no nombra un recuerdo: saludo, relleno, instrucción
# o cortesía. Se clasifica ANTES de buscar (correctivo de la revisión: la
# lista quedaba corta y «bien», «basta» o «déjalo» se buscaban como
# referencia). Una instrucción de cancelar que no está en el léxico de siempre
# («déjalo», «anula», «cancelar») no cancela: no cambia nada.
_E_NO_REFERENCIA = frozenset({
    "hola", "buenas", "buenos", "hey", "saludos", "adios", "chao", "bye", "hello",
    "vale", "bueno", "listo", "perfecto", "genial", "excelente", "entendido", "okey",
    "espera", "esperate", "alto", "detente", "sigue", "continua", "repite", "repitelo",
    "ayuda", "ayudame", "explicame", "opciones", "lista", "quizas", "quiza", "depende",
    "momento", "ahora", "luego", "cual", "cuales", "gracias", "porfa", "porfis",
    "plis", "shoko", "oye", "oiga",
    # Instrucciones, rellenos y respuestas de una palabra.
    "bien", "igual", "creo", "exacto", "correcto", "cierto", "obvio", "seguro",
    "basta", "stop", "para", "cancelar", "anula", "anular", "anulalo", "dejalo", "deja",
    "omite", "omitelo", "salta", "ignora", "ignoralo", "olvida", "borra", "borralo",
    "vuelve", "regresa", "atras", "selecciona", "muestra", "muestrame", "ensename",
    "mmm", "hmm", "ehh", "ahh", "jaja", "jajaja", "jeje", "este", "pues", "entonces",
    "que", "como", "donde", "cuando", "porque",
})
_E_MAX_PALABRAS = 6
_E_MIN_LETRAS = 3  # el índice de términos toma palabras de 3 letras o más

_E_CORT = r"(?:muchas +gracias|gracias|por +favor|porfa|porfis|plis|shoko)"
_E_INICIO = rf"[ ,]*(?:{_E_CORT}[ ,]+)*"
_E_FIN = rf"(?:[ ,]+{_E_CORT})*[ ,]*"
_E_ARRANQUE = r"(?:pues|mejor|entonces|quiero|prefiero|elijo|escojo|es)"
_E_ORD = (
    r"(?P<ord>\d{1,2}[ao]?|uno|dos|tres|cuatro|cinco|primer[oa]?|segund[oa]|tercer[oa]?"
    r"|cuart[oa]|quint[oa]|sext[oa]|septim[oa]|octav[oa]|noven[oa]|decim[oa]|ultim[oa])"
)
_E_ORDINAL = re.compile(
    rf"{_E_INICIO}(?:{_E_ARRANQUE} +)?(?:(?P<art>la|el|lo) +)?(?:(?:numero|opcion) +)?"
    rf"{_E_ORD}{_E_FIN}"
)
_E_PREFIJO = (
    r"(?:(?:la|el|lo) +(?:de|del)"
    r"|(?:la|el|lo) +que +(?:dice|menciona|lleva|tiene|habla +(?:de|del|sobre)))"
)
_E_PALABRA_PREFIJO = re.compile(
    rf"{_E_INICIO}(?:{_E_ARRANQUE} +)?{_E_PREFIJO} +(?P<ref>[^,]*?[a-z0-9][^,]*?){_E_FIN}"
)
_E_PALABRA_SOLA = re.compile(rf"{_E_INICIO}(?P<ref>[a-z]+){_E_FIN}")
_E_PREFIJO_INTERNO = re.compile(r" (?:la|el|lo) +(?:de|del|que) ")
_E_DELEGAR = re.compile(
    rf"{_E_INICIO}(?:las +dos|los +dos|ambas|ambos|todas|todos"
    r"|cualquiera(?: +de +(?:las|los) +dos)?|(?:la|el|lo) +que +(?:sea|quieras|prefieras)"
    r"|(?:me +)?da +igual|como +sea|como +quieras"
    r"|(?:tu|usted) +(?:elige|escoge|decide|eliges|escoges|decides)"
    r"|(?:elige|escoge|decide|eliges|escoges|decides) +(?:tu|usted)"
    r"|elige(?:la|lo)?|escoge(?:la|lo)?|decide|sorprendeme)"
    rf"{_E_FIN}"
)
_E_NINGUNA = re.compile(
    rf"(?:{_R_CORTESIA} +)?(?:no +)?(?:ninguna|ninguno)"
    rf"(?: +de +(?:las|los|esas|esos|estas|estos) +(?:dos|opciones))?(?: +{_R_CORTESIA})*"
)
_E_REPARACION = re.compile(r" *no *, *(?P<resto>.+)")
# «no, gracias, la segunda» contiene entera la cancelación «no, gracias»: no es
# una reparación. Tras «no,» el resto no puede empezar por una cortesía.
_E_CORTESIA_INICIAL = re.compile(rf"[ ,]*{_E_CORT}(?![a-z])")
_E_INICIO_PREFIJO = re.compile(r"(?:la|el|lo) (?:de|del|que) ")


def _es_ordinal(token: str) -> bool:
    return (
        token in _ORDINALES or token.startswith("ultim")
        or re.fullmatch(r"\d+[ao]?", token) is not None
    )


def _posicion(token: str, n: int) -> int:
    if token.startswith("ultim"):
        return n
    cifras = re.match(r"\d+", token)
    return int(cifras.group()) if cifras is not None else _ORDINALES[token]


def _referencia_aceptada(original: str, plegado: str, m: re.Match[str]) -> Eleccion:
    """Una referencia con prefijo explícito se ACEPTA solo si sus palabras
    nombran un recuerdo y nada más: sin negadores, alternativas, cifras,
    ordinales, posiciones ni un segundo prefijo."""
    ini, fin = m.span("ref")
    tokens = plegado[ini:fin].split()
    ambigua = Eleccion(TipoEleccion.AMBIGUA)
    if not tokens or len(tokens) > _E_MAX_PALABRAS:
        return ambigua
    for token in tokens:
        if (token in _E_NEGADORES or token in _E_ALTERNATIVAS or _es_ordinal(token)
                or token in _E_POSICION or any(ch.isdigit() for ch in token)):
            return ambigua
    if _E_PREFIJO_INTERNO.search(f" {' '.join(tokens)} "):
        return ambigua
    contenido = [
        t for t in tokens
        if len(t) >= _E_MIN_LETRAS and t not in _FUNCIONALES and t not in _E_NO_REFERENCIA
    ]
    if not contenido:
        return ambigua
    return Eleccion(TipoEleccion.PALABRA, referencia=original[ini:fin].strip(" ,"))


def _palabra_sola(original: str, plegado: str, m: re.Match[str]) -> Eleccion:
    ini, fin = m.span("ref")
    token = plegado[ini:fin]
    if len(token) < _E_MIN_LETRAS:
        return Eleccion(TipoEleccion.OTRA)
    if token in _E_NEGADORES or _es_ordinal(token) or token in _E_POSICION:
        return Eleccion(TipoEleccion.AMBIGUA)
    if token in _FUNCIONALES or token in _E_NO_REFERENCIA:
        return Eleccion(TipoEleccion.OTRA)
    return Eleccion(TipoEleccion.PALABRA, referencia=original[ini:fin])


def _eleccion_explicita(
    original: str, plegado: str, n: int, *, reparacion: bool
) -> Eleccion | None:
    """ORDINAL o PALABRA (o AMBIGUA/OTRA si la forma encaja pero no es
    aceptable). Tras «no,» solo cuentan un ordinal CON artículo y una
    referencia con prefijo explícito."""
    m = _E_ORDINAL.fullmatch(plegado)
    if m is not None:
        if reparacion and m.group("art") is None:
            return Eleccion(TipoEleccion.AMBIGUA)
        k = _posicion(m.group("ord"), n)
        tipo = TipoEleccion.ORDINAL if 1 <= k <= n else TipoEleccion.FUERA_DE_RANGO
        return Eleccion(tipo, posicion=k)
    m = _E_PALABRA_PREFIJO.fullmatch(plegado)
    if m is not None:
        return _referencia_aceptada(original, plegado, m)
    if reparacion:
        return Eleccion(TipoEleccion.AMBIGUA)
    m = _E_PALABRA_SOLA.fullmatch(plegado)
    if m is not None:
        return _palabra_sola(original, plegado, m)
    return None


def _senales_de_eleccion(plano: str) -> bool:
    """¿El texto parece una respuesta a la lista aunque no sea inequívoco?
    Distingue AMBIGUA de OTRA; las dos dejan la aclaración intacta."""
    tokens = plano.split()
    if any(ch.isdigit() for ch in plano):
        return True
    if any(
        _es_ordinal(t) or t in _E_POSICION or t in _E_NEGADORES or t in _E_DELEGACION
        for t in tokens
    ):
        return True
    return (
        _R_LEXEMA.search(plano) is not None
        or _E_INICIO_PREFIJO.match(f"{plano} ") is not None
    )


def _interpretar(original: str, n: int) -> Eleccion:
    plegado = _plegar(original)  # misma longitud: la referencia se recorta del original
    plano = _colapsar(plegado)
    if not plano:
        return Eleccion(TipoEleccion.OTRA)
    if _R_RECHAZAR.fullmatch(plano) or _E_NINGUNA.fullmatch(plano):
        return Eleccion(TipoEleccion.CANCELAR)
    if _R_CONFIRMAR.fullmatch(plano):
        return Eleccion(TipoEleccion.CONFIRMAR)
    if _E_DELEGAR.fullmatch(plegado):
        return Eleccion(TipoEleccion.DELEGAR)
    # La coma de la reparación se comprueba en el texto plegado, que la
    # conserva (el colapsado la quitaría): «no, la segunda» ≠ «no la segunda».
    reparacion = _E_REPARACION.fullmatch(plegado)
    if reparacion is not None:
        ini = reparacion.start("resto")
        if _E_CORTESIA_INICIAL.match(plegado[ini:]):
            return Eleccion(TipoEleccion.AMBIGUA)
        explicita = _eleccion_explicita(original[ini:], plegado[ini:], n, reparacion=True)
        return explicita if explicita is not None else Eleccion(TipoEleccion.AMBIGUA)
    explicita = _eleccion_explicita(original, plegado, n, reparacion=False)
    if explicita is not None:
        return explicita
    return Eleccion(TipoEleccion.AMBIGUA if _senales_de_eleccion(plano) else TipoEleccion.OTRA)


def interpretar_eleccion(texto: str, n: int) -> Eleccion:
    """Clasificación CERRADA del mensaje completo del usuario ante una lista de `n`
    candidatos. No toca estado ni extrae términos: solo dice si hay una
    elección explícita. Una pregunta o una cita nunca eligen, cancelan ni
    confirman; se miran en el texto ORIGINAL, antes de plegar, con la misma
    comprobación compartida que la confirmación de una propuesta."""
    original = unicodedata.normalize("NFC", texto or "")
    if not original.strip():
        return Eleccion(TipoEleccion.OTRA)
    if contiene_pregunta_o_cita(original):
        sin_signos = "".join(" " if es_signo_de_pregunta_o_cita(ch) else ch for ch in original)
        interna = _interpretar(sin_signos, n)
        tipo = TipoEleccion.OTRA if interna.tipo is TipoEleccion.OTRA else TipoEleccion.AMBIGUA
        return Eleccion(tipo)
    return _interpretar(original, n)
