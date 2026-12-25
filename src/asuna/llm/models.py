"""Contratos de datos del gateway LLM (sección I de la arquitectura).

Reglas de seguridad del contrato:
- `LLMRequest` transporta exclusivamente texto y parámetros de generación
  permitidos. No puede transportar claves de API, credenciales, rutas
  privadas, `Settings` completos ni configuración interna: los campos son
  estrictos (solo `str` y modelos simples), `extra="forbid"` impide colar
  campos nuevos, y los tipos secretos (`SecretStr`) o los objetos de
  configuración se rechazan en la validación.
- Todos los modelos son congelados: una petición o respuesta no se muta
  después de construida.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

ReasoningEffort = Literal["low", "medium", "high"]

_STRICT_FROZEN = ConfigDict(frozen=True, extra="forbid", strict=True)


def image_media_type(image_base64: str) -> str:
    """Las gafas envían JPEG; las capturas de Manos son PNG."""
    return "image/jpeg" if image_base64.startswith("/9j/") else "image/png"


class ChatMessage(BaseModel):
    """Un turno de la conversación que se envía al proveedor."""

    model_config = _STRICT_FROZEN

    role: Literal["user", "assistant"]
    content: str = Field(min_length=1)
    # Imágenes efímeras en base64; nunca se persisten. Manos: capturas PNG,
    # locales por defecto; el modo visible puede autorizar OpenAI por ventana
    # y sesión. Gafas: una foto JPEG por turno (`handle_photo`). El chat
    # escrito nunca las usa.
    images: tuple[str, ...] = Field(default=(), max_length=4)

    @field_validator("content")
    @classmethod
    def _content_not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("content no puede estar en blanco")
        return value

    @field_validator("images")
    @classmethod
    def _images_bounded(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        for item in value:
            if not item or len(item) > 12_000_000:
                raise ValueError("imagen vacía o demasiado grande")
        return value


class ToolDeclaration(BaseModel):
    """Herramienta declarada al proveedor para la petición actual."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str = Field(min_length=1)
    description: str = Field(min_length=1)
    params_schema: dict[str, Any] = Field(default_factory=dict)


class ToolCallRequest(BaseModel):
    """Intención estructurada emitida por el modelo. El LLM propone; el
    núcleo valida contra el registro de herramientas antes de ejecutar."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    tool_name: str = Field(min_length=1)
    params: dict[str, Any] = Field(default_factory=dict)


class LLMRequest(BaseModel):
    """Petición al proveedor activo: persona + contexto, turnos y parámetros."""

    model_config = _STRICT_FROZEN

    system: str = Field(min_length=1)
    messages: tuple[ChatMessage, ...] = Field(min_length=1)
    tools_declared: tuple[ToolDeclaration, ...] = ()
    max_tokens: int = Field(default=1024, gt=0)
    timeout_s: float = Field(default=30.0, gt=0)
    # Manos: salida restringida por esquema JSON (Ollama `format`) y
    # razonamiento por petición. None conserva el comportamiento anterior.
    response_schema: dict[str, Any] | None = None
    think: bool | None = None
    # Optional portable effort levels, separate from a local model's think flag.
    reasoning_effort: ReasoningEffort | None = None
    # Con cuál contestar, de los que tienen tarifa (`llm/routing.py`). None: el
    # que tiene configurado el proveedor.
    model: str | None = Field(default=None, min_length=1)


class UsageMetadata(BaseModel):
    """Uso reportado por el proveedor (tokens y costo estimado).

    `input_tokens` es la entrada TOTAL; `cached_input_tokens` es el
    subconjunto servido desde caché del proveedor y `cache_write_input_tokens`
    el que se guardó en ella. Si el proveedor no reporta el desglose, quedan
    en 0 y toda la entrada se trata como no cacheada (conservador). Un
    proveedor que informe la caché APARTE de la entrada (Claude) debe
    sumarla a `input_tokens` en su adaptador."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    input_tokens: int = Field(default=0, ge=0)
    cached_input_tokens: int = Field(default=0, ge=0)
    cache_write_input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    estimated_cost_mxn: float = Field(default=0.0, ge=0)


class TransportMetrics(BaseModel):
    """Métricas de transporte y operación SIN contenido (CL-5): tiempos,
    conteos y nombres de modelo. Las derivadas de Ollama (`load_duration`,
    `prompt_eval_duration`, `eval_duration`) llegan en nanosegundos y se
    exponen en milisegundos; `tokens_per_second` = eval_count / eval_s.
    Cualquier campo que el runtime no reporte queda en None: jamás se
    inventa."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    requested_model: str = Field(min_length=1)
    reported_model: str = Field(min_length=1)
    fallback_used: bool = False
    streamed: bool = False
    total_ms: int = Field(ge=0)
    first_fragment_ms: int | None = Field(default=None, ge=0)
    load_ms: int | None = Field(default=None, ge=0)
    prompt_eval_ms: int | None = Field(default=None, ge=0)
    eval_ms: int | None = Field(default=None, ge=0)
    tokens_per_second: float | None = Field(default=None, ge=0)
    # `load_duration` > 0. NO significa «carga en frío»: medido contra Ollama
    # 0.32.5, el runtime reporta ~300 ms de carga incluso con el modelo ya
    # residente (frente a ~5 s en una carga real). La residencia previa solo
    # la sabe quien consulte `/api/ps` antes de la llamada.
    load_reported: bool | None = None
    # Fragmentos NDJSON recibidos con `stream=true`. Un valor de 1-2 indica
    # que el runtime NO entregó la respuesta de forma incremental (ocurre con
    # herramientas declaradas). None sin streaming.
    stream_chunks: int | None = Field(default=None, ge=0)
    # RV-3: estimación declarada del prompt (sin tokenizer) frente al conteo
    # verificable del runtime (`prompt_eval_count` = usage.input_tokens).
    prompt_tokens_estimated: int | None = Field(default=None, ge=0)
    prompt_window_tokens: int | None = Field(default=None, ge=0)
    prompt_fill_ratio: float | None = Field(default=None, ge=0)
    estimate_ratio: float | None = Field(default=None, ge=0)
    # True si el prompt reportado llena la ventana (posible recorte del
    # runtime, que no lo señala). None sin `num_ctx` conocido.
    possible_truncation: bool | None = None


class LLMResponse(BaseModel):
    """Respuesta uniforme del proveedor: texto y/o herramientas propuestas,
    más uso y metadatos separados."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    text: str | None = None
    # CL-5: métricas de transporte del proveedor local (None en el resto).
    transport: TransportMetrics | None = None
    tool_calls: tuple[ToolCallRequest, ...] = ()
    usage: UsageMetadata = Field(default_factory=UsageMetadata)
    provider: str = Field(min_length=1)
    # Nombre real del modelo reportado por el proveedor (metadato seguro).
    model: str | None = None
    latency_ms: int = Field(default=0, ge=0)
    # False cuando el proveedor cortó la respuesta (p. ej. límite de
    # salida): el texto puede ser parcial y no debe persistirse como
    # intercambio completo.
    complete: bool = True
    # True cuando el proveedor devolvió un rechazo explícito: es texto
    # válido y mostrable, marcado como tal.
    refused: bool = False

    @field_validator("text")
    @classmethod
    def _text_not_blank(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("text no puede ser una cadena en blanco; usa None")
        return value
