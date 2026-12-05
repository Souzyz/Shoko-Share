"""Adaptador del runtime local de inferencia (Ollama, API nativa `/api/chat`).

Reglas del contrato:
- Implementa exactamente `LLMProvider`; ninguna peculiaridad del runtime se
  filtra hacia arriba. El nombre lógico es "local": ASUNA queda desacoplada
  del runtime concreto que corra detrás del endpoint loopback.
- El cliente llega POR INYECCIÓN (en producción, `httpx.AsyncClient` con la
  `base_url` loopback YA VALIDADA por Settings; en pruebas, un transporte
  simulado). Este módulo no lee configuración, entorno ni secretos: el
  proveedor local no tiene clave de API.
- `complete` conserva la configuración de transporte; `complete_stream`
  solicita NDJSON y observa solo contenido textual para la voz progresiva.
  La respuesta, los metadatos y la contabilidad finales siguen siendo únicos.
  Solo el fallback de modelo configurado admite otra petición ante un 404.
- El system block viaja como primer mensaje con rol `system` (así lo define
  la API nativa); los turnos user/assistant conservan sus roles originales.
  Nada de contenido user se eleva a system.
- `prompt_eval_count` y `eval_count` producen `UsageMetadata` con costo 0:
  el proveedor local no factura y el gateway registra las filas con 0 MXN
  (telemetría de tokens, no dinero). Ambos conteos son OBLIGATORIOS y deben
  ser enteros no negativos, como documenta el contrato de `/api/chat`: un
  conteo ausente o inválido es respuesta inválida (jamás se registra un
  falso "0 tokens"). Un cero reportado explícitamente por el runtime sí es
  válido.
- `done=false` o un `done_reason` distinto de "stop" (p. ej. "length")
  producen `complete=False`: el texto puede ser parcial y el núcleo no lo
  persiste. `model` reportado es obligatorio.
- El campo `thinking` del mensaje se ignora siempre: el razonamiento del
  modelo no se almacena ni se expone (§F de la arquitectura).
- Errores seguros: sin prompts, sin Persona, sin memoria y sin contenido de
  respuesta. Este módulo no registra nada en logs.

Privacidad: la petición no sale de loopback (garantizado por la validación
de `local.base_url` en Settings) y el runtime local no retiene conversación
alguna por diseño de esta integración (sin historial del lado del runtime:
el contexto viaja completo en cada petición).
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Mapping
from typing import Any

import httpx

from asuna.llm.loopback import LoopbackError, validate_loopback_url
from asuna.llm.models import (
    LLMRequest,
    LLMResponse,
    ToolCallRequest,
    TransportMetrics,
    UsageMetadata,
)
from asuna.llm.providers.base import (
    LLMConnectionError,
    LLMContextBudgetError,
    LLMInvalidResponseError,
    LLMProvider,
    LLMProviderError,
    LLMTimeoutError,
)
from asuna.llm.tokens import PromptEstimate, estimate_payload_tokens
from asuna.llm.streaming import TextCallback, emit_text

CHAT_PATH = "/api/chat"


class LocalProvider(LLMProvider):
    """Proveedor de runtime local. Modelo y parámetros llegan inyectados."""

    def __init__(
        self,
        client: Any,
        model: str,
        *,
        think: bool = False,
        keep_alive: str = "10m",
        options: Mapping[str, int | float] | None = None,
        max_response_tokens: int | None = None,
        max_response_chars: int | None = None,
        connect_timeout_s: float | None = None,
        fallback_model: str | None = None,
        stream: bool = False,
    ) -> None:
        """`options` son las opciones de generación del perfil tipado (CL-2:
        num_ctx, temperature, top_p, top_k, repeat_penalty, seed) y viajan
        tal cual en `options`; `num_predict` se calcula por petición.
        `max_response_tokens` acota `num_predict` y `max_response_chars`
        acota el texto devuelto: un exceso se recorta y se marca INCOMPLETO
        (se muestra, no se persiste). Sin perfil, el comportamiento previo
        se conserva."""
        if not model or not model.strip():
            raise ValueError("model no puede estar vacío")
        if "num_predict" in (options or {}):
            raise ValueError("num_predict se calcula por petición; no va en options")
        if max_response_tokens is not None and max_response_tokens <= 0:
            raise ValueError("max_response_tokens debe ser positivo")
        if max_response_chars is not None and max_response_chars <= 0:
            raise ValueError("max_response_chars debe ser positivo")
        if connect_timeout_s is not None and connect_timeout_s <= 0:
            raise ValueError("connect_timeout_s debe ser positivo")
        if fallback_model is not None and (
            not fallback_model.strip() or fallback_model == model
        ):
            raise ValueError(
                "fallback_model debe ser un modelo distinto y no vacío"
            )
        # Defensa en profundidad (CL-3): el cliente inyectado solo puede
        # apuntar a loopback y jamás seguir redirecciones. Se comprueba de
        # forma léxica (sin DNS) sobre la base_url que exponga el cliente.
        base_url = getattr(client, "base_url", None)
        if base_url is not None and str(base_url):
            try:
                validate_loopback_url(str(base_url))
            except LoopbackError as error:
                raise ValueError(
                    "LocalProvider solo acepta un cliente con base_url "
                    "loopback (127.0.0.1, localhost o ::1)."
                ) from error
        if getattr(client, "follow_redirects", False):
            raise ValueError(
                "LocalProvider exige un cliente que NO siga redirecciones."
            )
        self._client = client
        self._model = model
        self._think = think
        self._keep_alive = keep_alive
        self._options: dict[str, int | float] = dict(options or {})
        self._max_response_tokens = max_response_tokens
        self._max_response_chars = max_response_chars
        self._connect_timeout_s = connect_timeout_s
        self._fallback_model = fallback_model
        # Streaming (CL-3b) = transporte incremental hacia un búfer que se
        # valida COMPLETO antes de devolver nada: la UI no ve fragmentos y
        # no existe «primer token» simulado. Ventaja real: el plazo de
        # lectura se aplica a cada fragmento (una generación atascada se
        # detecta antes) y la cancelación cierra la conexión a mitad.
        self._stream = stream
        self._closed = False
        # Serializa cierres concurrentes (primitiva async, no de hilos).
        self._close_lock = asyncio.Lock()

    async def close(self) -> None:
        """Cierra el cliente HTTP exactamente una vez.

        Igual que en el resto de proveedores: se marca cerrado SOLO cuando
        `aclose()` terminó bien; si falla o se cancela, el error se propaga
        y un intento posterior puede reintentar el cierre."""
        async with self._close_lock:
            if self._closed:
                return
            closer = getattr(self._client, "aclose", None)
            if closer is not None:
                await closer()
            self._closed = True  # solo tras terminar correctamente

    @property
    def name(self) -> str:
        return "local"

    @property
    def supports_tools(self) -> bool:
        return True

    @property
    def supports_structured_output(self) -> bool:
        return True  # Ollama `format` con esquema JSON

    @property
    def supports_images(self) -> bool:
        # El runtime lo acepta; que el MODELO vea de verdad se mide aparte
        # (docs/MANOS.md), no se presupone por su nombre.
        return True

    def _build_payload(
        self, request: LLMRequest, model: str | None = None
    ) -> dict[str, Any]:
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": request.system}
        ]
        for message in request.messages:
            entry: dict[str, Any] = {"role": message.role, "content": message.content}
            if message.images:
                entry["images"] = list(message.images)
            messages.append(entry)
        num_predict = request.max_tokens
        if self._max_response_tokens is not None:
            num_predict = min(num_predict, self._max_response_tokens)
        payload: dict[str, Any] = {
            "model": model or self._model,
            "messages": messages,
            # False: una sola respuesta JSON. True: NDJSON hacia el búfer
            # validado de `_complete_streaming` (jamás hacia la UI).
            "stream": self._stream,
            "think": self._think if request.think is None else request.think,
            "keep_alive": self._keep_alive,
            "options": {**self._options, "num_predict": num_predict},
        }
        if request.response_schema is not None:
            payload["format"] = request.response_schema
        if request.tools_declared:
            payload["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": declaration.name,
                        "description": declaration.description,
                        "parameters": declaration.params_schema
                        or {"type": "object", "properties": {}},
                    },
                }
                for declaration in request.tools_declared
            ]
        return payload

    def _preflight(self, payload: dict[str, Any]) -> tuple[PromptEstimate, int | None]:
        """Estimación declarada del prompt y ventana de entrada del perfil.
        Con `num_ctx` conocido, una estimación que no cabe se rechaza ANTES
        de enviar (RV-3): el runtime recortaría en silencio y podría dejar
        fuera el bloque de sistema. Sin `num_ctx` no hay preflight."""
        estimate = estimate_payload_tokens(payload)
        num_ctx = self._options.get("num_ctx")
        if num_ctx is None:
            return estimate, None
        window = int(num_ctx) - int(payload["options"]["num_predict"])
        if estimate.total > window:
            raise LLMContextBudgetError(
                f"La petición estimada ({estimate.total} tokens, estimación "
                f"declarada con margen) excede la ventana de entrada del "
                f"perfil ({window} = num_ctx {int(num_ctx)} − num_predict "
                f"{int(payload['options']['num_predict'])}); se rechaza antes "
                "de enviar para no truncar el bloque de sistema."
            )
        return estimate, window

    def _timeout(self, request: LLMRequest) -> Any:
        """Plazos separados (CL-3): conexión corta y generación (lectura,
        escritura, pool) hasta `request.timeout_s`. Sin plazo de conexión
        propio, un único valor como antes."""
        if self._connect_timeout_s is None:
            return request.timeout_s
        return httpx.Timeout(request.timeout_s, connect=self._connect_timeout_s)

    async def complete(self, request: LLMRequest) -> LLMResponse:
        return await self._complete_with_model(
            request, self._model, allow_fallback=True
        )

    async def complete_stream(self, request: LLMRequest, on_text: TextCallback) -> LLMResponse:
        return await self._complete_streaming(
            request, self._model, allow_fallback=True, on_text=on_text)

    @staticmethod
    def _map_transport_error(error: Exception) -> LLMConnectionError | LLMTimeoutError:
        if isinstance(error, httpx.ConnectTimeout):
            return LLMTimeoutError(
                "El runtime local no aceptó la conexión dentro del plazo de "
                "conexión: verifica que esté iniciado en la dirección "
                "loopback configurada."
            )
        if isinstance(error, httpx.TimeoutException):
            return LLMTimeoutError(
                "El runtime local no respondió dentro del timeout del "
                "transporte."
            )
        return LLMConnectionError(
            "No se pudo conectar con el runtime local "
            f"({type(error).__name__}): verifica que esté iniciado en "
            "la dirección loopback configurada."
        )

    def _check_status(
        self, status_code: int, *, allow_fallback: bool
    ) -> bool:
        """Devuelve True si procede el reintento con el fallback; lanza el
        error tipado para cualquier estado distinto de 200."""
        if 300 <= status_code < 400:
            # Jamás se sigue una redirección (podría salir de loopback); el
            # destino no se reproduce en el error.
            raise LLMProviderError(
                "El runtime local intentó redirigir la petición "
                f"(HTTP {status_code}); se rechaza: el proveedor local solo "
                "habla con loopback."
            )
        if (
            status_code == 404
            and allow_fallback
            and self._fallback_model is not None
        ):
            return True
        if status_code != 200:
            hint = (
                " El modelo configurado podría no estar descargado en el "
                "runtime."
                if status_code == 404
                else ""
            )
            raise LLMProviderError(
                f"El runtime local devolvió HTTP {status_code}.{hint}"
            )
        return False

    async def _complete_with_model(
        self, request: LLMRequest, model: str, *, allow_fallback: bool
    ) -> LLMResponse:
        if self._stream:
            return await self._complete_streaming(
                request, model, allow_fallback=allow_fallback
            )
        payload = self._build_payload(request, model)
        estimate, window = self._preflight(payload)
        started = time.monotonic()
        try:
            http_response = await self._client.post(
                CHAT_PATH, json=payload, timeout=self._timeout(request)
            )
        except asyncio.CancelledError:
            raise
        except httpx.HTTPError as error:
            raise self._map_transport_error(error) from error
        latency_ms = int((time.monotonic() - started) * 1000)

        if self._check_status(
            http_response.status_code, allow_fallback=allow_fallback
        ):
            # Fallback HONESTO y explícito: un solo reintento con el modelo
            # configurado; el `model` de la respuesta es el reportado por
            # el runtime, nunca el pedido originalmente.
            return await self._complete_with_model(
                request, self._fallback_model, allow_fallback=False  # type: ignore[arg-type]
            )

        try:
            data = http_response.json()
        except (json.JSONDecodeError, ValueError) as error:
            raise LLMInvalidResponseError(
                "El runtime local devolvió un cuerpo que no es JSON."
            ) from error
        if not isinstance(data, dict):
            raise LLMInvalidResponseError(
                "El runtime local devolvió JSON que no es un objeto."
            )
        return self._finish(
            data, latency_ms, requested_model=model,
            fallback_used=model != self._model, streamed=False,
            first_fragment_ms=None, estimate=estimate, window=window,
            num_predict=int(payload["options"]["num_predict"]),
        )

    async def _complete_streaming(
        self, request: LLMRequest, model: str, *, allow_fallback: bool,
        on_text: TextCallback | None = None,
    ) -> LLMResponse:
        """Lee NDJSON fragmento a fragmento hacia un búfer y valida el
        conjunto con las MISMAS reglas que la respuesta única. Un fragmento
        que no sea un objeto JSON con `done` booleano, un modelo inconsistente
        o un flujo que termina sin `done=true` invalidan toda la respuesta.
        La cancelación cierra la conexión (el runtime detiene la generación)."""
        payload = self._build_payload(request, model)
        payload["stream"] = True
        estimate, window = self._preflight(payload)
        started = time.monotonic()
        text_parts: list[str] = []
        raw_calls: list[Any] = []
        final: dict[str, Any] | None = None
        seen_model: str | None = None
        retry_with_fallback = False
        first_fragment_ms: int | None = None
        chunks = 0
        try:
            async with self._client.stream(
                "POST", CHAT_PATH, json=payload, timeout=self._timeout(request)
            ) as http_response:
                if self._check_status(
                    http_response.status_code, allow_fallback=allow_fallback
                ):
                    retry_with_fallback = True
                else:
                    async for line in http_response.aiter_lines():
                        if not line.strip():
                            continue
                        try:
                            chunk = json.loads(line)
                        except (json.JSONDecodeError, ValueError) as error:
                            raise LLMInvalidResponseError(
                                "El runtime local emitió un fragmento que "
                                "no es JSON."
                            ) from error
                        if not isinstance(chunk, dict):
                            raise LLMInvalidResponseError(
                                "El runtime local emitió un fragmento que "
                                "no es un objeto."
                            )
                        chunks += 1
                        if first_fragment_ms is None:
                            first_fragment_ms = int(
                                (time.monotonic() - started) * 1000
                            )
                        chunk_model = chunk.get("model")
                        if chunk_model is not None:
                            if not isinstance(chunk_model, str):
                                raise LLMInvalidResponseError(
                                    "Fragmento del runtime local con modelo "
                                    "inválido."
                                )
                            if seen_model is not None and chunk_model != seen_model:
                                raise LLMInvalidResponseError(
                                    "El runtime local cambió de modelo a "
                                    "mitad del flujo."
                                )
                            seen_model = chunk_model
                        done = chunk.get("done")
                        if not isinstance(done, bool):
                            raise LLMInvalidResponseError(
                                "Fragmento del runtime local sin campo "
                                "`done` booleano."
                            )
                        message = chunk.get("message")
                        if message is not None:
                            if not isinstance(message, dict):
                                raise LLMInvalidResponseError(
                                    "Fragmento del runtime local con "
                                    "`message` que no es un objeto."
                                )
                            content = message.get("content")
                            if content is not None and not isinstance(content, str):
                                raise LLMInvalidResponseError(
                                    "Fragmento del runtime local con "
                                    "`content` que no es texto."
                                )
                            if content:
                                text_parts.append(content)
                            calls = message.get("tool_calls")
                            if calls is not None:
                                if not isinstance(calls, list):
                                    raise LLMInvalidResponseError(
                                        "Fragmento del runtime local con "
                                        "`tool_calls` que no es una lista."
                                    )
                                raw_calls.extend(calls)
                            if content and not raw_calls and not done:
                                if (self._max_response_chars is None or
                                        sum(map(len, text_parts)) <= self._max_response_chars):
                                    emit_text(on_text, content)
                        if done:
                            final = chunk
                            break
        except asyncio.CancelledError:
            raise
        except httpx.HTTPError as error:
            raise self._map_transport_error(error) from error
        if retry_with_fallback:
            return await self._complete_streaming(
                request, self._fallback_model, allow_fallback=False, on_text=on_text  # type: ignore[arg-type]
            )
        latency_ms = int((time.monotonic() - started) * 1000)
        if final is None:
            raise LLMInvalidResponseError(
                "El flujo del runtime local terminó sin fragmento final "
                "(`done=true`): respuesta incompleta e inservible."
            )
        data = dict(final)
        data["message"] = {
            "role": "assistant",
            "content": "".join(text_parts),
            "tool_calls": raw_calls,
        }
        if "model" not in data and seen_model is not None:
            data["model"] = seen_model
        return self._finish(
            data, latency_ms, requested_model=model,
            fallback_used=model != self._model, streamed=True,
            first_fragment_ms=first_fragment_ms, estimate=estimate,
            window=window, num_predict=int(payload["options"]["num_predict"]),
            stream_chunks=chunks,
        )

    @staticmethod
    def _duration_ms(data: dict[str, Any], field: str) -> int | None:
        """Duración reportada en nanosegundos → milisegundos; None si el
        runtime no la reporta o no es un entero no negativo (no se inventa)."""
        value = data.get(field)
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            return None
        return value // 1_000_000

    def _transport_metrics(
        self, data: dict[str, Any], usage: UsageMetadata, reported_model: str,
        *, requested_model: str, fallback_used: bool, streamed: bool,
        latency_ms: int, first_fragment_ms: int | None,
        estimate: PromptEstimate | None = None, window: int | None = None,
        num_predict: int | None = None, stream_chunks: int | None = None,
    ) -> TransportMetrics:
        load_ms = self._duration_ms(data, "load_duration")
        eval_ms = self._duration_ms(data, "eval_duration")
        eval_ns = data.get("eval_duration")
        tokens_per_second: float | None = None
        if isinstance(eval_ns, int) and not isinstance(eval_ns, bool) and eval_ns > 0:
            tokens_per_second = round(usage.output_tokens / (eval_ns / 1e9), 2)
        # RV-3: estimación declarada frente al conteo VERIFICABLE del runtime.
        reported = usage.input_tokens
        estimate_ratio = (
            round(reported / estimate.total, 3)
            if estimate is not None and estimate.total > 0 else None
        )
        fill_ratio = round(reported / window, 3) if window else None
        possible_truncation: bool | None = None
        if window is not None and num_predict is not None:
            # El runtime no señala el recorte; si el prompt reportado llena la
            # ventana, pudo haber truncado (o estar justo al límite).
            possible_truncation = reported >= window
        return TransportMetrics(
            prompt_tokens_estimated=None if estimate is None else estimate.total,
            prompt_window_tokens=window,
            prompt_fill_ratio=fill_ratio,
            estimate_ratio=estimate_ratio,
            possible_truncation=possible_truncation,
            requested_model=requested_model,
            reported_model=reported_model,
            fallback_used=fallback_used,
            streamed=streamed,
            total_ms=latency_ms,
            first_fragment_ms=first_fragment_ms,
            load_ms=load_ms,
            prompt_eval_ms=self._duration_ms(data, "prompt_eval_duration"),
            eval_ms=eval_ms,
            tokens_per_second=tokens_per_second,
            load_reported=None if load_ms is None else load_ms > 0,
            stream_chunks=stream_chunks,
        )

    def _finish(
        self, data: dict[str, Any], latency_ms: int, *, requested_model: str,
        fallback_used: bool, streamed: bool, first_fragment_ms: int | None,
        estimate: PromptEstimate | None = None, window: int | None = None,
        num_predict: int | None = None, stream_chunks: int | None = None,
    ) -> LLMResponse:
        """Validación común (respuesta única o búfer del flujo)."""
        # El usage se valida ANTES que el contenido: si el contenido resulta
        # inservible, los tokens ya consumidos viajan en el error y se
        # registran exactamente una vez (con costo 0: el local no factura).
        usage = self._parse_usage(data)

        reported_model = data.get("model")
        if (
            not isinstance(reported_model, str)
            or not reported_model.strip()
        ):
            raise LLMInvalidResponseError(
                "Respuesta del runtime local sin modelo reportado.",
                usage=usage,
            )

        done = data.get("done")
        if not isinstance(done, bool):
            raise LLMInvalidResponseError(
                "Respuesta del runtime local sin campo `done` booleano.",
                usage=usage,
                model=reported_model,
            )
        done_reason = data.get("done_reason")
        if done_reason is not None and not isinstance(done_reason, str):
            raise LLMInvalidResponseError(
                "Respuesta del runtime local con `done_reason` inválido.",
                usage=usage,
                model=reported_model,
            )
        # Completa solo con done=true y razón "stop" (o ausente). Cualquier
        # otra razón (length, load, desconocida) se trata como corte: el
        # texto puede ser parcial y no debe persistirse como intercambio.
        incomplete = (not done) or done_reason not in (None, "stop")

        try:
            text, tool_calls = self._parse_message(
                data, allow_empty=incomplete
            )
        except LLMInvalidResponseError as error:
            error.usage = usage
            error.model = reported_model
            raise
        if (
            self._max_response_chars is not None
            and text is not None
            and len(text) > self._max_response_chars
        ):
            # Tope del perfil: se recorta y se trata como corte (no persiste).
            text = text[: self._max_response_chars]
            incomplete = True
        return LLMResponse(
            text=text,
            tool_calls=tool_calls,
            usage=usage,
            provider=self.name,
            model=reported_model,
            latency_ms=latency_ms,
            transport=self._transport_metrics(
                data, usage, reported_model, requested_model=requested_model,
                fallback_used=fallback_used, streamed=streamed,
                latency_ms=latency_ms, first_fragment_ms=first_fragment_ms,
                estimate=estimate, window=window, num_predict=num_predict,
                stream_chunks=stream_chunks,
            ),
            complete=not incomplete,
            # La API nativa no tiene canal tipado de rechazo: un rechazo del
            # modelo local llega como texto normal.
            refused=False,
        )

    @staticmethod
    def _parse_message(
        data: dict[str, Any], allow_empty: bool = False
    ) -> tuple[str | None, tuple[ToolCallRequest, ...]]:
        message = data.get("message")
        if not isinstance(message, dict):
            raise LLMInvalidResponseError(
                "Respuesta del runtime local sin objeto `message`."
            )
        content = message.get("content")
        if content is not None and not isinstance(content, str):
            raise LLMInvalidResponseError(
                "Respuesta del runtime local con `content` que no es texto."
            )
        # `thinking` (razonamiento del modelo) se ignora deliberadamente.

        tool_calls: list[ToolCallRequest] = []
        raw_calls = message.get("tool_calls") or []
        if not isinstance(raw_calls, list):
            raise LLMInvalidResponseError(
                "Respuesta del runtime local con `tool_calls` que no es "
                "una lista."
            )
        for raw_call in raw_calls:
            function = (
                raw_call.get("function")
                if isinstance(raw_call, dict)
                else None
            )
            if not isinstance(function, dict):
                raise LLMInvalidResponseError(
                    "tool_call del runtime local sin objeto `function`."
                )
            name = function.get("name")
            if not isinstance(name, str) or not name:
                raise LLMInvalidResponseError(
                    "tool_call del runtime local sin nombre de herramienta."
                )
            arguments = function.get("arguments")
            if isinstance(arguments, str):
                # Algunos runtimes serializan los argumentos como JSON.
                try:
                    arguments = json.loads(arguments)
                except json.JSONDecodeError as error:
                    raise LLMInvalidResponseError(
                        "tool_call del runtime local con argumentos que no "
                        "son JSON válido."
                    ) from error
            if not isinstance(arguments, dict):
                raise LLMInvalidResponseError(
                    "tool_call del runtime local con argumentos que no son "
                    "un objeto."
                )
            tool_calls.append(
                ToolCallRequest(tool_name=name, params=arguments)
            )

        text = (content or "").strip() or None
        if text is None and not tool_calls and not allow_empty:
            raise LLMInvalidResponseError(
                "Respuesta del runtime local vacía: sin texto ni tool calls."
            )
        return text, tuple(tool_calls)

    @staticmethod
    def _usage_int(value: Any, field_name: str) -> int:
        # bool es subclase de int: se rechaza explícitamente.
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            raise LLMInvalidResponseError(
                f"Respuesta del runtime local con {field_name} ausente o "
                "inválido: se esperaba un entero no negativo."
            )
        return value

    @classmethod
    def _parse_usage(cls, data: dict[str, Any]) -> UsageMetadata:
        """Tokens reportados por el runtime, con costo 0 (el local no
        factura). `prompt_eval_count` y `eval_count` son obligatorios y
        deben ser enteros no negativos (contrato documentado de
        `/api/chat`): un conteo ausente o inválido es respuesta inválida,
        porque registrar un falso "0 tokens" corrompería la telemetría.
        Un cero reportado explícitamente sí es válido."""
        input_tokens = cls._usage_int(
            data.get("prompt_eval_count"), "prompt_eval_count"
        )
        output_tokens = cls._usage_int(data.get("eval_count"), "eval_count")
        return UsageMetadata(
            input_tokens=input_tokens,
            cached_input_tokens=0,
            output_tokens=output_tokens,
            estimated_cost_mxn=0.0,
        )
