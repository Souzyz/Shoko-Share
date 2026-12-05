"""Visión local separada del proveedor de conversación; nace al primer uso."""
from __future__ import annotations

from asuna.hands.models import HandsError
from asuna.hands.planner import ModelPlanner
from asuna.llm.gateway import LLMGateway
from asuna.llm.providers.base import LLMProviderError
from asuna.llm.providers.local import LocalProvider


class LocalVision:
    def __init__(self, settings, *, budget=None, timeout_s=120.0, ocr_settings=None, text_evidence=None):
        self._settings = settings
        self._budget = budget
        self._timeout = timeout_s
        self._provider = None
        self._planner = None
        self._closed = False
        self._text_evidence = text_evidence
        if text_evidence is None and ocr_settings is not None and ocr_settings.ocr_enabled:
            from asuna.hands.visual_evidence import ScreenshotTextEvidence
            self._text_evidence = ScreenshotTextEvidence(ocr_settings).analyze

    def _ready(self):
        if self._closed:
            raise HandsError("unavailable_platform", "La visión local ya se cerró.")
        if self._planner is None:
            import httpx
            profile = self._settings.effective_profile()
            client = httpx.AsyncClient(base_url=self._settings.base_url, trust_env=False, follow_redirects=False)
            self._provider = LocalProvider(client, profile.model, think=False,
                keep_alive=profile.keep_alive, options=profile.generation_options(),
                max_response_tokens=profile.max_response_tokens, max_response_chars=profile.max_response_chars,
                connect_timeout_s=profile.connect_timeout_s, stream=self._settings.stream)
            # No fallback a otro modelo ni al proveedor remoto del chat.
            gateway = LLMGateway(self._provider, budget=self._budget, enforce_monetary_budget=False)
            self._planner = ModelPlanner(gateway, timeout_s=min(self._timeout, profile.generation_timeout_s),
                                         supports_schema=True, supports_images=True, vision=True,
                                         text_evidence=self._text_evidence)
        return self._planner

    async def describe(self, capture):
        try:
            return await self._ready().describe(capture)
        except LLMProviderError:
            raise HandsError("unsupported", "No pude usar el modelo de visión local. Comprueba que el runtime y el modelo local estén disponibles.") from None

    async def locate(self, capture, description):
        try:
            return await self._ready().locate(capture, description)
        except LLMProviderError:
            raise HandsError("unsupported", "La visión local no pudo localizar ese control.") from None

    async def close(self):
        self._closed = True
        if self._provider is not None:
            await self._provider.close()

