"""Adaptador OpenAI sobre la Responses API oficial (SDK `openai`).

Reglas del contrato:
- Implementa exactamente `LLMProvider`; toda peculiaridad del proveedor se
  absorbe aquí y nada de OpenAI se filtra hacia arriba.
- El cliente llega POR INYECCIÓN (en producción, `AsyncOpenAI` construido
  por la composición con `max_retries=0`; en pruebas, un cliente falso).
  Este módulo no lee secretos, entorno ni configuración.
- Mapeo literal de roles: el bloque de sistema viaja como `instructions`;
  los turnos `user`/`assistant` viajan como items de `input` con su rol
  original. Nada de contenido user se eleva a system.
- Sin reintentos propios: un fallo es un fallo. El timeout fino se pasa al
  SDK por petición y el tope duro sigue siendo el `wait_for` del gateway
  (la cancelación se propaga porque el cliente es asíncrono).
- El parser NO depende de `output_text`: recorre `response.output` y
  distingue mensajes de texto, function calls y estructuras inesperadas.
- El usage real (tokens de entrada, cacheados y salida) se devuelve tipado
  con costo 0: el dinero lo calcula `llm/pricing.py`, nunca este adaptador.
- Errores HTTP, autenticación, rate limit y respuestas inválidas se
  convierten en errores de dominio SEGUROS: sin clave, sin prompts y sin
  contenido de respuesta. Este módulo no registra nada en logs.

Privacidad y retención: toda petición viaja con `store=False` para que
OpenAI no almacene la conversación en su historial de Responses. OJO:
`store=False` NO equivale a Zero Data Retention — según la política vigente
del proveedor pueden existir registros temporales de supervisión de abuso u
obligaciones legales fuera de nuestro control. La minimización de lo que se
envía sigue siendo la barrera real (§F de la arquitectura).
"""

from __future__ import annotations

import asyncio
import copy
import inspect
import json
import time
from typing import Any

import httpx
import openai as openai_sdk

from asuna.llm.models import (
    LLMRequest,
    LLMResponse,
    ToolCallRequest,
    UsageMetadata,
    image_media_type,
)
from asuna.llm.streaming import TextCallback, emit_text
from asuna.llm.providers.base import (
    LLMAuthenticationError,
    LLMConnectionError,
    LLMInvalidResponseError,
    LLMProvider,
    LLMProviderError,
    LLMRateLimitError,
    LLMSpendLimitError,
    LLMTimeoutError,
)


class OpenAIProvider(LLMProvider):
    """Proveedor de runtime OpenAI. El modelo es configurable e inyectado."""

    def __init__(self, client: Any, model: str, *, allow_images: bool = False,
                 owns_client: bool = True) -> None:
        if not model or not model.strip():
            raise ValueError("model no puede estar vacío")
        self._client = client
        self._model = model
        self._allow_images = allow_images
        self._owns_client = owns_client
        self._closed = False
        # Serializa cierres concurrentes (primitiva async, no de hilos).
        self._close_lock = asyncio.Lock()

    async def close(self) -> None:
        """Cierra el cliente AsyncOpenAI exactamente una vez.

        El proveedor se marca cerrado SOLO cuando client.close() terminó
        bien: si falla o se cancela, el error se propaga y un intento
        posterior puede reintentar el cierre. Tras un cierre exitoso, las
        llamadas siguientes son no-op; dos close concurrentes producen
        exactamente un cierre del cliente."""
        async with self._close_lock:
            if self._closed:
                return
            closer = getattr(self._client, "close", None) if self._owns_client else None
            if closer is not None:
                result = closer()
                if inspect.isawaitable(result):
                    await result
            self._closed = True  # solo tras terminar correctamente

    @property
    def name(self) -> str:
        return "openai"

    @property
    def supports_tools(self) -> bool:
        return True

    @property
    def supports_structured_output(self) -> bool:
        return True

    @property
    def supports_images(self) -> bool:
        return self._allow_images

    def for_images(self):
        """Borrow the client for an explicitly granted visual path, never chat.

        The owner still closes the shared connection. This adapter alone does
        not grant access to any capture; LiveObservation owns that decision.
        """
        return OpenAIProvider(self._client, self._model, allow_images=True, owns_client=False)

    def _build_payload(self, request: LLMRequest) -> dict[str, Any]:
        model = request.model or self._model
        payload: dict[str, Any] = {
            "model": model,
            # Nunca almacenar la conversación en el historial del proveedor.
            "store": False,
            "instructions": request.system,
            "input": [
                {"role": message.role, "content": message.content}
                for message in request.messages
            ],
            "max_output_tokens": request.max_tokens,
            "timeout": request.timeout_s,
        }
        if request.reasoning_effort is not None:
            if request.reasoning_effort not in self.efforts_for(model):
                raise LLMProviderError("Este modelo no tiene habilitado ese nivel de razonamiento.")
            payload["reasoning"] = {"effort": request.reasoning_effort}
        for message, item in zip(request.messages, payload["input"]):
            if message.images:
                if not self._allow_images or message.role != "user":
                    raise LLMProviderError("Esta ruta no tiene habilitado el envío de imágenes.")
                item["content"] = [{"type": "input_text", "text": message.content}, *[
                    {"type": "input_image", "image_url": f"data:{image_media_type(image)};base64,{image}",
                     "detail": "high"} for image in message.images]]
        if request.tools_declared:
            payload["tools"] = [
                {
                    "type": "function",
                    "name": declaration.name,
                    "description": declaration.description,
                    "strict": True,
                    "parameters": declaration.params_schema
                    or {"type": "object", "properties": {}},
                }
                for declaration in request.tools_declared
            ]
        if request.response_schema is not None:
            schema, strict = _response_schema(request.response_schema)
            payload["text"] = {"format": {"type": "json_schema", "name": "shoko_result",
                                           "schema": schema, "strict": strict}}
        return payload

    @property
    def supported_reasoning_efforts(self) -> tuple[str, ...]:
        return self.efforts_for(self._model)

    def efforts_for(self, model: str) -> tuple[str, ...]:
        # Verified against each model's official API contract. Do not
        # send new parameters to unrelated/future models by guessing their name.
        if model in ("gpt-5.4-mini", "gpt-5.4-mini-2026-03-17"):
            return ("low", "medium", "high")
        return ()

    async def complete(self, request: LLMRequest) -> LLMResponse:
        return await self._complete(request)

    async def complete_stream(self, request: LLMRequest, on_text: TextCallback) -> LLMResponse:
        # Structured tool/planner output is never spoken incrementally.
        return await self._complete(request, on_text if request.response_schema is None else None)

    async def _read_stream(self, payload: dict, on_text: TextCallback) -> tuple[Any, str]:
        stream = await self._client.responses.create(**payload, stream=True)
        parts: list[str] = []
        count = 0
        previous = None
        async with stream:
            async for event in stream:
                kind = getattr(event, "type", "")
                if kind == "response.output_text.delta":
                    delta = getattr(event, "delta", None)
                    if not isinstance(delta, str):
                        raise LLMInvalidResponseError("Fragmento de texto de OpenAI inválido.")
                    slot = (getattr(event, "output_index", 0), getattr(event, "content_index", 0))
                    if previous is not None and slot != previous:
                        parts.append("\n")
                        emit_text(on_text, "\n")
                    previous = slot
                    count += len(delta)
                    if count > 1_000_000:
                        raise LLMInvalidResponseError("Respuesta de OpenAI demasiado extensa.")
                    parts.append(delta)
                    emit_text(on_text, delta)
                elif kind in ("response.completed", "response.incomplete", "response.failed"):
                    return getattr(event, "response", None), "".join(parts)
                elif kind == "error":
                    raise LLMProviderError("OpenAI interrumpió la respuesta en curso.")
        raise LLMInvalidResponseError("OpenAI cerró la respuesta sin confirmar su final.")

    async def _complete(self, request: LLMRequest, on_text: TextCallback | None = None) -> LLMResponse:
        payload = self._build_payload(request)
        started = time.monotonic()
        streamed = None
        try:
            if on_text is not None:
                response, streamed = await self._read_stream(payload, on_text)
            else:
                response = await self._client.responses.create(**payload)
        except asyncio.CancelledError:
            raise
        except openai_sdk.AuthenticationError as error:
            raise LLMAuthenticationError(
                "OpenAI rechazó las credenciales (401). Revisa la variable "
                "ASUNA_LLM__API_KEY."
            ) from error
        except openai_sdk.RateLimitError as error:
            # Mismo 429 para dos cosas distintas: solo el límite de tasa se
            # arregla esperando.
            if error.code == "insufficient_quota":
                raise LLMSpendLimitError(
                    "La cuenta de OpenAI no tiene saldo o llegó a su propio "
                    "tope de gasto."
                ) from error
            raise LLMRateLimitError(
                "OpenAI aplicó límite de tasa (429); reintenta más tarde."
            ) from error
        except openai_sdk.APITimeoutError as error:
            if isinstance(error.__cause__, httpx.ConnectTimeout):
                # Nunca salió: es falta de conexión y no se pudo cobrar.
                raise LLMConnectionError(
                    "No se pudo conectar con OpenAI: ConnectTimeout."
                ) from error
            # Antes que APIConnectionError (es su subclase): un timeout de
            # transporte es un timeout, no un problema genérico de red.
            raise LLMTimeoutError(
                "OpenAI no respondió dentro del timeout del transporte."
            ) from error
        except openai_sdk.APIConnectionError as error:
            raise LLMConnectionError(
                f"No se pudo conectar con OpenAI: {type(error).__name__}."
            ) from error
        except openai_sdk.APIStatusError as error:
            raise LLMProviderError(
                f"OpenAI devolvió HTTP {error.status_code}."
            ) from error
        except openai_sdk.OpenAIError as error:
            raise LLMProviderError(
                f"El SDK de OpenAI falló: {type(error).__name__}."
            ) from error
        latency_ms = int((time.monotonic() - started) * 1000)

        status = getattr(response, "status", None)
        # El modelo reportado es obligatorio para contabilizar: ausente,
        # vacío o con tipo inválido se normaliza a None y la capa de costos
        # lo rechaza sin usar la tarifa configurada como fallback.
        reported_model = getattr(response, "model", None)
        if not isinstance(reported_model, str) or not reported_model.strip():
            reported_model = None

        # El usage se valida ANTES que el contenido: si el contenido resulta
        # inservible, el uso ya consumido viaja en el error para que se
        # contabilice exactamente una vez.
        usage: UsageMetadata | None
        try:
            usage = self._parse_usage(response)
        except LLMInvalidResponseError:
            if status in (None, "completed", "incomplete"):
                raise
            usage = None  # estado failed/cancelled sin usage: sin cargo
        if status not in (None, "completed", "incomplete"):
            # failed, cancelled o un estado imposible: error seguro con el
            # usage adjunto cuando exista.
            raise LLMInvalidResponseError(
                f"Respuesta de OpenAI con estado {status!r}.",
                usage=usage,
                model=reported_model,
            )
        assert usage is not None

        incomplete = status == "incomplete"
        try:
            text, tool_calls, refused = self._parse_output(
                response, allow_empty=incomplete, structured=request.response_schema is not None
            )
        except LLMInvalidResponseError as error:
            error.usage = usage
            error.model = reported_model
            raise
        if streamed is not None and not incomplete and not refused and streamed.strip() != (text or ""):
            raise LLMInvalidResponseError("El texto final no coincide con la respuesta recibida.",
                                          usage=usage, model=reported_model)
        return LLMResponse(
            text=text,
            tool_calls=tool_calls,
            usage=usage,
            provider=self.name,
            model=reported_model,
            latency_ms=latency_ms,
            complete=not incomplete,
            refused=refused,
        )

    @staticmethod
    def _parse_output(
        response: Any, allow_empty: bool = False, *, structured: bool = False
    ) -> tuple[str | None, tuple[ToolCallRequest, ...], bool]:
        output = getattr(response, "output", None)
        if not isinstance(output, (list, tuple)):
            raise LLMInvalidResponseError(
                "Respuesta de OpenAI sin lista `output`."
            )
        texts: list[str] = []
        message_texts: list[str] = []
        tool_calls: list[ToolCallRequest] = []
        refused = False
        for item in output:
            item_type = getattr(item, "type", None)
            if item_type == "message":
                item_texts: list[str] = []
                for part in getattr(item, "content", None) or []:
                    part_type = getattr(part, "type", None)
                    if part_type == "output_text":
                        value = getattr(part, "text", None)
                        if isinstance(value, str):
                            texts.append(value)
                            item_texts.append(value)
                    elif part_type == "refusal":
                        # El rechazo del proveedor es texto válido y
                        # mostrable, marcado como tal.
                        value = getattr(part, "refusal", None)
                        if isinstance(value, str) and value.strip():
                            texts.append(value)
                            refused = True
                if item_texts:
                    message_texts.append("\n".join(item_texts))
            elif item_type == "function_call":
                name = getattr(item, "name", None)
                raw_arguments = getattr(item, "arguments", None)
                if not isinstance(name, str) or not name:
                    raise LLMInvalidResponseError(
                        "function_call de OpenAI sin nombre de herramienta."
                    )
                if not isinstance(raw_arguments, str):
                    raise LLMInvalidResponseError(
                        "function_call de OpenAI sin argumentos serializados."
                    )
                try:
                    params = json.loads(raw_arguments)
                except json.JSONDecodeError as error:
                    raise LLMInvalidResponseError(
                        "function_call de OpenAI con argumentos que no son "
                        "JSON válido."
                    ) from error
                if not isinstance(params, dict):
                    raise LLMInvalidResponseError(
                        "function_call de OpenAI con argumentos que no son "
                        "un objeto JSON."
                    )
                tool_calls.append(
                    ToolCallRequest(tool_name=name, params=params)
                )
            # Otros tipos (p. ej. razonamiento interno) se ignoran: no se
            # almacenan ni se exponen (§F: nada de razonamiento del modelo).
        if structured and not refused and not tool_calls and len(message_texts) > 1 \
                and all(value == message_texts[0] for value in message_texts):
            # Some responses contain identical complete JSON messages twice.
            # Coalesce only exact copies of a valid document, never choose one
            # of conflicting decisions or remove repetition from ordinary chat.
            try:
                document = json.loads(message_texts[0])
            except (ValueError, TypeError):
                pass
            else:
                if isinstance(document, (dict, list)):
                    texts = [message_texts[0]]
        text = "\n".join(t for t in texts if t.strip()).strip() or None
        if text is None and not tool_calls and not allow_empty:
            raise LLMInvalidResponseError(
                "Respuesta de OpenAI vacía: sin texto ni tool calls."
            )
        return text, tuple(tool_calls), refused

    @staticmethod
    def _usage_int(value: Any, field_name: str) -> int:
        # bool es subclase de int: se rechaza explícitamente.
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            raise LLMInvalidResponseError(
                f"usage de OpenAI con {field_name} inválido: se esperaba un "
                "entero no negativo."
            )
        return value

    @classmethod
    def _parse_usage(cls, response: Any) -> UsageMetadata:
        """Usage estricto. Una respuesta sin usage válido es inválida: jamás
        se contabiliza con costo 0 una llamada cuyo consumo se desconoce."""
        usage = getattr(response, "usage", None)
        if usage is None:
            raise LLMInvalidResponseError(
                "Respuesta de OpenAI sin usage: no se puede contabilizar."
            )
        input_tokens = cls._usage_int(
            getattr(usage, "input_tokens", None), "input_tokens"
        )
        output_tokens = cls._usage_int(
            getattr(usage, "output_tokens", None), "output_tokens"
        )
        details = getattr(usage, "input_tokens_details", None)
        cached_raw = getattr(details, "cached_tokens", None)
        # Sin desglose de caché reportado, todo cuenta como no cacheado.
        cached = (
            0
            if cached_raw is None
            else cls._usage_int(cached_raw, "cached_tokens")
        )
        return UsageMetadata(
            input_tokens=input_tokens,
            cached_input_tokens=cached,
            output_tokens=output_tokens,
            estimated_cost_mxn=0.0,
        )


def _response_schema(source: dict) -> tuple[dict, bool]:
    """Adapt optional fields to Responses strict mode without changing callers.

    Free-form objects keep their schema
    in non-strict mode: closing them would silently delete every argument.
    Manos independently validates every result before proposing/executing.
    """
    schema = copy.deepcopy(source)

    def visit(node):
        if not isinstance(node, dict):
            return
        if node.get("type") == "object":
            if "properties" not in node or node.get("additionalProperties") not in (None, False):
                raise ValueError("open object")
            required = node.get("required", [])
            properties = node["properties"]
            for key, value in properties.items():
                visit(value)
                if key not in required:
                    properties[key] = {"anyOf": [value, {"type": "null"}]}
            node["required"] = list(properties)
            node["additionalProperties"] = False
        for key in ("items",):
            visit(node.get(key))
        for key in ("anyOf", "oneOf", "allOf"):
            for value in node.get(key, []):
                visit(value)
        for value in node.get("$defs", {}).values():
            visit(value)

    try:
        visit(schema)
    except ValueError:
        return copy.deepcopy(source), False
    return schema, True
