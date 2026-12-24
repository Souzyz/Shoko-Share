"""Lo que Shoko dice cuando el gasto la frena.

Son textos fijos y sin cifras: cuando se acaba el dinero no hay modelo que los
escriba ni voz que los diga, así que cada aparato puede llevarlos ya grabados
y nunca se queda callada sin explicar por qué. En inglés, como todo lo que
dice Shoko; los avisos de la interfaz van en español (`INTERFACE_ALMOST`).
"""

from __future__ import annotations

from asuna.llm.budget import BudgetExceededError, BudgetUnavailableError
from asuna.llm.providers.base import LLMSpendLimitError

MONTH_SPENT = (
    "That's my spending limit for this month, so I can't think up new answers "
    "until the first. Your reminders and saved notes keep working. If you need "
    "me sooner, you can raise my limit."
)
DAY_SPENT = (
    "That's my spending limit for today, so I can't think up new answers until "
    "tomorrow. Your reminders and saved notes keep working."
)
ACCOUNT_SPENT = (
    "The account I think with is out of credit, or it reached its own spending "
    "limit. I'll be back as soon as you fix that on its billing page."
)
UNTRACKED = (
    "I can't write down what I spend right now, so I stopped before using more "
    "of your money. Restart me, and if it happens again, check my storage."
)
ALMOST_SPENT = (
    "By the way, I'm close to my spending limit for this month. When I reach "
    "it, I'll stop thinking up new answers until the first."
)
INTERFACE_ALMOST = (
    "Shoko está cerca de su tope de gasto del mes. Al llegar, dejará de "
    "contestar hasta el día 1."
)

# Los que conviene tener grabados en los aparatos con voz.
SPOKEN = (MONTH_SPENT, DAY_SPENT, ACCOUNT_SPENT, UNTRACKED, ALMOST_SPENT)

STOPPING_ERRORS = (BudgetExceededError, BudgetUnavailableError, LLMSpendLimitError)


def notice_for(error: BaseException) -> str | None:
    """Explicación de un freno de gasto; None si el fallo es de otra cosa."""
    if isinstance(error, BudgetExceededError):
        return MONTH_SPENT if error.period == "mes" else DAY_SPENT
    if isinstance(error, BudgetUnavailableError):
        return UNTRACKED
    if isinstance(error, LLMSpendLimitError):
        return ACCOUNT_SPENT
    return None
