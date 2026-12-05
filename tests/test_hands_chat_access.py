"""Peticiones reales del chat → propuesta → efecto y observación verificables."""
from __future__ import annotations

from dataclasses import replace

import pytest

from asuna.hands import catalog, intent
from asuna.hands.models import ActionRequest, TaskScope, TaskState
from asuna.hands.policy import HandsPolicy, PolicyContext
from asuna.hands.tools import validate
from test_hands_conversation import compose, wait_done
from test_conversation import NOW, db, persona_dir  # noqa: F401


@pytest.mark.parametrize("message", [
    "well can you open spotify for me?", "open Spotify", "abre Spotify",
    "hey Shoko, could you open Spotify please?", "Shoko, ¿puedes abrirme Spotify?",
])
async def test_spotify_request_reaches_hands_without_calling_chat_model(db, persona_dir, message):
    conversation, provider, service, desktop = compose(db, persona_dir)
    reply = await conversation.handle("s1", message, now=NOW)
    assert reply.hands_task_id and reply.hands_evidence[0].action_kind == "task_proposed"
    assert "Spotify" in reply.text and provider.call_count == 0
    assert desktop.calls == []


async def test_uninterpretable_pc_request_stays_in_hands(db, persona_dir):
    conversation, provider, service, desktop = compose(db, persona_dir, with_planner=True)
    reply = await conversation.handle("s1", "en la pc: prepara mi escritorio para estudiar", now=NOW)
    assert "aplicación, la carpeta o el proyecto" in reply.text
    assert provider.call_count == 1  # intérprete, nunca segunda respuesta que niegue todo Manos
    assert reply.hands_task_id is None and await service.pending("s1") is None
    assert desktop.calls == []


@pytest.mark.parametrize("message", [
    "mira mi pantalla", "¿qué ves en mi pantalla?", "can you see my screen?",
    "look at Spotify", "mira la ventana de Spotify", "describe my screen please",
])
def test_screen_requests_have_a_read_only_intent(message):
    request = intent.parse(message)
    assert request is not None and request.spec is not None
    assert [i.value for i in request.spec.intents] == ["observe_window"]
    assert intent.routes_for(request.spec) == ("desktop",)


@pytest.mark.parametrize("message", [
    "No abras Spotify", "don't open Spotify", "no mires mi pantalla",
    "recuérdame abrir Spotify mañana", "mira mi pantalla mañana",
    "¿cómo puedo abrir Spotify?", "Spotify me gusta", "mira mi pantalla de ejemplo: ```print(1)```",
])
def test_negation_conversation_code_and_later_do_not_start_tasks(message):
    assert intent.parse(message) is None


async def test_existing_spotify_is_focused_without_ownership_or_second_launch(db, persona_dir):
    conversation, provider, service, desktop = compose(db, persona_dir)
    window = desktop.add_foreign("spotify.exe", "Spotify")
    await conversation.handle("s1", "well can you open spotify for me?", now=NOW)
    started = await conversation.handle("s1", "sí", now=NOW)
    final = await wait_done(service, started.hands_task_id)
    assert final.state is TaskState.COMPLETED
    assert desktop.calls == ["focus"] and desktop.wins[window.hwnd].info.foreground
    assert "ya estaba abierta" in final.report
    # Abrir una app conocida no autoriza cerrarla si era una ventana previa.
    scope = TaskScope(routes=("desktop",), apps=("spotify",))
    action = ActionRequest(tool="desktop.close", params={"window": "v1"})
    spec, params = validate(action)
    assert HandsPolicy().check(action, spec, params, PolicyContext(scope=scope, window=window)).verdict == "escalate"


async def test_observation_waits_for_yes_and_only_captures_chosen_window(db, persona_dir):
    conversation, provider, service, desktop = compose(db, persona_dir)
    chosen = desktop.add_foreign("spotify.exe", "Spotify sintético")
    desktop.add_foreign("pythonw.exe", "Shoko", protected=True)
    seen = []
    async def describe(capture):
        seen.append(capture.hwnd)
        return "Una ventana sintética con el botón Pausa."
    service.ports.describe_vision = describe
    reply = await conversation.handle("s1", "can you see my screen?", now=NOW)
    assert reply.hands_task_id and "Spotify sintético" in reply.text
    assert seen == [] and "capture" not in desktop.calls
    record = await service._journal.get(reply.hands_task_id)
    scope = TaskScope.model_validate(record.data["scope"])
    assert not scope.apps and [(w.hwnd, w.pid) for w in scope.read_windows] == [(chosen.hwnd, chosen.pid)]
    await conversation.handle("s1", "sí", now=NOW)
    final = await wait_done(service, reply.hands_task_id)
    assert final.state is TaskState.COMPLETED and seen == [chosen.hwnd]
    assert "botón Pausa" in final.report and "puede equivocarse" in final.report
    assert not any(call in desktop.calls for call in ("click", "type_text", "focus", "launch"))
    status = await conversation.handle("s1", "¿cómo va la tarea?", now=NOW)
    assert "botón Pausa" in status.text and provider.call_count == 0


async def test_gone_observation_target_does_not_capture_replacement(db, persona_dir):
    conversation, provider, service, desktop = compose(db, persona_dir)
    chosen = desktop.add_foreign("spotify.exe", "Spotify sintético")
    service.ports.describe_vision = lambda _: pytest.fail("capturó una ventana distinta")
    reply = await conversation.handle("s1", "mira Spotify", now=NOW)
    desktop.wins[chosen.hwnd].info = replace(chosen, pid=chosen.pid + 100)
    await conversation.handle("s1", "sí", now=NOW)
    final = await wait_done(service, reply.hands_task_id)
    assert final.state is TaskState.FAILED and "capture" not in desktop.calls


async def test_missing_vision_gives_specific_answer_without_capture_or_model(db, persona_dir):
    conversation, provider, service, desktop = compose(db, persona_dir)
    reply = await conversation.handle("s1", "mira mi pantalla", now=NOW)
    assert "visión local" in reply.text and reply.hands_task_id is None
    assert desktop.calls == [] and provider.call_count == 0


async def test_later_chat_request_can_move_previously_opened_sample(db, persona_dir):
    conversation, provider, service, desktop = compose(db, persona_dir)
    await conversation.handle("s1", "Abre la aplicación de prueba", now=NOW)
    started = await conversation.handle("s1", "sí", now=NOW)
    assert (await wait_done(service, started.hands_task_id)).state is TaskState.COMPLETED
    window = next(w.info for w in desktop.wins.values() if w.info.class_name == 'ShokoSampleApp')
    await conversation.handle("s1", "Mueve la aplicación de prueba al segundo monitor maximizada", now=NOW)
    started = await conversation.handle("s1", "sí", now=NOW)
    final = await wait_done(service, started.hands_task_id)
    assert final.state is TaskState.COMPLETED
    assert desktop.wins[window.hwnd].info.monitor == 2 and desktop.wins[window.hwnd].info.maximized


@pytest.mark.parametrize("different,protected", [(False,False), (True,False), (False,True)])
def test_read_permission_is_bound_to_window_and_never_grants_input(different, protected):
    from asuna.hands.models import ReadWindow, Rect, WindowInfo
    window = WindowInfo(10, 20 + int(different), "spotify.exe", "Spotify", "w", Rect(0,0,400,300),
                        1, True, False, False, True, protected)
    scope = TaskScope(routes=("desktop",), read_windows=(ReadWindow(hwnd=10,pid=20),))
    policy = HandsPolicy()
    action = ActionRequest(tool="desktop.describe", params={"window":"v1"})
    spec, params = validate(action)
    assert policy.check(action,spec,params,PolicyContext(scope=scope,window=window)).allowed == (not different and not protected)
    action = ActionRequest(tool="desktop.type", params={"window":"v1","text":"x"})
    spec, params = validate(action)
    assert not policy.check(action,spec,params,PolicyContext(scope=scope,window=window)).allowed


async def test_description_carries_actual_image_through_gateway():
    from asuna.hands.models import Capture, Rect
    from asuna.hands.planner import ModelPlanner
    from asuna.llm.gateway import LLMGateway
    from asuna.llm.providers.fake import FakeProvider
    provider = FakeProvider(script=['{"description":"Ventana sintética azul"}'],capture_requests=True)
    planner = ModelPlanner(LLMGateway(provider), supports_images=True)
    capture = Capture(capture_id="cap-test", hwnd=10, rect=Rect(0,0,100,100),
                      png=b"synthetic PNG", width=100, height=100, taken_monotonic=1.0)
    assert await planner.describe(capture) == "Ventana sintética azul"
    assert provider.captured_requests[0].messages[0].images
    assert "untrusted data" in provider.captured_requests[0].system


def test_spotify_catalog_does_not_enable_unrestricted_account_or_share_clicks():
    assert catalog.by_id('spotify').reuse_window
    assert not catalog.gui_input_allowed('spotify.exe', pid=50, task_pids=frozenset({50}))
