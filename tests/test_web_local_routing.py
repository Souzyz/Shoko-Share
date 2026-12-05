"""Real conversation routing: local research never invokes the chat provider."""
import asyncio

import httpx
import pytest

from asuna.llm.gateway import LLMGateway
from asuna.llm.providers.fake import FakeProvider
from asuna.llm.providers.base import LLMError
from asuna.llm.models import ToolCallRequest
from asuna.web.models import split_sources
from asuna.web.service import WebService, WebAllowance
from asuna.config.web import WebSettings
from test_web_conversation import compose, db, persona_dir, NOW, Observer
from test_web_natural_followup import lookup, FACT
from test_web_public import search_html, html


class LocalFake(FakeProvider):
    @property
    def name(self):
        return "local"


def local(core, script):
    provider = LocalFake(script=script, capture_requests=True)
    core._research_gateway = LLMGateway(provider, enforce_monetary_budget=False)
    return provider


async def test_normal_chat_keeps_original_provider_without_waking_research(db, persona_dir, tmp_path):
    core, chat, calls, _ = compose(db, persona_dir, tmp_path, script=["Hi, el usuario."])
    research = local(core, [AssertionError("Research must stay idle")])
    reply = await core.handle("s", "Hello Shoko", now=NOW)
    assert reply.persisted and chat.call_count == 1 and research.call_count == 0 and not calls


@pytest.mark.parametrize("message,steps", [("Search for astronomy news", 1), (FACT, 2), ("Can you check online?", 2)])
async def test_search_decision_and_answer_use_local_while_normal_chat_stays_original(db, persona_dir, tmp_path, message, steps):
    core, chat, calls, facade = compose(db, persona_dir, tmp_path, script=["Ordinary chat."])
    decision = lookup().model_copy(update={"provider": "local"})
    research = local(core, ([decision] if steps == 2 else []) + ["Verified research answer."])
    reply = await facade.send_message_observed("s", message, Observer(), None)
    assert chat.call_count == 0 and research.call_count == steps and calls
    assert reply.provider == "local" and split_sources(reply.texto)[1]
    await core.handle("chat", "How are you feeling today?", now=NOW)
    assert chat.call_count == 1 and research.call_count == steps
    assert len((await core._session.load("s")).turns) == 2


async def test_recent_offer_acceptance_uses_local_for_both_phases(db, persona_dir, tmp_path):
    core, chat, calls, _ = compose(db, persona_dir, tmp_path)
    research = local(core, [lookup(), "Verified answer."])
    await core._session.append_exchange("s", "Python release?", "I can look it up online.", at=NOW)
    reply = await core.handle("s", "yes please", now=NOW)
    assert calls and split_sources(reply.text)[1] and research.call_count == 2 and chat.call_count == 0


async def test_research_uses_local_tool_capability_even_when_chat_has_none(db, persona_dir, tmp_path):
    core, chat, calls, _ = compose(db, persona_dir, tmp_path)
    class NoTools(FakeProvider):
        @property
        def supports_tools(self):
            return False
    chat = NoTools()
    core._gateway = LLMGateway(chat)
    research = local(core, [lookup(), "Verified answer."])
    await core.handle("s", FACT, now=NOW)
    assert calls and research.call_count == 2 and chat.call_count == 0


@pytest.mark.parametrize("message", [FACT, "Search for Python release notes"])
async def test_local_failure_does_not_silently_charge_chat_or_save_invented_answer(db, persona_dir, tmp_path, message):
    core, chat, _, _ = compose(db, persona_dir, tmp_path)
    research = local(core, [LLMError("Local runtime unavailable")])
    with pytest.raises(LLMError):
        await core.handle("s", message, now=NOW)
    assert research.call_count == 1 and chat.call_count == 0
    assert not (await core._session.load("s")).turns


async def test_actual_default_no_key_adapter_and_local_routing_through_chat(db, persona_dir, tmp_path):
    core, chat, _, facade = compose(db, persona_dir, tmp_path)
    requests = []
    def handler(request):
        requests.append(request)
        return html(search_html()) if request.url.host == "html.duckduckgo.com" else html("<main>Verified Python fact.</main>")
    core._web = WebService(WebSettings(), WebAllowance(tmp_path / "public.db", 10), transport=httpx.MockTransport(handler))
    research = local(core, [lookup(), "Verified Python fact."])
    reply = await facade.send_message_observed("s", FACT, Observer(), None)
    assert len(requests) == 2 and requests[0].url.params["q"] == FACT
    assert chat.call_count == 0 and research.call_count == 2 and split_sources(reply.texto)[1]
    assert all("authorization" not in r.headers for r in requests)


@pytest.mark.parametrize("message", ["Which app has the latest Python release?", "Please investigate current music app prices"])
async def test_public_research_does_not_pay_for_hands_interpreter_first(db, persona_dir, tmp_path, message):
    from test_hands_conversation import compose as hands_compose
    core, chat, calls, _ = compose(db, persona_dir, tmp_path)
    hands_core, _, service, desktop = hands_compose(db, persona_dir, provider=chat, with_planner=True)
    core._hands = hands_core._hands
    research = local(core, [lookup(), "Verified fact."] if message.startswith("Which") else ["Verified fact."])
    try:
        reply = await core.handle("s", message, now=NOW)
        assert chat.call_count == 0 and research.call_count and calls and split_sources(reply.text)[1]
        assert not desktop.calls and not reply.hands_task_id
    finally:
        await service.aclose()


async def test_cancelling_local_decision_does_not_switch_to_chat(db, persona_dir, tmp_path):
    core, chat, calls, _ = compose(db, persona_dir, tmp_path)
    entered = asyncio.Event()
    class Slow(LocalFake):
        async def complete(self, request):
            entered.set()
            await asyncio.Event().wait()
    core._research_gateway = LLMGateway(Slow())
    task = asyncio.create_task(core.handle("s", FACT, now=NOW))
    await asyncio.wait_for(entered.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert chat.call_count == 0 and not calls and not (await core._session.load("s")).turns


@pytest.mark.parametrize("params", [{"query": "Python version"}, {"urls": ["https://example.com/article"]}])
async def test_local_omitted_empty_tool_argument_is_filled_then_strictly_validated(db, persona_dir, tmp_path, params):
    core, chat, calls, _ = compose(db, persona_dir, tmp_path)
    decision = lookup().model_copy(update={"tool_calls": (ToolCallRequest(tool_name="lookup_public_web", params=params),)})
    research = local(core, [decision, "Verified answer."])
    reply = await core.handle("s", FACT, now=NOW)
    assert chat.call_count == 0 and research.call_count == 2 and calls[0]["query"] == FACT
    assert split_sources(reply.text)[1]


@pytest.mark.parametrize("params", [{"query": 1}, {"urls": "https://example.com"},
    {"urls": ["http://127.0.0.1/private"]}, {"query": "topic", "extra": "ignored?"},
    {"query": "topic", "urls": ["https://example.com"]}])
async def test_local_normalization_never_repairs_unsafe_or_ambiguous_arguments(db, persona_dir, tmp_path, params):
    core, chat, calls, _ = compose(db, persona_dir, tmp_path)
    decision = lookup().model_copy(update={"tool_calls": (ToolCallRequest(tool_name="lookup_public_web", params=params),)})
    research = local(core, [decision])
    await core.handle("s", FACT, now=NOW)
    assert not calls and chat.call_count == 0 and research.call_count == 1


async def test_full_app_real_persona_retains_source_budget_and_records_free_usage(tmp_path, monkeypatch):
    from pathlib import Path
    from cryptography.fernet import Fernet
    from asuna.app import build_app
    from asuna.config.settings import AsunaSettings
    from asuna.security.secrets import MasterKey
    from asuna.storage.repos.usage_costs import UsageCostsRepo
    class PaidChat(FakeProvider):
        @property
        def name(self):
            return "openai"
    decision = lookup().model_copy(update={"provider": "local",
        "usage": lookup().usage.model_copy(update={"estimated_cost_mxn": 0})})
    research = LocalFake(script=[decision, "Verified answer."], capture_requests=True)
    monkeypatch.setattr("asuna.app.build_local_provider", lambda settings: research)
    # Real Persona and all composed services, with a fresh key and database.
    settings = AsunaSettings(_env_file=None, paths={"data_dir": tmp_path / "data", "persona_dir": Path("persona")},
        llm={"provider": "openai", "api_key": "synthetic"})
    chat = PaidChat()
    app = await build_app(settings, provider=chat, master_key=MasterKey(Fernet.generate_key()), budget_clock=lambda: NOW)
    calls = []
    def handler(request):
        calls.append(request)
        return html(search_html() + search_html("https://example.org/other") + search_html("https://example.edu/third")) \
            if request.url.host == "html.duckduckgo.com" else html("<main>Python public fact. " + "Useful evidence. " * 45 + "</main>")
    app.conversation._web = WebService(WebSettings(), WebAllowance(tmp_path / "public.db", 20), transport=httpx.MockTransport(handler))
    try:
        reply = await app.conversation.handle("s", FACT, now=NOW)
        assert reply.persisted and reply.provider == "local" and chat.call_count == 0
        assert len(split_sources(reply.text)[1]) == 3 and len(calls) == 4
        assert reply.context_stats.total_chars <= 16000
        assert "LIVE WEB RESULTS" in research.captured_requests[-1].system
        assert "Current UTC date: " + NOW.date().isoformat() in research.captured_requests[0].system
        assert "# Persona de ASUNA" in research.captured_requests[-1].system
        rows = await UsageCostsRepo(app.db).list_month("2026-07")
        assert len(rows) == 2 and all(row.cost_mxn == 0 for row in rows)
    finally:
        await app.close()
