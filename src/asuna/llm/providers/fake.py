"""Proveedor falso y determinista para desarrollo y pruebas.

Reglas:
- Sin red, sin credenciales, sin estado oculto.
- Acepta un guion de respuestas (textos, `LLMResponse` completos o
  excepciones a lanzar) que se consume en orden; agotado el guion, responde
  siempre lo mismo.
- La captura de solicitudes completas está DESACTIVADA por defecto y solo
  se activa explícitamente para pruebas (`capture_requests=True`), con un
  límite pequeño y configurable que descarta las más antiguas al superarse.
  Vive únicamente en memoria, se puede limpiar con
  `clear_captured_requests()` y jamás se escribe en logs: este módulo no
  registra prompts, cuerpos privados ni contenido de persona.
"""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Sequence

from asuna.identidad import NOMBRE_PERSONAJE
from asuna.llm.models import LLMRequest, LLMResponse, UsageMetadata
from asuna.llm.providers.base import LLMProvider

# El proveedor `fake` es el predeterminado y esta respuesta aparece DENTRO de
# la conversación: es croma visible y nombra al personaje.
DEFAULT_TEXT = f"Respuesta simulada de {NOMBRE_PERSONAJE} para pruebas."
DEFAULT_CAPTURE_LIMIT = 10

ScriptItem = LLMResponse | Exception | str


class FakeProvider(LLMProvider):
    """Proveedor determinista con guion programable."""

    def __init__(
        self,
        script: Sequence[ScriptItem] | None = None,
        delay_s: float = 0.0,
        capture_requests: bool = False,
        capture_limit: int = DEFAULT_CAPTURE_LIMIT,
    ) -> None:
        if capture_limit < 1:
            raise ValueError("capture_limit debe ser al menos 1")
        self._script: list[ScriptItem] = list(script or [])
        self._delay_s = delay_s
        self._capture_requests = capture_requests
        # deque con maxlen: al superar el límite se descartan las más viejas.
        self._captured: deque[LLMRequest] = deque(maxlen=capture_limit)
        self.call_count = 0

    @property
    def captured_requests(self) -> tuple[LLMRequest, ...]:
        """Solicitudes capturadas (solo en memoria, solo si se activó)."""
        return tuple(self._captured)

    def clear_captured_requests(self) -> None:
        self._captured.clear()

    @property
    def name(self) -> str:
        return "fake"

    @property
    def supports_tools(self) -> bool:
        return True

    @property
    def supports_structured_output(self) -> bool:
        return True

    @property
    def supports_images(self) -> bool:
        return True

    def _default_response(self) -> LLMResponse:
        return LLMResponse(
            text=DEFAULT_TEXT,
            provider=self.name,
            usage=UsageMetadata(input_tokens=0, output_tokens=0),
            latency_ms=0,
        )

    async def complete(self, request: LLMRequest) -> LLMResponse:
        self.call_count += 1
        if self._capture_requests:
            self._captured.append(request)
        if self._delay_s > 0:
            await asyncio.sleep(self._delay_s)
        if not self._script:
            return self._default_response()
        item = self._script.pop(0)
        if isinstance(item, Exception):
            raise item
        if isinstance(item, str):
            return LLMResponse(
                text=item,
                provider=self.name,
                usage=UsageMetadata(input_tokens=0, output_tokens=0),
                latency_ms=0,
            )
        return item
