"""Natural web requests go through the public chat and real HTTP adapter."""
import asyncio
from datetime import timedelta

import pytest

from asuna.llm.models import LLMResponse, ToolCallRequest, UsageMetadata
from asuna.web.models import split_sources
from test_web_conversation import compose, db, persona_dir, NOW, Observer  # noqa: F401


def lookup(query="Lumen Library Sunday opening hours", **changes):
    return LLMResponse(text="Let me check.", provider="fake",
        usage=UsageMetadata(input_tokens=100, output_tokens=20, estimated_cost_mxn=.01),
        tool_calls=(ToolCallRequest(tool_name="lookup_public_web", params={"query": query, "urls": []}),),
        **changes)


@pytest.mark.parametrize("message", ["Can you check online?", "Could you verify that on the web?", "búscalo en internet", "search for that", "búscalo"])
async def test_short_request_uses_history_to_request_lookup_and_persists_only_answer(db, persona_dir, tmp_path, message):
    core, provider, calls, facade = compose(db, persona_dir, tmp_path,
        script=[lookup(), "The library opens at ten on Sunday."])
    await core._session.append_exchange("s", "When does Lumen Library open on Sunday?",
        "I need to check the current opening hours.", at=NOW)
    observer = Observer()
    reply = await facade.send_message_observed("s", message, observer, None)
    assert len(calls) == 2 and calls[0]["query"] == "Lumen Library Sunday opening hours"
    first, final = provider.captured_requests
    assert "lookup_public_web" in {t.name for t in first.tools_declared}
    assert any("Lumen Library" in m.content for m in first.messages[:-1])
    assert first.messages[-1].content == message and final.messages[-1].content == message
    assert not final.tools_declared and observer.parts == []
    assert split_sources(reply.texto)[1]
    turns = (await core._session.load("s")).turns
    assert len(turns) == 4 and turns[-2].content == message
    assert "Let me check" not in turns[-1].content


async def test_acceptance_of_recent_web_offer_is_scoped_to_the_same_session(db, persona_dir, tmp_path):
    core, provider, calls, _ = compose(db, persona_dir, tmp_path,
        script=[lookup(), "The library opens at ten.", lookup()])
    await core._session.append_exchange("s", "When does Lumen Library open on Sunday?",
        "I can look up the current opening hours online if you'd like.", at=NOW)
    reply = await core.handle("s", "yes please", now=NOW)
    assert len(calls) == 2 and split_sources(reply.text)[1]
    await core.handle("another", "yes please", now=NOW)
    assert len(calls) == 2
    assert "lookup_public_web" not in {t.name for t in provider.captured_requests[-1].tools_declared}


@pytest.mark.parametrize("message", ["Don't search online", '"Can you check online?"', "Yesterday I asked you to search online", "hola"])
async def test_context_never_turns_quote_denial_or_greeting_into_a_search(db, persona_dir, tmp_path, message):
    core, provider, calls, _ = compose(db, persona_dir, tmp_path, script=[lookup()])
    await core._session.append_exchange("s", "Lumen Library Sunday hours",
        "I can look that up online.", at=NOW)
    await core.handle("s", message, now=NOW)
    assert calls == []
    assert "lookup_public_web" not in {t.name for t in provider.captured_requests[-1].tools_declared}


async def test_old_offer_does_not_authorize_lookup(db, persona_dir, tmp_path):
    core, provider, calls, _ = compose(db, persona_dir, tmp_path, script=[lookup()])
    await core._session.append_exchange("s", "Lumen Library Sunday hours", "I can look it up online.", at=NOW-timedelta(hours=2))
    await core.handle("s", "yes please", now=NOW)
    assert calls == [] and not provider.captured_requests[-1].tools_declared


async def test_acceptance_of_actual_model_website_offer(db, persona_dir, tmp_path):
    core, _, calls, _ = compose(db, persona_dir, tmp_path,
        script=[lookup(), "It opens at ten."])
    await core._session.append_exchange("s", "When does Lumen Library open on Sunday?",
        "If you want, I can help you check the official listing or website right now.", at=NOW)
    reply = await core.handle("s", "yes please", now=NOW)
    assert len(calls) == 2 and split_sources(reply.text)[1]


@pytest.mark.parametrize("params", [
    {"query": "hours", "urls": [], "extra": "not allowed"},
    {"query": "hours", "urls": ["https://example.com"]},
    {"query": "", "urls": []},
    {"query": "", "urls": ["http://127.0.0.1/private"]},
    {"query": "", "urls": [123]},
    {"query": "x" * 501, "urls": []},
])
async def test_invalid_model_query_never_reaches_http(db, persona_dir, tmp_path, params):
    response = lookup().model_copy(update={"tool_calls": (
        ToolCallRequest(tool_name="lookup_public_web", params=params),)})
    core, _, calls, _ = compose(db, persona_dir, tmp_path, script=[response])
    await core.handle("s", "Can you check online?", now=NOW)
    assert calls == []


@pytest.mark.parametrize("changes", [
    {"complete": False}, {"refused": True},
    {"tool_calls": lookup().tool_calls * 2},
])
async def test_incomplete_refused_or_multiple_calls_never_search(db, persona_dir, tmp_path, changes):
    core, _, calls, _ = compose(db, persona_dir, tmp_path,
        script=[lookup().model_copy(update=changes)])
    await core.handle("s", "Can you check online?", now=NOW)
    assert calls == []


async def test_cancel_after_interpretation_does_not_save_or_speak_preliminary_reply(db, persona_dir, tmp_path):
    entered = asyncio.Event()
    async def handler(request):
        entered.set()
        await asyncio.Event().wait()
    core, provider, _, _ = compose(db, persona_dir, tmp_path, handler=handler, script=[lookup()])
    observer = Observer()
    task = asyncio.create_task(core.handle("s", "Can you check online?", now=NOW, on_speech=observer))
    await asyncio.wait_for(entered.wait(), timeout=5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert observer.cancelled and not observer.parts
    assert len(provider.captured_requests) == 1 and not (await core._session.load("s")).turns


async def test_both_model_calls_are_counted_and_explicit_queries_keep_fast_route(db, persona_dir, tmp_path):
    answer = LLMResponse(provider="fake", text="It opens at ten.", latency_ms=8,
        usage=UsageMetadata(input_tokens=60, cached_input_tokens=10, output_tokens=7, estimated_cost_mxn=.02))
    core, provider, calls, _ = compose(db, persona_dir, tmp_path,
        script=[lookup(latency_ms=5), answer, answer])
    reply = await core.handle("s", "Can you check online?", now=NOW)
    assert reply.usage == UsageMetadata(input_tokens=160, cached_input_tokens=10,
        output_tokens=27, estimated_cost_mxn=.03)
    assert reply.latency_ms == 13 and len(calls) == 2
    direct = await core.handle("s", "search Lumen Library Sunday hours", now=NOW)
    assert direct.usage == answer.usage and len(calls) == 4
    assert len(provider.captured_requests) == 3


async def test_clarification_without_topic_does_not_guess_a_query(db, persona_dir, tmp_path):
    core, provider, calls, _ = compose(db, persona_dir, tmp_path,
        script=["What would you like me to look up?"])
    reply = await core.handle("s", "Can you check online?", now=NOW)
    assert reply.persisted and "What would" in reply.text and calls == []
    assert len(provider.captured_requests) == 1


async def test_context_revoked_during_model_call_is_not_sent_to_search(db, persona_dir, tmp_path):
    from asuna.storage.repos.context_cutoff import ContextCutoffRepo
    core, provider, calls, _ = compose(db, persona_dir, tmp_path, script=[lookup()])
    cutoff = ContextCutoffRepo(db)
    core._cutoff_repo = cutoff
    await core._session.append_exchange("s", "Lumen Library Sunday hours", "I can look it up online.", at=NOW)
    complete = provider.complete
    async def revoke(request):
        response = await complete(request)
        await cutoff.advance(core._owner_id, NOW + timedelta(seconds=1))
        return response
    provider.complete = revoke
    reply = await core.handle("s", "yes please", now=NOW)
    assert calls == [] and len(provider.captured_requests) == 1
    assert reply.usage == lookup().usage and not split_sources(reply.text)[1]
    assert "context" in reply.text.casefold()


async def test_failed_usage_journal_blocks_lookup(db, persona_dir, tmp_path):
    from asuna.llm.gateway import UsageRecordingError
    core, _, calls, _ = compose(db, persona_dir, tmp_path)
    async def failed(**kwargs):
        raise UsageRecordingError("synthetic accounting failure", lookup())
    core._gateway.complete = failed
    reply = await core.handle("s", "Can you check online?", now=NOW)
    assert calls == [] and not reply.usage_recorded


FACT = "What is the latest stable Python version?"


@pytest.mark.parametrize("message", [FACT, "¿Cuánto cuesta el Raspberry Pi 5 hoy?", "Rust vs Go: which compiles faster?",
    "Cuánto cuesta el Raspberry Pi 5 hoy", "Cuándo sale la nueva versión de Python"])
async def test_automatic_factual_question_offers_tool_and_searches_current_text(db, persona_dir, tmp_path, message):
    core, provider, calls, _ = compose(db, persona_dir, tmp_path,
        script=[lookup("python release"), "Python 3.14 is the latest stable release."])
    reply = await core.handle("s", message, now=NOW)
    assert "lookup_public_web" in {t.name for t in provider.captured_requests[0].tools_declared}
    assert calls and calls[0]["query"] == message.lstrip("¿")
    assert split_sources(reply.text)[1] and not provider.captured_requests[-1].tools_declared


async def test_automatic_offer_still_lets_model_answer_without_tool(db, persona_dir, tmp_path):
    core, provider, calls, _ = compose(db, persona_dir, tmp_path, script=["Python 3.14."])
    reply = await core.handle("s", FACT, now=NOW)
    assert calls == [] and reply.persisted and not split_sources(reply.text)[1]
    assert "lookup_public_web" in {t.name for t in provider.captured_requests[0].tools_declared}


@pytest.mark.parametrize("message", ["hola", "Good morning!", "How are you feeling today?",
    "What is the latest version of my résumé?", "What did I say about the price?",
    "What is the latest Python version? Don't search online", "What is the latest Python version, without searching?",
    '"What is the latest Python version?"', "Yesterday what was the latest Python version?"])
async def test_automatic_gate_excludes_greetings_personal_denials_and_quotes(db, persona_dir, tmp_path, message):
    core, provider, calls, _ = compose(db, persona_dir, tmp_path, script=[lookup()])
    await core.handle("s", message, now=NOW)
    assert calls == []
    assert "lookup_public_web" not in {t.name for t in provider.captured_requests[-1].tools_declared}


@pytest.mark.parametrize("params", [{"query": "PRIVATE-MEMORY-7731 diagnosis", "urls": []},
                                    {"query": "", "urls": ["https://example.com/PRIVATE-MEMORY-7731"]}])
async def test_automatic_lookup_never_sends_model_terms_from_private_memory(db, persona_dir, tmp_path, params):
    import json
    tampered = lookup().model_copy(update={"tool_calls": (ToolCallRequest(tool_name="lookup_public_web", params=params),)})
    core, _, calls, _ = compose(db, persona_dir, tmp_path, script=[tampered, "Python 3.14."])
    await core._working_memory.remember("PRIVATE-MEMORY-7731 medical note", now=NOW)
    reply = await core.handle("s", FACT, now=NOW)
    assert calls and calls[0]["query"] == FACT
    assert all("PRIVATE-MEMORY-7731" not in json.dumps(c) for c in calls)
    assert "PRIVATE-MEMORY-7731" not in reply.text


async def test_automatic_lookup_is_not_offered_with_active_screen(db, persona_dir, tmp_path, monkeypatch):
    from test_hands_conversation import compose as compose_hands
    core, provider, calls, _ = compose(db, persona_dir, tmp_path, script=[lookup(), "It is 3.14."])
    hands_core, _, service, _ = compose_hands(db, persona_dir, provider=provider)
    core._hands = hands_core._hands
    monkeypatch.setattr(core._hands, "screen_reference", lambda session_id: "Visible window: release notes")
    try:
        await core.handle("s", FACT, now=NOW)
        assert calls == []
        assert "lookup_public_web" not in {t.name for t in provider.captured_requests[-1].tools_declared}
    finally:
        await service.aclose()


async def test_automatic_lookup_is_not_offered_with_active_document(db, persona_dir, tmp_path):
    from test_pdf_documents import compose as compose_pdf, write_pdf
    web_core, _, calls, _ = compose(db, persona_dir, tmp_path, script=[lookup()])
    core, provider, _, facade = compose_pdf(db, persona_dir)
    core._web = web_core._web
    sid = (await facade.create_session()).session_id
    await facade.attach_document(sid, str(write_pdf(tmp_path / "notes.pdf", ("Python release notes.",))))
    reply = await core.handle(sid, FACT, now=NOW)
    assert calls == [] and reply.llm_called and provider.captured_requests
    assert any("Python release notes." in m.content for r in provider.captured_requests for m in r.messages)
    assert all("lookup_public_web" not in {t.name for t in r.tools_declared} for r in provider.captured_requests)


async def test_cancel_during_automatic_lookup_does_not_save_or_speak(db, persona_dir, tmp_path):
    entered = asyncio.Event()
    async def handler(request):
        entered.set()
        await asyncio.Event().wait()
    core, provider, _, _ = compose(db, persona_dir, tmp_path, handler=handler, script=[lookup()])
    observer = Observer()
    task = asyncio.create_task(core.handle("s", FACT, now=NOW, on_speech=observer))
    await asyncio.wait_for(entered.wait(), timeout=5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert observer.cancelled and not observer.parts
    assert len(provider.captured_requests) == 1 and not (await core._session.load("s")).turns


@pytest.mark.parametrize("message", ["Can you check online?", "búscalo", "yes please"])
async def test_lookup_coexists_with_real_hands_router(db, persona_dir, tmp_path, message):
    from test_hands_conversation import compose as compose_hands
    core, provider, calls, _ = compose(db, persona_dir, tmp_path,
        script=[lookup(), "It opens at ten."])
    hands_core, _, service, desktop = compose_hands(db, persona_dir, provider=provider, with_planner=True)
    core._hands = hands_core._hands
    await core._session.append_exchange("s", "Lumen Library Sunday hours", "I can look it up online.", at=NOW)
    try:
        reply = await core.handle("s", message, now=NOW)
        assert len(calls) == 2 and split_sources(reply.text)[1]
        assert len(provider.captured_requests) == 2 and not desktop.calls
        assert not reply.hands_task_id
    finally:
        await service.aclose()
