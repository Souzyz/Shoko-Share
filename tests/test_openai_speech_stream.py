"""Public gateway streaming: first sentence before completion; final usage once."""
import asyncio
from types import SimpleNamespace as NS

import pytest

from asuna.llm.gateway import LLMGateway
from asuna.llm.models import ChatMessage
from asuna.llm.providers.openai import OpenAIProvider
from asuna.llm.providers.base import LLMInvalidResponseError
from test_openai_provider import FakeClient, MODEL, request, text_response
from test_speech_flow import Observer
from asuna.core.speech import SpeechAdmission
from asuna.core.scope_guard import ScopeGuard


class Events:
    def __init__(self, *, gate=None, final=True, bad=False):
        self.gate, self.final, self.bad = gate, final, bad
        self.closed = False
    async def __aenter__(self):
        return self
    async def __aexit__(self, *args):
        self.closed = True
    async def __aiter__(self):
        yield NS(type="response.reasoning_summary_text.delta", delta="PRIVATE REASONING")
        yield NS(type="response.function_call_arguments.delta", delta="PRIVATE TOOL ARGUMENTS")
        yield NS(type="response.output_text.delta", delta="Vamos por partes. ", output_index=0, content_index=0)
        if self.gate:
            await self.gate.wait()
        if self.final:
            yield NS(type="response.output_text.delta", delta="Después descansamos.", output_index=0, content_index=0)
            yield NS(type="response.completed", response=text_response("Wrong final" if self.bad else
                "Vamos por partes. Después descansamos."))


async def test_gateway_admits_first_sentence_before_response_finishes():
    gate, observer = asyncio.Event(), Observer()
    stream = Events(gate=gate)
    client = FakeClient(result=stream)
    provider = OpenAIProvider(client, MODEL)
    admission = SpeechAdmission(observer, ScopeGuard())
    task = asyncio.create_task(LLMGateway(provider).complete(system="Contesta brevemente.",
        messages=[ChatMessage(role="user", content="Dime algo breve.")], on_text=admission.push))
    try:
        await asyncio.wait_for(observer.ready.wait(), .5)
        assert observer.parts == ["Vamos por partes. "] and not task.done()
        assert client.responses.calls[0]["stream"] is True
        assert client.responses.calls[0]["store"] is False
        gate.set()
        response = await task
        assert response.text == "Vamos por partes. Después descansamos."
        assert response.usage.output_tokens == 20 and stream.closed
        assert len(client.responses.calls) == 1
    finally:
        gate.set()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("failure", ["truncated", "mismatch", "cancel"])
async def test_failed_stream_is_closed_without_retry(failure):
    gate = asyncio.Event() if failure == "cancel" else None
    stream = Events(gate=gate, final=failure != "truncated", bad=failure == "mismatch")
    client = FakeClient(result=stream)
    arrived = asyncio.Event()
    task = asyncio.create_task(OpenAIProvider(client, MODEL).complete_stream(request(), lambda _: arrived.set()))
    try:
        if failure == "cancel":
            await asyncio.wait_for(arrived.wait(), .5)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            with pytest.raises(LLMInvalidResponseError):
                await task
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert stream.closed and len(client.responses.calls) == 1
