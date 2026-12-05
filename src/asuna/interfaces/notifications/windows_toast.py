"""Adapter de toasts de Windows mediante subproceso PowerShell SEGURO.

Decisión 5 del usuario, regla por regla:
- Lista de argumentos + `create_subprocess_exec`: NO existe shell (el
  equivalente de shell=False por construcción).
- Script ESTÁTICO (`toast.ps1`, empaquetado): el título, el cuerpo y el
  tag viajan como parámetros posicionales — datos, no código. Nada del
  contenido se interpola jamás en una orden PowerShell.
- Timeout duro; al vencer o al cancelar, el subproceso se mata y se
  ESPERA (sin huérfanos).
- stdout/stderr van a DEVNULL: no se incorporan a excepciones ni logs.
- El exit code 0 demuestra únicamente que Windows aceptó la solicitud
  (semántica honesta, decisión 3).
- Tag/Group estables por ocurrencia: una repetición sustituye el toast
  anterior en el centro de notificaciones (decisión 4).

El ejecutor del subproceso es inyectable: las pruebas verifican el comando
construido y los resultados sin lanzar PowerShell real.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from pathlib import Path

from asuna.interfaces.notifications.base import (
    DeliveryOutcome,
    NotificationAdapter,
    NotificationErrorKind,
    NotificationView,
)

SCRIPT_PATH: Path = Path(__file__).resolve().parent / "toast.ps1"

# Windows limita el tag de un toast; el id estable se recorta de forma
# determinista (el group fijo mantiene la sustitución acotada a ASUNA).
_MAX_TAG_CHARS = 64

Runner = Callable[[list[str], float], Awaitable[int]]


async def _run_subprocess(argv: list[str], timeout_s: float) -> int:
    process = await asyncio.create_subprocess_exec(
        *argv,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        return await asyncio.wait_for(process.wait(), timeout=timeout_s)
    except (TimeoutError, asyncio.CancelledError):
        process.kill()
        await process.wait()  # jamás huérfano
        raise


class WindowsToastAdapter(NotificationAdapter):
    def __init__(
        self, *, timeout_s: float = 10.0, runner: Runner | None = None
    ) -> None:
        self._timeout_s = timeout_s
        self._runner: Runner = runner if runner is not None else _run_subprocess

    @property
    def name(self) -> str:
        return "toast"

    def build_command(self, view: NotificationView) -> list[str]:
        """Comando como LISTA: cada texto es un argumento aislado."""
        return [
            "powershell",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(SCRIPT_PATH),
            "-Title",
            view.title,
            "-Body",
            view.body,
            "-Tag",
            view.occurrence_id[:_MAX_TAG_CHARS],
        ]

    async def notify(self, view: NotificationView) -> DeliveryOutcome:
        argv = self.build_command(view)
        try:
            returncode = await self._runner(argv, self._timeout_s)
        except asyncio.CancelledError:
            raise
        except TimeoutError:
            return DeliveryOutcome(
                accepted_by_backend=False,
                error_kind=NotificationErrorKind.TIMEOUT,
            )
        except (FileNotFoundError, OSError):
            return DeliveryOutcome(
                accepted_by_backend=False,
                error_kind=NotificationErrorKind.BACKEND_UNAVAILABLE,
            )
        if returncode == 0:
            # Windows ACEPTÓ la solicitud; nada más se afirma.
            return DeliveryOutcome(accepted_by_backend=True)
        return DeliveryOutcome(
            accepted_by_backend=False,
            error_kind=NotificationErrorKind.BACKEND_ERROR,
        )
