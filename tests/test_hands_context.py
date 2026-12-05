"""Contexto entre turnos por ConversationService real, con ventanas ficticias."""
from __future__ import annotations

from dataclasses import replace
from datetime import timedelta

import pytest

from asuna.hands.context import parse_followup
from asuna.hands.models import TaskState
from hands_fakes import MON2
from test_hands_conversation import compose, wait_done
from test_conversation import NOW, db, persona_dir  # noqa: F401


@pytest.fixture(autouse=True)
def fast_guard(monkeypatch):
    monkeypatch.setattr("asuna.hands.runner.GUARD_GRACE_S", 0)


async def open_sample(conversation, service, desktop, *, monitor=1):
    text = "Abre la aplicación de prueba"
    if monitor == 2:
        text += " y ponla en el segundo monitor"
    proposal = await conversation.handle("s1", text, now=NOW)
    assert proposal.hands_task_id
    await conversation.handle("s1", "sí", now=NOW)
    final = await wait_done(service, proposal.hands_task_id)
    assert final.state is TaskState.COMPLETED, final.report
    return next(w.info for w in desktop.wins.values() if w.info.class_name == "ShokoSampleApp")


@pytest.mark.parametrize("text", ["ponla en el otro monitor", "move it to the other monitor",
                                  "mueve esa ventana al otro monitor"])
@pytest.mark.parametrize("initial", [1, 2])
async def test_chat_followup_moves_exact_previous_window_to_relative_monitor(db, persona_dir, text, initial):
    conversation, provider, service, desktop = compose(db, persona_dir)
    chosen = await open_sample(conversation, service, desktop, monitor=initial)
    other = desktop.add_foreign("notepad.exe", "Ventana que el usuario está usando", monitor=initial)
    await desktop.focus(other.hwnd, other.pid)
    before = list(desktop.calls)
    reply = await conversation.handle("s1", text, now=NOW)
    assert reply.hands_task_id and "Aplicación de prueba de Shoko" in reply.text
    assert f"monitor {3 - initial}" in reply.text
    assert desktop.calls == before  # preparar la referencia no mueve nada
    await conversation.handle("s1", "sí", now=NOW)
    final = await wait_done(service, reply.hands_task_id)
    assert final.state is TaskState.COMPLETED, final.report
    assert desktop.wins[chosen.hwnd].info.monitor == 3 - initial
    assert desktop.wins[other.hwnd].info.monitor == initial
    assert provider.call_count == 0
    from asuna.interfaces.presentation.hands_dtos import dto_from_snapshot
    dto = dto_from_snapshot(final)
    assert "Aplicación de prueba de Shoko" in dto.referencia
    assert f"monitor {3 - initial}" in dto.referencia and dto.referencia_hora


async def test_explicit_other_monitor_uses_actual_origin_even_without_prior_task(db, persona_dir):
    conversation, provider, service, desktop = compose(db, persona_dir)
    spotify = desktop.add_foreign("spotify.exe", "Spotify", monitor=2)
    proposal = await conversation.handle("s1", "mueve Spotify al otro monitor", now=NOW)
    assert proposal.hands_task_id and "otro monitor" in proposal.text
    await conversation.handle("s1", "sí", now=NOW)
    final = await wait_done(service, proposal.hands_task_id)
    assert final.state is TaskState.COMPLETED
    assert desktop.wins[spotify.hwnd].info.monitor == 1 and provider.call_count == 0


@pytest.mark.parametrize("cause", ["missing", "session", "expired", "multiple"])
async def test_reference_needs_recent_unique_context_from_same_session(db, persona_dir, cause):
    conversation, provider, service, desktop = compose(db, persona_dir)
    if cause != "missing":
        if cause == "multiple":
            proposal = await conversation.handle("s1", "abre la aplicación de prueba y abre el bloc de notas", now=NOW)
            await conversation.handle("s1", "sí", now=NOW)
            assert (await wait_done(service, proposal.hands_task_id)).state is TaskState.COMPLETED
        else:
            await open_sample(conversation, service, desktop)
    if cause == "expired":
        later = service.now() + timedelta(minutes=16)
        service._clock = lambda: later
    session_id = "s2" if cause == "session" else "s1"
    before = list(desktop.calls)
    reply = await conversation.handle(session_id, "ponla en el otro monitor", now=NOW)
    assert not reply.hands_task_id and "Dime qué aplicación" in reply.text
    assert await service.pending(session_id) is None
    assert desktop.calls == before and provider.call_count == 0


@pytest.mark.parametrize("change", ["closed", "pid", "app_pid", "process", "class_name", "protected"])
@pytest.mark.parametrize("when", ["before_proposal", "after_proposal"])
async def test_changed_identity_never_moves_replacement(db, persona_dir, change, when):
    conversation, provider, service, desktop = compose(db, persona_dir)
    chosen = await open_sample(conversation, service, desktop)
    reply = None
    if when == "after_proposal":
        reply = await conversation.handle("s1", "ponla en el otro monitor", now=NOW)
        assert reply.hands_task_id
    if change == "closed":
        del desktop.wins[chosen.hwnd]
        desktop.add_foreign("notepad.exe", "Reemplazo")
    else:
        values = {"pid": chosen.pid + 100, "app_pid": chosen.pid + 200,
                  "process": "another.exe", "class_name": "AnotherWindow", "protected": True}
        desktop.wins[chosen.hwnd].info = replace(chosen, **{change: values[change]})
    before = list(desktop.calls)
    if when == "before_proposal":
        reply = await conversation.handle("s1", "ponla en el otro monitor", now=NOW)
        assert not reply.hands_task_id and "cerró o cambió" in reply.text
    else:
        await conversation.handle("s1", "sí", now=NOW)
        final = await wait_done(service, reply.hands_task_id)
        assert final.state is TaskState.FAILED, final.report
    assert desktop.calls == before and provider.call_count == 0


async def test_followup_observation_reads_exact_window_after_focus_changes(db, persona_dir):
    conversation, provider, service, desktop = compose(db, persona_dir)
    chosen = await open_sample(conversation, service, desktop)
    other = desktop.add_foreign("notepad.exe", "Documento distinto")
    await desktop.focus(other.hwnd, other.pid)
    seen = []
    async def describe(capture):
        seen.append(capture.hwnd)
        return "Ventana de prueba ficticia."
    service.ports.describe_vision = describe
    proposal = await conversation.handle("s1", "mira esa ventana", now=NOW)
    assert proposal.hands_task_id and "Aplicación de prueba de Shoko" in proposal.text
    assert seen == []
    await conversation.handle("s1", "sí", now=NOW)
    final = await wait_done(service, proposal.hands_task_id)
    assert final.state is TaskState.COMPLETED and seen == [chosen.hwnd]
    assert provider.call_count == 0


@pytest.mark.parametrize("change", ["pid", "app_pid", "process", "class_name", "protected"])
async def test_identity_change_between_preflight_and_effect_is_rechecked(db, persona_dir, monkeypatch, change):
    conversation, provider, service, desktop = compose(db, persona_dir)
    chosen = await open_sample(conversation, service, desktop)
    proposal = await conversation.handle("s1", "ponla en el otro monitor", now=NOW)
    assert proposal.hands_task_id
    original = desktop.window_info
    observed = 0
    async def changing(hwnd):
        nonlocal observed
        window = await original(hwnd)
        observed += 1
        if observed == 1:
            values = {"pid": chosen.pid + 100, "app_pid": chosen.pid + 200,
                      "process": "replacement.exe", "class_name": "Replacement", "protected": True}
            desktop.wins[chosen.hwnd].info = replace(window, **{change: values[change]})
        return window
    monkeypatch.setattr(desktop, "window_info", changing)
    before = list(desktop.calls)
    await conversation.handle("s1", "sí", now=NOW)
    final = await wait_done(service, proposal.hands_task_id)
    assert observed >= 2 and final.state is TaskState.FAILED
    assert desktop.calls == before and provider.call_count == 0


@pytest.mark.parametrize("monitors", [1, 3])
async def test_other_monitor_ambiguity_does_not_start_task(db, persona_dir, monitors):
    conversation, provider, service, desktop = compose(db, persona_dir)
    await open_sample(conversation, service, desktop)
    desktop._monitors = desktop._monitors[:1] if monitors == 1 else (*desktop._monitors, replace(MON2, index=3))
    before = list(desktop.calls)
    reply = await conversation.handle("s1", "ponla en el otro monitor", now=NOW)
    assert not reply.hands_task_id and "número del monitor" in reply.text
    assert desktop.calls == before and provider.call_count == 0


async def test_screen_observation_does_not_choose_first_background_window(db, persona_dir):
    conversation, provider, service, desktop = compose(db, persona_dir)
    first = desktop.add_foreign("notepad.exe", "Primer documento")
    second = desktop.add_foreign("spotify.exe", "Spotify")
    service.ports.describe_vision = lambda _: pytest.fail("no debe capturar durante propuesta")
    reply = await conversation.handle("s1", "mira mi pantalla", now=NOW)
    assert reply.hands_task_id is None and "varias ventanas" in reply.text
    # Control: una ventana activa inequívoca sí permite preparar la propuesta.
    await desktop.focus(second.hwnd, second.pid)
    reply = await conversation.handle("s1", "mira mi pantalla", now=NOW)
    assert reply.hands_task_id and "Spotify" in reply.text and first.title not in reply.text
    assert desktop.calls == ["focus"] and provider.call_count == 0


@pytest.mark.parametrize("text", ["no la pongas en el otro monitor", "ponla en el otro monitor mañana",
                                  "¿cómo puedo mover esa ventana?", "mi amigo dijo «mira esa ventana»",
                                  "ponlas en el otro monitor", "mira esa ventana y borra todo",
                                  "recuerda que mira esa ventana", "mira esa ventana ```print(1)```"])
def test_followup_parser_does_not_broaden_ambiguous_or_quoted_request(text):
    assert parse_followup(text) is None
