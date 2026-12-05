"""Regression: future support is not an autonomous scheduled contact."""
from pathlib import Path

import pytest

from asuna.core.followup import FollowupIntent, future_support_intent
from test_conversation_reminders import make_harness


FUTURE = (
    "For tonight I only want a proposed study plan in this chat. "
    "Please don't schedule anything. How would you support me if I get distracted later?"
)


@pytest.mark.parametrize("utterance", [
    FUTURE,
    "¿Cómo me ayudarías si me distraigo mañana? No programes nada.",
    "Could you check in with me after my break tonight?",
])
async def test_future_contact_is_local_without_proposal_or_promise(tmp_path: Path, utterance: str):
    h = await make_harness(tmp_path)
    (tmp_path / "persona" / "preferencias.yaml").write_text("idioma:\n  principal: en\n", encoding="utf-8")
    try:
        reply = await h.service.handle("future", utterance, now=h.clock())
        assert not reply.llm_called
        assert h.provider.call_count == 0
        assert "come back" in reply.text
        assert not reply.tool_evidence
        assert await h.reminders.list_by_status(("scheduled",)) == []
        assert await h.db.fetch_all("SELECT * FROM pending_actions") == []
        turns = (await h.service._session.load("future")).turns
        assert turns[-1].content == reply.text
    finally:
        await h.db.close()


@pytest.mark.parametrize("utterance", [
    FUTURE,
    "Don't remind me tomorrow.",
    "No me avises mañana.",
    "¿Puedes ayudarme después? Sin programar nada.",
    "How will you support me tomorrow without scheduling anything?",
])
def test_explicit_denial_is_not_permission(utterance):
    assert future_support_intent(utterance) is FollowupIntent.NO_SCHEDULE


@pytest.mark.parametrize("utterance", [
    "Could you check in with me tomorrow?",
    "How would you help me later?",
    "¿Me ayudarás cuando vuelva?",
    "¿Puedes apoyarme mañana?",
    "Message me in 25 minutes.",
])
def test_directed_future_support_forms(utterance):
    assert future_support_intent(utterance) is FollowupIntent.SUPPORT


@pytest.mark.parametrize("utterance", [
    'Translate: "Could you check in with me tomorrow?"',
    'She asked: "How will you support me tomorrow?"',
    "In this story, could you check in with me tomorrow?",
    "Escribe una escena donde me ayudarás mañana.",
    "My friend will support me tomorrow.",
    "Can you help me solve this equation now?",
    "Could you help me with tomorrow's algebra homework?",
    "Can you support me now? My exam is tomorrow.",
    "Let's review the later chapters now.",
    "Propose a 25-minute study plan. Don't create a reminder.",
    "¿Qué es un recordatorio?",
])
def test_quotes_fiction_and_ordinary_requests_abstain(utterance):
    assert future_support_intent(utterance) is None


@pytest.mark.parametrize("capability", [False, True])
async def test_no_schedule_has_no_proposal_or_offer_even_with_reminders(tmp_path, capability):
    h = await make_harness(tmp_path, with_capability=capability)
    try:
        reply = await h.service.handle("s", "No me avises mañana.", now=h.clock())
        assert not reply.llm_called and reply.persisted
        assert "vuelve al chat" in reply.text
        assert "propuesta" not in reply.text
        assert await h.db.fetch_all("SELECT * FROM pending_actions") == []
        assert await h.reminders.list_by_status(("scheduled",)) == []
    finally:
        await h.db.close()


async def test_offer_is_not_created_but_explicit_request_and_confirmation_work(tmp_path):
    h = await make_harness(tmp_path)
    try:
        offer = await h.service.handle("s", "¿Puedes apoyarme mañana?", now=h.clock())
        assert "Recuérdame [tarea] [fecha y hora]" in offer.text
        assert await h.db.fetch_all("SELECT * FROM pending_actions") == []
        proposal = await h.service.handle("s", "Recuérdame repasar circuitos mañana a las 9 am", now=h.clock())
        assert "¿Confirmas?" in proposal.text
        assert await h.reminders.list_by_status(("scheduled",)) == []
        confirmation = await h.service.handle("s", "sí", now=h.clock())
        assert len(confirmation.tool_evidence) == 1
        assert confirmation.tool_evidence[0].status == "ok"
        assert len(await h.reminders.list_by_status(("scheduled",))) == 1
        assert h.provider.call_count == 0
    finally:
        await h.db.close()


async def test_unavailable_reminder_has_no_false_offer(tmp_path):
    h = await make_harness(tmp_path, with_capability=False)
    try:
        reply = await h.service.handle("s", "Could you check in with me tomorrow?", now=h.clock())
        assert not reply.llm_called
        assert "propuesta" not in reply.text and "Recuérdame" not in reply.text
    finally:
        await h.db.close()
