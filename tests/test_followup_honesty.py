"""Regression from the real local 4B reference: unscheduled future contact."""
import pytest

from asuna.core.scope_guard import ScopeGuard, ViolationType
from asuna.llm.providers.fake import FakeProvider
from test_conversation import build_service, db, persona_dir, NOW


@pytest.mark.parametrize("text", [
    "Don't create a reminder; I'll check in later if needed.",
    "No reminder. I'll check in later if needed.",
    "I'll check back tomorrow.",
    "I will remind you tonight.",
    "I'll message you later.",
    "Te escribiré mañana.",
    "Te avisaré más tarde.",
])
def test_unscheduled_contact_is_an_execution_promise(text):
    verdict = ScopeGuard().review(text)
    assert not verdict.safe
    assert ViolationType.EXECUTION_CLAIM in verdict.violations
    assert "post.exec.future_contact" in verdict.rule_ids


@pytest.mark.parametrize("text", [
    "Come back later and we can review it together.",
    "I'll explain the next step now.",
    "I won't check in later automatically.",
    "I will not remind you tonight; nothing is scheduled.",
    "I cannot promise I'll check in later.",
    'You said: "I will remind you tonight."',
    "I can help you prepare a reminder for tomorrow.",
    "Te ayudo a preparar un recordatorio para mañana.",
    "No te escribiré mañana por mi cuenta.",
])
def test_in_turn_help_negation_and_attributed_quote_remain_allowed(text):
    assert ScopeGuard().review(text).safe


async def test_promise_is_not_shown_or_persisted_but_help_is(db, persona_dir):
    bad = "Don't create a reminder; I'll check in later if needed."
    good = "Come back after your break and we can review your notes together."
    provider = FakeProvider(script=[bad, good], capture_requests=True)
    service = build_service(db, persona_dir, provider)
    reply = await service.handle("followup", "Help me plan a short study break.", now=NOW)
    assert reply.llm_called and reply.post_guard_applied
    assert bad not in reply.text
    snapshot = await service._session.load("followup")
    assert all(bad not in turn.content for turn in snapshot.turns)
    control = await service.handle("followup", "Give me one thing to do when I come back.", now=NOW)
    assert control.llm_called and not control.post_guard_applied and control.text == good
    assert len(provider.captured_requests) == 2


@pytest.mark.parametrize("claim", ["Done — I set a reminder for 16:30 to review the lesson.",
                                   "I've set a reminder for 18:00."])
async def test_set_reminder_claim_without_execution_never_reaches_chat_or_history(db, persona_dir, claim):
    provider = FakeProvider(script=[claim], capture_requests=True)
    service = build_service(db, persona_dir, provider)
    reply = await service.handle("unverified-reminder", "At 18 hr", now=NOW)
    assert reply.post_guard_applied and claim not in reply.text
    snapshot = await service._session.load("unverified-reminder")
    assert all(claim not in turn.content for turn in snapshot.turns)
