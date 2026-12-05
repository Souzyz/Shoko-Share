"""Controles productivos de Manos: navegación, errores y órdenes desde historial."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

from PySide6.QtCore import Qt

from test_hands_desktop import dto, make, settle, window  # noqa: F401


async def test_switching_chat_discards_the_pinned_task_id(qtbot, window):
    controller, facade, tasks = make(window)
    try:
        controller._task_id = "old-task"
        controller._session = "old-chat"
        controller._on_snapshot(SimpleNamespace(session_activa="new-chat"))
        assert controller._task_id is None
        await settle(qtbot, tasks)
    finally:
        await controller.aclose()


async def test_failed_control_is_visible_and_repeated_clicks_are_coalesced(qtbot, window):
    controller, facade, tasks = make(window)
    gate = asyncio.Event()
    calls = []
    async def unavailable(*args):
        calls.append(args)
        await gate.wait()
        return "unavailable"
    facade.hands_command = unavailable
    controller.apply(dto("proposed"))
    try:
        controller.command("accept")
        controller.command("accept")
        await asyncio.sleep(0)
        assert len(calls) == 1
        assert not controller.panel.primary.isEnabled()
        gate.set()
        await asyncio.gather(*tasks)
        assert "cambió" in controller.panel.feedback.text()
        assert controller.panel.primary.isEnabled()
    finally:
        gate.set()
        await controller.aclose()


async def test_history_decision_uses_the_selected_task_and_question(qtbot, window):
    controller, facade, tasks = make(window)
    older = dto("needs_intervention", tarea_id="b" * 32, tipo_pregunta="permission", pregunta_id="q-history")
    controller.apply(dto("completed"))
    try:
        controller._center_command("deny", older)
        await asyncio.gather(*tasks)
        assert ("deny", "b" * 32) in facade.commands
        assert facade.escalations[-1] == "q-history"
    finally:
        await controller.aclose()


async def test_stale_history_stop_does_not_stop_the_new_active_task(qtbot, window):
    controller, facade, tasks = make(window)
    controller.apply(dto("working"))
    try:
        controller._center_command("stop", dto("working", tarea_id="b" * 32))
        await asyncio.gather(*tasks)
        assert ("stop", "b" * 32) in facade.commands
        assert facade.emergency == 0
    finally:
        await controller.aclose()


def test_center_prepares_parseable_project_requests_without_executing(qtbot):
    from asuna.interfaces.desktop.hands_center import HandsCenter
    from asuna.hands.intent import parse
    center = HandsCenter()
    qtbot.addWidget(center)
    drafts = []
    center.draft_requested.connect(drafts.append)
    center.folder.setText(r"C:\Proyectos\Mi proyecto")
    for choice in range(1, 7):
        center.kind.setCurrentIndex(choice)
        center.prepare.click()
        request = parse(drafts[-1])
        assert request is not None and request.spec is not None, drafts[-1]
    assert len(drafts) == 6


def test_draft_preparation_preserves_existing_user_text(qtbot, window):
    view = window.conversation
    view._input.setPlainText("Mi mensaje sin terminar")
    assert not view.prepare_hands_draft("Abre la calculadora")
    assert view._input.toPlainText() == "Mi mensaje sin terminar"
    view.clear_input()
    sent = []
    view.send_requested.connect(sent.append)
    assert view.prepare_hands_draft("Abre la calculadora")
    assert not sent and view._input.toPlainText() == "Abre la calculadora"
