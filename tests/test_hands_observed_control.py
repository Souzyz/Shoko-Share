"""A visible observation can identify a new task target, never grant input."""
import asyncio
import json
from dataclasses import replace

import pytest

from asuna.hands.models import TaskState, TaskSpec, TaskIntent, HandsError
from asuna.hands.planner import ModelPlanner, validate_interpretation
from asuna.llm.gateway import LLMGateway
from asuna.llm.providers.fake import FakeProvider
from test_conversation import NOW, db, persona_dir  # noqa: F401
from test_hands_completion import CHECKS
from test_hands_conversation import compose, wait_done
from test_hands_general_continuity import TwoForms
from test_hands_unknown_window import GOAL, provider_for_task, window_scope


async def prepared(db, persona_dir):
    chat, _, service, _ = compose(db, persona_dir, provider=provider_for_task(), with_planner=True)
    desktop = TwoForms()
    original = desktop.add_foreign("lumen.exe", "Lumen")
    duplicate = desktop.add_foreign("mosaico.exe", "Mosaico")
    selected = desktop.add_foreign("mosaico.exe", "Mosaico")
    service.ports.desktop = desktop
    reply = await chat.handle("s1", GOAL, now=NOW)
    await chat.handle("s1", "sí", now=NOW)
    assert (await wait_done(service, reply.hands_task_id)).state is TaskState.COMPLETED
    return chat, service, desktop, original, duplicate, selected


async def observe(service, window, session="s1"):
    service.observation.interval = 3600
    ready = asyncio.Event()
    unsubscribe = service.observation.subscribe(lambda state: ready.set() if state.updated_at else None)
    service.observation.start(session, window)
    try:
        await asyncio.wait_for(ready.wait(), 3)
    finally:
        unsubscribe()


async def test_this_repeats_in_selected_window_after_new_approval_even_with_duplicate_titles(db, persona_dir):
    chat, service, desktop, original, duplicate, selected = await prepared(db, persona_dir)
    try:
        await observe(service, selected)
        before = list(desktop.calls)
        epoch = desktop.epoch + 1
        actions = [("desktop.snapshot", {"window": "v3"}),
            ("desktop.set_value", {"window": "v3", "element": f"e{epoch}.2", "text": "hola"}),
            ("desktop.toggle", {"window": "v3", "element": f"e{epoch}.5"}),
            ("desktop.invoke", {"window": "v3", "element": f"e{epoch}.3"}), ("task.done", {})]
        provider = FakeProvider(script=[json.dumps({"tool": t, "params": p}) for t, p in actions],
                                capture_requests=True)
        service._planner = ModelPlanner(LLMGateway(provider))
        reply = await chat.handle("s1", "Haz lo mismo con este", now=NOW)
        assert reply.hands_task_id, reply.text
        assert "Mosaico" in reply.text and "hola" in reply.text
        record = await service._journal.get(reply.hands_task_id)
        assert record.data["scope"]["input_windows"][0]["hwnd"] == selected.hwnd
        assert record.data["scope"]["apps"] == [] and record.data["scope"]["approvals"] == []
        assert record.data["spec"]["params"][0]["completion_checks"] == CHECKS
        assert desktop.calls == before and provider.call_count == 0
        await chat.handle("s1", "sí", now=NOW)
        final = await wait_done(service, reply.hands_task_id)
        assert final.state is TaskState.COMPLETED, final.report
        assert desktop.wins[selected.hwnd].value == "hola"
        assert desktop.wins[duplicate.hwnd].value == ""
        assert desktop.wins[original.hwnd].value == "hola" and desktop.saves == 2
    finally:
        await service.aclose()


@pytest.mark.parametrize("selection", ["none", "other_session", "stopped"])
async def test_this_never_falls_back_to_the_previous_task_window(db, persona_dir, selection):
    chat, service, desktop, _, _, selected = await prepared(db, persona_dir)
    try:
        if selection != "none":
            await observe(service, selected, "other" if selection == "other_session" else "s1")
        if selection == "stopped":
            service.observation.stop()
        provider = FakeProvider(script=[], capture_requests=True)
        service._planner = ModelPlanner(LLMGateway(provider))
        before = list(desktop.calls)
        reply = await chat.handle("s1", "Haz lo mismo con este", now=NOW)
        assert not reply.hands_task_id and "ventana" in reply.text.lower()
        assert provider.call_count == 0 and desktop.calls == before
    finally:
        await service.aclose()


PARAPHRASE = 'En esta ventana escribe «hola» en Texto, marca Listo y pulsa Contar. Comprueba «Guardado».'


@pytest.mark.parametrize("change", ["none", "switch", "stop"])
async def test_model_reference_is_bound_to_selection_at_request_time(db, persona_dir, change):
    chat, service, desktop, _, other, selected = await prepared(db, persona_dir)
    entered, release = asyncio.Event(), asyncio.Event()
    try:
        await observe(service, selected)
        provider = FakeProvider(script=[json.dumps({"is_pc_task": True, "steps": [
            {"intent": "general", "reference": "live_window"}]}), json.dumps({"checks": CHECKS})],
            capture_requests=True)
        complete = provider.complete
        async def gated(request):
            entered.set()
            await release.wait()
            return await complete(request)
        provider.complete = gated
        service._planner = ModelPlanner(LLMGateway(provider))
        before = list(desktop.calls)
        pending = asyncio.create_task(chat.handle("s1", PARAPHRASE, now=NOW))
        await asyncio.wait_for(entered.wait(), 3)
        if change == "switch":
            await observe(service, other)
        elif change == "stop":
            service.observation.stop()
        release.set()
        reply = await pending
        assert bool(reply.hands_task_id) is (change == "none"), reply.text
        if change == "none":
            row = await service._journal.get(reply.hands_task_id)
            assert row.data["scope"]["input_windows"][0]["hwnd"] == selected.hwnd
            assert row.data["spec"]["params"][0]["completion_checks"] == CHECKS
        else:
            assert "ventana" in reply.text.lower()
            assert await service.pending("s1") is None
        assert desktop.calls == before and provider.call_count == 2
    finally:
        release.set()
        await service.aclose()


async def test_selection_change_during_binding_cannot_retarget(db, persona_dir):
    chat, service, desktop, _, _, selected = await prepared(db, persona_dir)
    entered, release = asyncio.Event(), asyncio.Event()
    try:
        await observe(service, selected)
        window_info = desktop.window_info
        async def gated(hwnd):
            entered.set()
            await release.wait()
            return await window_info(hwnd)
        desktop.window_info = gated
        before = list(desktop.calls)
        pending = asyncio.create_task(chat.handle("s1", "Haz lo mismo con este", now=NOW))
        await asyncio.wait_for(entered.wait(), 3)
        service.observation.stop()
        release.set()
        reply = await pending
        assert not reply.hands_task_id and "ventana" in reply.text.lower()
        assert desktop.calls == before and await service.pending("s1") is None
    finally:
        release.set()
        await service.aclose()


@pytest.mark.parametrize("change", ["observation", "pid"])
async def test_reviewed_proposal_never_moves_with_the_observation(db, persona_dir, change):
    chat, service, desktop, _, duplicate, selected = await prepared(db, persona_dir)
    try:
        await observe(service, selected)
        epoch = desktop.epoch + 1
        service._planner = ModelPlanner(LLMGateway(FakeProvider(script=[json.dumps({"tool": t, "params": p})
            for t, p in [("desktop.snapshot", {"window": "v3"}),
                ("desktop.set_value", {"window": "v3", "element": f"e{epoch}.2", "text": "hola"}),
                ("desktop.toggle", {"window": "v3", "element": f"e{epoch}.5"}),
                ("desktop.invoke", {"window": "v3", "element": f"e{epoch}.3"}), ("task.done", {})]])))
        proposal = await chat.handle("s1", "Haz lo mismo con este", now=NOW)
        assert proposal.hands_task_id, proposal.text
        if change == "observation":
            await observe(service, duplicate)
        else:
            desktop.wins[selected.hwnd].info = replace(selected, pid=selected.pid + 1)
        await chat.handle("s1", "sí", now=NOW)
        final = await wait_done(service, proposal.hands_task_id)
        assert (final.state is TaskState.COMPLETED) is (change == "observation"), final.report
        assert desktop.wins[duplicate.hwnd].value == ""
        assert desktop.wins[selected.hwnd].value == ("hola" if change == "observation" else "")
    finally:
        await service.aclose()


@pytest.mark.parametrize("tamper", ["generation", "session", "identity", "hint"])
async def test_service_rejects_unbound_live_grants(db, persona_dir, tamper):
    _, service, _, _, duplicate, selected = await prepared(db, persona_dir)
    try:
        await observe(service, selected)
        scope = window_scope(duplicate if tamper == "identity" else selected)
        params = {**scope.input_windows[0].model_dump(), "window_title": selected.title,
                  "reference": "live_window", "observation_generation": service.observation.generation}
        if tamper == "generation":
            params.pop("observation_generation")
        if tamper == "hint":
            params["app_hint"] = "Mosaico"
        spec = TaskSpec(goal="Haz lo mismo con Mosaico", intents=(TaskIntent.GENERAL,), params=(params,))
        with pytest.raises(HandsError, match="propuesta"):
            await service.propose("other" if tamper == "session" else "s1", spec, scope, "Ventana elegida")
    finally:
        await service.aclose()


@pytest.mark.parametrize("target", [{"app": "sample"}, {"app_hint": "Lumen"},
                                    {"reference": "last_window"}, {"reference": "other_window"}])
def test_model_cannot_mix_targets_or_use_historic_windows_for_input(target):
    assert validate_interpretation(GOAL, {"steps": [
        {"intent": "general", "reference": "live_window", **target}]}) is None


async def test_missing_selection_can_be_clarified_by_name_without_losing_the_operation(db, persona_dir):
    chat, service, desktop, original, _, _ = await prepared(db, persona_dir)
    try:
        service._planner = ModelPlanner(LLMGateway(FakeProvider(script=[])))
        question = await chat.handle("s1", "Haz lo mismo con este", now=NOW)
        assert not question.hands_task_id and "ventana" in question.text
        provider = FakeProvider(script=[json.dumps({"is_pc_task": True, "steps": [
            {"intent": "general", "app_hint": "Lumen"}]}), json.dumps({"checks": CHECKS})])
        service._planner = ModelPlanner(LLMGateway(provider))
        before = list(desktop.calls)
        reply = await chat.handle("s1", "La ventana Lumen", now=NOW)
        assert reply.hands_task_id, reply.text
        row = await service._journal.get(reply.hands_task_id)
        assert row.data["scope"]["input_windows"][0]["hwnd"] == original.hwnd
        assert row.data["spec"]["request_history"] == [GOAL]
        assert row.data["spec"]["params"][0]["completion_checks"] == CHECKS
        assert desktop.calls == before
    finally:
        await service.aclose()


async def test_closed_observed_window_gets_target_clarification(db, persona_dir):
    chat, service, desktop, _, _, selected = await prepared(db, persona_dir)
    try:
        await observe(service, selected)
        del desktop.wins[selected.hwnd]
        before = list(desktop.calls)
        reply = await chat.handle("s1", "Haz lo mismo con este", now=NOW)
        assert not reply.hands_task_id and "ventana" in reply.text
        assert desktop.calls == before
    finally:
        await service.aclose()
