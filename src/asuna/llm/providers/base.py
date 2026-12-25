"""Interfaz `LLMProvider` y errores de dominio del gateway LLM.

Todo proveedor (fake ahora; OpenAI o Gemini cuando el usuario lo elija) implementa
exactamente esta interfaz asíncrona. El proveedor se inyecta donde se use:
sustituirlo jamás toca persona, memoria ni núcleo. Ningún proveedor recibe
credenciales por la petición; su clave propia se la inyecta `security` al
construirlo, fuera de este contrato.
"""

from __future__ import annotations

from abc import ABC, abstractmethod

from asuna.llm.models import LLMRequest, LLMResponse, UsageMetadata
from asuna.llm.streaming import TextCallback


class LLMError(RuntimeError):
    """Error de dominio del gateway LLM."""


class LLMProviderError(LLMError):
    """El proveedor activo falló al completar la petición."""


class LLMContextBudgetError(LLMProviderError):
    """La petición estimada no cabe en la ventana de entrada del perfil
    (`num_ctx − num_predict`): se rechaza ANTES de enviarla para que el
    runtime no recorte en silencio (RV-3). Sin contenido."""


class LLMAuthenticationError(LLMProviderError):
    """Credenciales rechazadas por el proveedor. Jamás incluye la clave."""


class LLMRateLimitError(LLMProviderError):
    """El proveedor aplicó límite de tasa."""


class LLMSpendLimitError(LLMProviderError):
    """La cuenta del proveedor se quedó sin saldo o llegó a su propio tope de
    gasto. Reintentar no sirve: lo arregla el dueño en la página del proveedor."""


class LLMConnectionError(LLMProviderError):
    """No se pudo conectar con el proveedor (red o timeout de transporte)."""


class LLMInvalidResponseError(LLMProviderError):
    """La respuesta del proveedor está vacía o con estructura inesperada.

    Puede transportar el uso YA CONSUMIDO (`usage`, `model`) para que la
    capa de presupuesto lo contabilice exactamente una vez aunque el
    contenido no sirva. Jamás transporta texto ni contenido."""

    def __init__(
        self,
        message: str,
        usage: UsageMetadata | None = None,
        model: str | None = None,
    ) -> None:
        super().__init__(message)
        self.usage = usage
        self.model = model

    def __repr__(self) -> str:
        return f"{type(self).__name__}({self.args[0]!r})"


class LLMTimeoutError(LLMError):
    """El proveedor activo no respondió dentro del timeout."""


class LLMProvider(ABC):
    """Contrato único de proveedores de runtime."""

    @property
    @abstractmethod
    def name(self) -> str:
        """Identificador estable del proveedor (p. ej. `fake`)."""

    @property
    @abstractmethod
    def supports_tools(self) -> bool:
        """Si el proveedor entiende herramientas declaradas."""

    @abstractmethod
    async def complete(self, request: LLMRequest) -> LLMResponse:
        """Completa la petición. Sin reintentos propios ni estado oculto."""

    async def complete_stream(self, request: LLMRequest, on_text: TextCallback) -> LLMResponse:
        """Optional progressive text. Providers without it keep the final path."""
        return await self.complete(request)

    @property
    def supports_structured_output(self) -> bool:
        """Manos: el proveedor respeta `response_schema`. Falso por defecto
        (fail-closed): quien lo necesite comprueba esta bandera."""
        return False

    @property
    def supports_images(self) -> bool:
        """Manos: el proveedor acepta imágenes en `ChatMessage.images`."""
        return False

    @property
    def supported_reasoning_efforts(self) -> tuple[str, ...]:
        """Explicitly supported levels; callers preserve defaults otherwise."""
        return ()

    def efforts_for(self, model: str) -> tuple[str, ...]:
        """Los niveles de otro modelo del mismo proveedor."""
        return self.supported_reasoning_efforts

    async def close(self) -> None:
        """Libera recursos del proveedor (clientes HTTP, sesiones).

        No-op por defecto para proveedores sin recursos; las
        implementaciones deben ser IDEMPOTENTES (cerrar dos veces es
        seguro) y jamás convertir una cancelación en otra cosa."""
        return None
