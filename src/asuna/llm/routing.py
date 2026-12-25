"""Con qué modelo se contesta: el de siempre, uno mejor para lo difícil o el
mejor de todos cuando el usuario lo pide.

Reglas:
- Lo decide el código con lo que dice la pregunta. No se le consulta a otro
  modelo: eso cuesta, tarda y también se equivoca.
- Ante la duda, el de siempre. Si no bastó, «piénsalo mejor» sube un escalón.
- Cerca del tope de gastos todo baja un escalón, para que alcance el mes.
- Sin `hard_model` configurado no hay escalones: todo sigue como con un solo
  modelo.
"""

from __future__ import annotations

import enum
import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass

from asuna.llm.models import ReasoningEffort


class Need(enum.IntEnum):
    """Cuánto pide una pregunta."""

    NORMAL = 0
    HARD = 1
    BEST = 2


@dataclass(frozen=True)
class Rung:
    """Un escalón: qué modelo y cuánto espacio se le da. Los modelos que
    piensan antes de contestar gastan de la misma salida, así que lo difícil
    necesita más para no cortarse a media respuesta."""

    model: str
    effort: ReasoningEffort
    max_tokens: int = 0
    # Los teléfonos esperan 90 segundos.
    timeout_s: float = 0


class ModelLadder:
    """Los modelos configurados, del más barato al mejor."""

    def __init__(self, normal: str, hard: str, best: str | None = None) -> None:
        self._rungs = {
            Need.NORMAL: Rung(normal, "low"),
            Need.HARD: Rung(hard, "medium", max_tokens=4096, timeout_s=60),
            Need.BEST: Rung(best or hard, "high", max_tokens=8192, timeout_s=80),
        }

    @property
    def models(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(rung.model for rung in self._rungs.values()))

    def rung(self, need: Need, *, saving: bool = False) -> Rung:
        return self._rungs[Need(max(need - 1, Need.NORMAL)) if saving else need]


# «Piénsalo mejor»: un escalón más que lo que contestó.
_HARDER = re.compile(
    r"\b(piens[ae]l[oe]|piensa|razona(lo)?|analizalo|revisal[oe])( \w+)? (bien|mejor|mas|otra vez|de nuevo|a fondo|con calma)\b"
    r"|\b(estas segur[ao]|te equivocas(te)?|are you sure|you re wrong)\b"
    r"|\b(think|look) (hard|harder|carefully|again|it through)\b")
_BEST = re.compile(
    r"\b(con|usa|usando|al?) (el |tu )?mejor modelo\b|\b(con|usa|use|with) opus\b|\bbest model\b")

_HARD = re.compile("|".join((
    # Resolver y demostrar.
    r"\b(resuelv(e|es|eme|elo|ela|an)|resolver|demuestra(me|lo|la)?|demostrar|despeja(r|me|la|lo)?"
    r"|factoriza(r|me|la|lo)?|calcul(a|e|ar|ame|alo|ala)|deriva(r|me|la|lo)?|integra(r|me|la|lo)"
    r"|balancea(r|me|la|lo)?|solve|prove|calculate|derive)\b",
    r"\b(derivada|integral|ecuacion|demostracion) (de|del)\b",
    r"[∫∑√∂≤≥]|[xyz)] ?(\^|\*\*|[²³])|\b\d*[xyz] ?[-+*/=] ?\d",
    # Pensar con cuidado.
    r"\b(analiza(r|me|lo|la)?|compara(r|me|lo|la)?|argumenta(r|me)?|debate conmigo|critica(r|me)"
    r"|evalua(r|me|lo|la)?|interpreta(r|me|lo|la)?|analy[sz]e|compare)\b",
    r"\b(pros y contras|ventajas y desventajas|me conviene mas|paso a paso"
    r"|step by step|in depth|pros and cons)\b",
    r"\b(explica|explique|investiga|estudia)\w*\b.{0,60}\b(a fondo|a detalle|en detalle|con detalle)\b",
    # Escribir y planear algo largo.
    r"\b(redacta(r|me|lo|la)?|disena(r|me)?|draft)\b",
    r"\b(haz(me)?|hacer(me)?|escrib(e|eme|ir)|arma(me|r)?|prepara(me|r)?|necesito|write|make)\b.{0,20}"
    r"\b(ensayo|guion|reporte|plan|esquema|discurso|borrador|cuento|essay|outline|speech|report)\b",
    r"\b(corrige(me|lo|la)?|corregir|mejora(me|r)?) (mi|este|el) (ensayo|texto|trabajo|reporte|codigo|resumen)\b",
    # Programar.
    r"\b(depura(r|me|lo)?|debug)\b",
    r"\b(codigo|script|funcion|bug|programa(me|r)|un programa)\b.{0,20}\b(python|swift|java|javascript|c\+\+|c#|sql|html|matlab)",
)))
# Con esto empieza lo que sigue hablando de lo anterior.
_FOLLOWS = re.compile(
    r"^[¿¡ ]*(y|e|pero|entonces|o sea|osea|por que|como asi|no (le |te )?entend\w+|explica(me|lo|melo)|otra vez"
    r"|sigue|continua|sigamos|and|but|so|why|go on|again|explain)\b")

# Algo así de largo suele ser un ejercicio o un texto para trabajar.
_LONG_CHARS = 700
_FOLLOW_CHARS = 140


def _plain(text: str) -> str:
    # NFD y no NFKD: «²» tiene que seguir siendo «²».
    letters = unicodedata.normalize("NFD", text.casefold().replace("'", " ").replace("’", " "))
    return " ".join("".join(c for c in letters if not unicodedata.combining(c)).split())


def goes_on(text: str) -> bool:
    """¿Sigue hablando de lo que acaba de preguntar? «¿Y la b?», «¿por qué?»."""
    return len(text) <= _FOLLOW_CHARS and _FOLLOWS.match(_plain(text)) is not None


def need_of(text: str, before: Sequence[str] = (), *, photo: bool = False, study: bool = False) -> Need:
    """Cuánto pide `text`. `before` es lo que dijo el usuario hace poco, de lo
    más viejo a lo más nuevo: «¿y el inciso b?» pide lo mismo que el a."""
    plain = _plain(text)
    if _BEST.search(plain):
        return Need.BEST
    previous = need_of(before[-1], before[:-1]) if before else Need.NORMAL
    if _HARDER.search(plain):
        return Need(min(previous + 1, Need.BEST))
    if photo or study or len(text) > _LONG_CHARS or _HARD.search(plain):
        return Need.HARD
    if goes_on(text):
        # Lo mejor se pide cada vez; no se queda puesto.
        return min(previous, Need.HARD)
    return Need.NORMAL
