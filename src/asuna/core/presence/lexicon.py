"""Léxico CERRADO de señales de presencia (C11.2, contrato v1.2+addendum).

Traduce el turno de MAX —y solo el turno del usuario— a una `PresenceSignal` o a
`None`. Jamás recibe salida del proveedor, recuerdos, historial, estado
técnico ni scheduler: quien lo cablee (C11.5) es responsable de pasarle
únicamente el texto del usuario.

Reglas de este módulo:
- Puro: sin logs, sin I/O, sin reloj, sin estado global mutable. Las tablas
  son constantes selladas (`MappingProxyType`/tuplas) al estilo de las
  señales del clasificador de memoria: patrones CONTROLADOS por el sistema,
  no contenido personal.
- No devuelve ni almacena texto, fragmentos, matches ni razones: solo el
  enum o `None`. Ninguna excepción transporta contenido (no lanza).
- Regla maestra (v1.2 Anexo C + addendum §4): ANTE DUDA, SIN SEÑAL — texto
  no-str, vacío, ambiguo, con comillas desbalanceadas, con atribución a
  terceros o con conflicto entre familias → `None`.
- El léxico NO interpreta salud, diagnóstico, dependencia ni emociones
  abiertas: reconoce marcadores explícitos y nada más.
- `ACCION_CONFIRMADA` es INALCANZABLE desde texto por diseño (v1.2 §3.1):
  esa señal solo puede producirla la evidencia tipada del núcleo; si el
  léxico la emitiera, cualquier frase podría fingir una acción confirmada.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping
from types import MappingProxyType

from asuna.core.presence.models import PresenceSignal

# --- Plegado (solo para detectar; nunca se almacena) -------------------------

_SALTOS = re.compile(r"[^\S\r\n]*[\r\n]+[^\S\r\n]*")
_HORIZONTAL = re.compile(r"[^\S\r\n]+")


def _plegar(texto: str) -> str:
    """Minúsculas sin acentos, apóstrofos normalizados, espacios colapsados.

    Conserva la puntuación Y los saltos de línea: la estructura de cláusulas
    se decide después y el salto de línea es una frontera DURA de oración
    (auditoría C11.2). Colapsar `\\s+` los borraba antes de segmentar."""
    texto = texto.replace("’", "'").replace("‘", "'")
    nfkd = unicodedata.normalize("NFKD", texto)
    sin_marcas = "".join(ch for ch in nfkd if not unicodedata.combining(ch))
    plegado = _SALTOS.sub("\n", sin_marcas.casefold())
    return _HORIZONTAL.sub(" ", plegado).strip()


# --- Comillas: contenido fuera, ESTRUCTURA dentro ---------------------------

_APERTURAS = {"«": "»", "“": "”"}  # « » y “ ”
_CIERRES = {"»", "”"}

# Cada cita cerrada deja este centinela EN SU LUGAR (auditoría C11.2). El
# contenido citado desaparece —jamás genera señal ni deja escapar su
# puntuación interna— pero la cita sigue ocupando su posición: los
# separadores que la rodean no se funden y un punto EXTERIOR a la cita
# conserva su valor de cierre de oración. Borrarla del todo fabricaba una
# ambigüedad que el texto original no tenía.
_CITA = "\uE000"  # área de uso privado: jamás en texto real


def _es_frontera(texto: str, indice: int, *, apertura: bool) -> bool:
    """Una comilla simple/curva solo cuenta como comilla en FRONTERA de
    palabra; entre letras es apóstrofo (let's, it's)."""
    vecino = indice - 1 if apertura else indice + 1
    if vecino < 0 or vecino >= len(texto):
        return True
    return not (texto[vecino].isalnum() or texto[vecino] == "_")


def _sin_citas(texto: str) -> str | None:
    """Sustituye por `_CITA` los tramos entre comillas rectas ("),
    tipográficas (“ ”), angulares (« ») y simples de frontera (' y curvas).
    Anidamiento razonable con pila; desbalanceo o cierre huérfano → None
    (ambiguo). El centinela preserva la POSICIÓN de la cita sin dejar salir
    ni una letra ni un signo de su interior."""
    texto = texto.replace(_CITA, "")  # el centinela jamás viene de fuera
    pila: list[str] = []
    fuera: list[str] = []

    def _cerrada() -> None:
        if not pila:  # se cerró la cita de PRIMER nivel: marca su lugar
            fuera.append(_CITA)

    for i, ch in enumerate(texto):
        if ch in _APERTURAS:
            pila.append(_APERTURAS[ch])
            continue
        if ch in _CIERRES:
            if pila and pila[-1] == ch:
                pila.pop()
                _cerrada()
                continue
            return None  # cierre sin apertura
        if ch == '"':
            if pila and pila[-1] == '"':
                pila.pop()
                _cerrada()
            else:
                pila.append('"')
            continue
        if ch in ("'", "‘", "’"):
            cierra = bool(pila) and pila[-1] == "'"
            if cierra and _es_frontera(texto, i, apertura=False):
                pila.pop()
                _cerrada()
                continue
            if not cierra and _es_frontera(texto, i, apertura=True):
                if ch == "’":
                    return None  # ’ de frontera sin ‘ abierta: ambiguo
                pila.append("'")
                continue
            # apóstrofo intra-palabra: es texto
        if not pila:
            fuera.append(ch)
    if pila:
        return None  # comillas desbalanceadas
    return "".join(fuera)


# --- Cláusulas, tipo de frontera y atribución a terceros ---------------------

# Clases de frontera. El TIPO de separador importa (auditoría C11.2): tras
# una atribución, `:` o `,` CONTINÚAN el discurso ajeno, mientras que `.`,
# `!`, `?` o un salto de línea abren una oración independiente que vuelve a
# evaluarse. Segmentar perdiendo el separador descartaba lo propio.
_INICIO = "inicio"
_DURA = "dura"
_CONTINUA = "continua"
_AMBIGUA = "ambigua"
# `¿` y `¡` ABREN una cláusula; jamás cierran una oración (auditoría
# C11.2): «Mi jefe dijo ¡estoy harto!» es discurso ajeno de principio a fin.
_APERTURA = "apertura"

# Alternativas mutuamente excluyentes y CAPTURADAS: `re.split` devuelve
# texto, separador, texto… conservando el tipo. Sin NLP ni probabilidades.
_SEPARADORES = re.compile(
    r"(\n|[.!?]+|[¿¡]+|[:,]+|[;()\[\]{}]+|\s(?:y|pero|aunque)\s)"
)

_ATRIBUCION = re.compile(
    r"(?<!\w)(?:dijo|dijeron|dice|dicen|decia|decian|conto|contaron|"
    r"comento|comentaron|escribio|escribieron|segun|said|says|saying|"
    r"told|wrote)(?!\w)"
)


def _clase_de_separador(separador: str) -> str:
    if any(caracter.isalpha() for caracter in separador):
        return _AMBIGUA  # « y / pero / aunque »: no deciden de quién es
    if separador[0] in "¿¡":
        return _APERTURA
    if "\n" in separador or separador[0] in ".!?":
        return _DURA
    if separador[0] in ":,":
        return _CONTINUA
    return _AMBIGUA  # ; ( ) [ ] { }


def _clase_de_frontera(separadores: list[str]) -> str:
    clases = {_clase_de_separador(sep) for sep in separadores}
    # Las aperturas son TRANSPARENTES: acompañan a la cláusula siguiente y no
    # aportan cierre. «. ¡» cierra por el punto; un «¡» solo no cierra nada.
    clases.discard(_APERTURA)
    if not clases:
        return _CONTINUA  # solo aperturas: la oración no ha terminado
    if len(clases) == 1:
        return clases.pop()
    return _AMBIGUA  # puntuación MEZCLADA («:\n», «.,»): construcción ambigua


def _segmentos(plegado: str) -> list[tuple[str, str]]:
    """`[(frontera_previa, cláusula)]`, conservando el tipo de separador.
    Los separadores contiguos se acumulan en una sola frontera."""
    piezas = _SEPARADORES.split(plegado)
    segmentos: list[tuple[str, str]] = []
    acumulados: list[str] = []
    for indice, pieza in enumerate(piezas):
        if indice % 2:  # posición impar = separador capturado
            acumulados.append(pieza)
            continue
        clausula = pieza.strip()
        if not clausula:
            continue
        frontera = _clase_de_frontera(acumulados) if segmentos else _INICIO
        segmentos.append((frontera, clausula))
        acumulados = []
    return segmentos


def _sin_atribuidas(segmentos: list[tuple[str, str]]) -> list[str] | None:
    """Descarta el discurso ajeno CONSERVANDO lo propio.

    Una cláusula con verbo de atribución nunca genera señal. Lo que sigue
    depende de la frontera: `:` o `,` continúan la cita y también se
    descartan —el estado persiste hasta el fin de la oración—; `.`, `!`,
    `?` o un salto de línea la cierran y la oración siguiente vuelve a
    evaluarse con normalidad. Cualquier otra frontera (`;`, paréntesis,
    «y/pero/aunque», puntuación mezclada) es una construcción realmente
    ambigua: `None`, y el turno entero se queda sin señal."""
    limpias: list[str] = []
    atribuido = False
    for frontera, clausula in segmentos:
        if atribuido:
            if frontera == _DURA:
                atribuido = False
            elif frontera == _CONTINUA:
                continue
            else:
                return None
        if _ATRIBUCION.search(clausula):
            atribuido = True
            continue
        limpias.append(clausula)
    return limpias


# --- Marcadores (Anexo C + addendum §§3,5,7-9; forma plegada) ----------------


def _patron(marcador: str, *, sin_de: bool = False) -> re.Pattern[str]:
    cuerpo = re.escape(marcador).replace(r"\ ", " ")
    guarda = r"(?!\s+de(?!\w))" if sin_de else ""
    return re.compile(r"(?<!\w)" + cuerpo + r"(?!\w)" + guarda)


_REINICIO = tuple(
    _patron(m)
    for m in (
        "reinicia tu presencia",
        "reinicia tu estado",
        "empecemos de cero contigo",
    )
)

_RESOLUCION = tuple(
    _patron(m)
    for m in (
        # español (addendum §5: «ya paso» aislado NO; formas explícitas sí)
        "ya se resolvio",
        "ya esta resuelto",
        "ya quedo resuelto",
        "ya paso el problema",
        "ya me siento mejor",
        "ya estoy bien",
        "todo bien ya",
        "falsa alarma",
        "era broma",
        "es broma",
        "estoy bromeando",
        # inglés (contrato)
        "it's resolved",
        "i'm fine now",
        "never mind",
        "just kidding",
        "false alarm",
    )
)

_BAJADA = tuple(
    _patron(m)
    for m in (
        "no estoy de humor",
        "cambiemos de tono",
        "hablemos en serio",
        "ponte seria",
    )
)

_JUEGO = tuple(
    _patron(m)
    for m in (
        "juguemos",
        "juega conmigo",
        "cuentame un chiste",
        "hazme reir",
        "adivina",
        "te reto",
        "let's play",
        "tell me a joke",
        "make me laugh",
    )
)

_ENFOQUE = tuple(
    _patron(m)
    for m in (
        "vamos a enfocarnos",
        "concentremonos",
        "modo enfoque",
        "let's focus",
    )
)

_PAUSA = tuple(
    _patron(m)
    for m in (
        "bajemos el ritmo",
        "vamos mas despacio",
        "tomemos un respiro",
        "let's slow down",
        "let's take a breather",
    )
)

_LOGRO = tuple(
    _patron(m)
    for m in (
        "lo logre",
        "lo consegui",
        "lo termine",
        "ya lo termine",
        "ya quedo",
        "quedo listo",
        "por fin quedo",
        "aprobe",
        "pase el examen",
        "me aceptaron",
        "me salio",
        "i did it",
        "i made it",
        "i passed",
        "i got in",
        "it worked",
        "finally done",
    )
)
# «funcionó» SOLO con «ya» o «por fin» en la misma cláusula (Anexo C.1).
_FUNCIONO = _patron("funciono")
_FUNCIONO_HABILITA = re.compile(r"(?<!\w)(?:ya|por fin)(?!\w)")

_CANSANCIO = tuple(
    (
        _patron(m, sin_de=True)
        if m.startswith("estoy ")
        else _patron(m)
    )
    for m in (
        # «estoy cansado de esperar» NO es señal: solo el estado desnudo.
        "estoy agotado",
        "estoy agotada",
        "estoy cansado",
        "estoy cansada",
        "estoy drenado",
        "estoy drenada",
        "fue un dia pesado",
        "no doy mas",
        "i'm exhausted",
        "i'm drained",
        "i'm so tired",
    )
)

_FRUSTRACION = tuple(
    _patron(m)
    for m in (
        "me frustra",
        "que frustracion",
        "estoy frustrado",
        "estoy frustrada",
        "estoy estresado",
        "estoy estresada",
        "estoy agobiado",
        "estoy agobiada",
        "no puedo mas",
        "estoy harto",
        "estoy harta",
        "so frustrating",
        "i'm stressed",
        "i can't anymore",
        "i'm overwhelmed",
    )
)

# Tabla de cobertura del léxico: NUEVE señales alcanzables desde texto.
# ACCION_CONFIRMADA queda fuera A PROPÓSITO (docstring del módulo).
_TABLAS: Mapping[PresenceSignal, tuple[re.Pattern[str], ...]] = (
    MappingProxyType(
        {
            PresenceSignal.REINICIO: _REINICIO,
            PresenceSignal.RESOLUCION: _RESOLUCION,
            PresenceSignal.BAJADA_SOLICITADA: _BAJADA,
            PresenceSignal.PETICION_DE_JUEGO: _JUEGO,
            PresenceSignal.PETICION_DE_ENFOQUE: _ENFOQUE,
            PresenceSignal.PETICION_DE_PAUSA: _PAUSA,
            PresenceSignal.LOGRO: _LOGRO,
            PresenceSignal.CANSANCIO: _CANSANCIO,
            PresenceSignal.FRUSTRACION: _FRUSTRACION,
        }
    )
)

# Prioridad CERRADA (orden vinculante): reinicio → resolución/bajada →
# peticiones → expresiones. Dentro de un nivel de un solo destino el orden
# es fijo; en peticiones y expresiones, DOS familias distintas → None.
_NIVEL_CALMA = (
    (PresenceSignal.REINICIO, _REINICIO),
    (PresenceSignal.RESOLUCION, _RESOLUCION),
    (PresenceSignal.BAJADA_SOLICITADA, _BAJADA),
)
_NIVEL_PETICIONES = (
    (PresenceSignal.PETICION_DE_JUEGO, _JUEGO),
    (PresenceSignal.PETICION_DE_ENFOQUE, _ENFOQUE),
    (PresenceSignal.PETICION_DE_PAUSA, _PAUSA),
)
_NIVEL_EXPRESIONES = (
    (PresenceSignal.LOGRO, _LOGRO),
    (PresenceSignal.CANSANCIO, _CANSANCIO),
    (PresenceSignal.FRUSTRACION, _FRUSTRACION),
)

# Negación controlada (v1.2 C.5): un token de negación ANTES del marcador y
# en su misma cláusula lo apaga; los tokens DENTRO del marcador («no puedo
# mas», «no estoy de humor», «never mind») no cuentan, así las excepciones
# exactas se reconocen sin listas especiales. Una señal negada JAMÁS se
# invierte hacia la contraria.
_NEGACION = re.compile(
    r"(?<!\w)(?:no|ni|jamas|nunca|tampoco|casi|sin|not|never|hardly|"
    r"almost)(?!\w)"
)


def _coincide(clausula: str, patrones: tuple[re.Pattern[str], ...]) -> bool:
    for patron in patrones:
        for match in patron.finditer(clausula):
            if not _NEGACION.search(clausula[: match.start()]):
                return True
    return False


def _coincide_logro(clausula: str) -> bool:
    if _coincide(clausula, _LOGRO):
        return True
    if _FUNCIONO_HABILITA.search(clausula):
        for match in _FUNCIONO.finditer(clausula):
            if not _NEGACION.search(clausula[: match.start()]):
                return True
    return False


# --- API pública --------------------------------------------------------------


def detectar_senal(texto: str) -> PresenceSignal | None:
    """Clasifica el turno del usuario en una `PresenceSignal` o `None`.

    Devuelve ÚNICAMENTE el enum: jamás texto, fragmentos ni razones. No
    lanza: cualquier entrada inválida o ambigua es `None`."""
    if not isinstance(texto, str) or not texto.strip():
        return None
    visible = _sin_citas(texto)
    if visible is None:
        return None
    plegado = _plegar(visible)
    if not plegado:
        return None
    clausulas = _sin_atribuidas(_segmentos(plegado))
    if not clausulas:  # None (ambigua) o vacío (todo era discurso ajeno)
        return None

    # Nivel 1-2: reinicio, después resolución/bajada (todas cierran a
    # calma; el orden interno es fijo y no constituye conflicto).
    for senal, patrones in _NIVEL_CALMA:
        if any(_coincide(clausula, patrones) for clausula in clausulas):
            return senal

    # Nivel 3: peticiones explícitas — dos familias distintas: None.
    peticiones = {
        senal
        for senal, patrones in _NIVEL_PETICIONES
        if any(_coincide(clausula, patrones) for clausula in clausulas)
    }
    if len(peticiones) > 1:
        return None
    if peticiones:
        return peticiones.pop()

    # Nivel 4: expresiones — dos familias distintas: None.
    expresiones = set()
    for senal, patrones in _NIVEL_EXPRESIONES:
        if senal is PresenceSignal.LOGRO:
            if any(_coincide_logro(clausula) for clausula in clausulas):
                expresiones.add(senal)
        elif any(_coincide(clausula, patrones) for clausula in clausulas):
            expresiones.add(senal)
    if len(expresiones) > 1:
        return None
    if expresiones:
        return expresiones.pop()
    return None
