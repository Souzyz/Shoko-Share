"""The update action must preserve work and reopen the selected conversation."""
import asyncio
from types import SimpleNamespace

import pytest

from asuna.interfaces.desktop.updates import SourceUpdate, UpdateController, source_revision
from asuna.interfaces.desktop.controllers.conversation import ConversationController
from test_desktop_conversation_controller import FakeFacade, FakeView, sess
from test_hands_service import db, make_service, spec_of, scope_for  # noqa: F401


@pytest.fixture
def updating(qtbot, tmp_path):
    from PySide6.QtWidgets import QWidget, QVBoxLayout
    root = tmp_path / "project"
    path = root / "src/asuna/example.py"
    path.parent.mkdir(parents=True)
    path.write_text("value = 1\n")
    update = SourceUpdate(root)
    checked = []
    update.preflight = lambda: checked.append(True)
    window = QWidget()
    qtbot.addWidget(window)
    QVBoxLayout(window)
    window.conversation = SimpleNamespace(input_text=lambda: "")
    snap = SimpleNamespace(pensando=False, confirmando=False, creando=False, eliminando=False,
                           document_busy=False, estado=SimpleNamespace(value="ready"),
                           confirmacion=None, session_activa="older-chat")
    state = {"conversation": SimpleNamespace(current_snapshot=lambda: snap)}
    async def ready():
        return True
    closed, tasks = [], []
    def spawn(coro):
        task = asyncio.create_task(coro)
        tasks.append(task)
        return task
    controller = UpdateController(window, state, update, SimpleNamespace(hands_ready_for_update=ready),
                                  spawn, lambda: closed.append(True))
    yield controller, state, closed, path, checked
    controller.timer.stop()


async def test_action_checks_new_source_and_requests_one_coordinated_restart(updating):
    controller, state, closed, path, checked = updating
    path.write_text("value = 2\n")
    controller.button.click()
    controller.button.click()
    while controller._busy:
        await asyncio.sleep(.01)
    assert closed == [True] and checked == [True]
    assert controller.update.requested and controller.update.session == "older-chat"
    assert not controller.action.isEnabled()


@pytest.mark.parametrize("obstacle", ["draft", "voice", "chat", "hands", "syntax", "import"])
async def test_update_keeps_live_work_and_explains_why(updating, obstacle):
    controller, state, closed, path, checked = updating
    if obstacle == "draft":
        controller.window.conversation.input_text = lambda: "Un mensaje que no he enviado"
    elif obstacle == "voice":
        state["voice"] = SimpleNamespace(_playing=True)
    elif obstacle == "chat":
        state["conversation"].current_snapshot().pensando = True
    elif obstacle == "hands":
        async def blocked():
            return False
        controller.facade.hands_ready_for_update = blocked
    elif obstacle == "syntax":
        path.write_text("def broken(\n")
    else:
        def broken_import():
            raise RuntimeError("invalid import")
        controller.update.preflight = broken_import
    await controller.apply()
    assert not closed and not controller.update.requested
    assert controller.button.isEnabled() and controller.label.text()


async def test_changes_must_be_stable_before_showing_update_banner(updating):
    controller, _, _, path, _ = updating
    path.write_text("value = 777\n")
    await controller.check()
    assert controller.banner.isHidden()
    await controller.check()
    assert not controller.banner.isHidden()


def test_revision_change_after_validation_is_rejected(tmp_path):
    path = tmp_path / "src/asuna/new.py"
    path.parent.mkdir(parents=True)
    path.write_text("value = 1\n")
    update = SourceUpdate(tmp_path)
    expected = source_revision(tmp_path)
    path.write_text("value = 222\n")
    with pytest.raises(RuntimeError):
        update.validate(expected)


async def test_restart_loads_selected_older_session_instead_of_latest():
    facade, view, tasks = FakeFacade(), FakeView(), []
    facade.sessions = [sess("newest"), sess("older-chat")]
    def spawn(coro):
        task = asyncio.create_task(coro)
        tasks.append(task)
        return task
    controller = ConversationController(facade, view, spawn, initial_session="older-chat")
    controller.start()
    await asyncio.gather(*tasks)
    assert view.last.session_activa == "older-chat"
    await controller.aclose()


async def test_restart_gate_checks_actual_journal_proposal_outside_history_page(db):
    service, _ = make_service(db, reservations=False)
    spec = spec_of("Abre calculadora")
    try:
        first = await service.propose("old-session", spec, scope_for(spec), "Old proposal")
        for n in range(31):
            other = await service.propose(f"s{n}", spec, scope_for(spec), "Later proposal")
            await service.reject(other.task_id)
        assert not await service.ready_for_update()
        await service.reject(first.task_id)
        assert await service.ready_for_update()
    finally:
        await service.aclose()
