import asyncio
from dataclasses import replace
import pytest

from PySide6.QtWidgets import QComboBox, QPushButton

from asuna.interfaces.desktop.controllers.conversation import ConversationSnapshot, ConversationState
from asuna.interfaces.desktop.main_window import MainWindow
from asuna.interfaces.desktop.observation import ObservationController
from asuna.interfaces.presentation.facade import PresentationFacade
from test_hands_conversation import compose, db, persona_dir  # noqa: F401


@pytest.fixture(autouse=True)
def observation_preferences(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from asuna.interfaces.desktop.observation import observation_settings
    monkeypatch.setattr("asuna.interfaces.desktop.observation.current_locations",
                        lambda: SimpleNamespace(data_dir=tmp_path))
    return observation_settings()


@pytest.mark.parametrize("vision_fails", [False, True])
async def test_live_reading_keeps_pending_vision_visible_until_answer_finishes(qtbot, db, persona_dir, vision_fails):
    from test_hands_live_observation import setup, NOW
    chat, provider, service, desktop = compose(db, persona_dir)
    facade = PresentationFacade.__new__(PresentationFacade)
    facade._hands, facade._closing = service, False
    window = MainWindow()
    qtbot.addWidget(window)
    window.conversation.render(snapshot("s1"))
    controller = ObservationController(window, facade, asyncio.create_task)
    entered, release = asyncio.Event(), asyncio.Event()
    turn = None
    try:
        await setup(service, desktop)
        async def describe(frame):
            entered.set()
            await release.wait()
            if vision_fails:
                raise RuntimeError("fixture vision unavailable")
            return "Una imagen de prueba."
        service.ports.describe_vision = describe
        turn = asyncio.create_task(chat.handle("s1", "Mira mi pantalla", now=NOW))
        await asyncio.wait_for(entered.wait(), 2)
        assert "Interpretando tu pregunta" in controller.overlay.label.text()
        await service.observation.refresh()
        assert "Interpretando tu pregunta" in controller.overlay.label.text()
        assert "Interpretando tu pregunta" in controller.bar.label.text()
        assert controller.overlay.stop.isEnabled()
        release.set()
        await asyncio.wait_for(turn, 2)
        assert "Interpretando" not in controller.overlay.label.text()
        assert "Lectura reciente" in controller.bar.label.text()
        assert service.observation.state.active
    finally:
        release.set()
        if turn is not None:
            await asyncio.gather(turn, return_exceptions=True)
        await controller.aclose()
        await service.aclose()


def snapshot(session):
    return ConversationSnapshot(estado=ConversationState.READY, sesiones=(), session_activa=session,
        turnos=(), confirmacion=None, disponibilidad="disponible", puede_enviar=True, pensando=False, aviso=None)


async def test_window_choice_activates_reading_stop_and_session_switch_revoke(qtbot, db, persona_dir):
    chat, provider, service, desktop = compose(db, persona_dir)
    await desktop.launch("test-editor.exe")
    facade = PresentationFacade.__new__(PresentationFacade)
    facade._hands, facade._closing = service, False
    window = MainWindow()
    qtbot.addWidget(window)
    window.show_conversation_view()
    window.conversation.render(snapshot("s1"))
    jobs = []
    def spawn(coro):
        task = asyncio.create_task(coro)
        jobs.append(task)
        return task
    controller = ObservationController(window, facade, spawn)
    try:
        controller.bar.choose.click()
        await asyncio.gather(*jobs)
        picker = controller.dialog
        choices = picker.findChild(QComboBox)
        activate = next(b for b in picker.findChildren(QPushButton) if b.text() == "Observar esta ventana")
        assert choices.count() == 1 and choices.currentIndex() == -1
        assert not activate.isEnabled() and not service.observation.state.active
        choices.setCurrentIndex(0)
        assert not service.observation.state.active
        activate.click()
        assert service.observation.state.active and controller.overlay.isVisible()
        assert controller.bar.stop.isVisibleTo(controller.bar)
        assert controller.action.isEnabled()
        controller.overlay.stop.click()
        assert not service.observation.state.active and not controller.overlay.isVisible()
        assert not controller.action.isEnabled()
        # No restart or persisted permission is involved in starting again.
        target = (await service.observation.choices())[0]
        facade.observe_start("s1", target)
        window.conversation.render(snapshot("s2"))
        assert not service.observation.state.active and not controller.overlay.isVisible()
        assert service.observation.reference("s1") is None
    finally:
        await controller.aclose()
        await service.aclose()
        await asyncio.gather(*jobs, return_exceptions=True)


async def test_pending_window_enumeration_cannot_activate_for_changed_session(qtbot, db, persona_dir):
    chat, provider, service, desktop = compose(db, persona_dir)
    await desktop.launch("test-editor.exe")
    facade = PresentationFacade.__new__(PresentationFacade)
    facade._hands, facade._closing = service, False
    gate, entered = asyncio.Event(), asyncio.Event()
    original = facade.observe_windows
    async def delayed():
        entered.set()
        await gate.wait()
        return await original()
    facade.observe_windows = delayed
    window = MainWindow()
    qtbot.addWidget(window)
    window.conversation.render(snapshot("s1"))
    jobs = []
    def spawn(coro):
        task = asyncio.create_task(coro)
        jobs.append(task)
        return task
    controller = ObservationController(window, facade, spawn)
    try:
        controller.bar.choose.click()
        await asyncio.wait_for(entered.wait(), 1)
        window.conversation.render(snapshot("s2"))
        gate.set()
        await asyncio.gather(*jobs)
        assert controller.dialog is None and not service.observation.state.active
    finally:
        gate.set()
        await controller.aclose()
        await service.aclose()


async def test_openai_choice_is_remembered_but_window_grant_is_not(qtbot, db, persona_dir, observation_preferences):
    chat, provider, service, desktop = compose(db, persona_dir)
    await desktop.launch("test-editor.exe")
    calls = []
    async def remote(frame):
        calls.append(frame)
        return "Una imagen ficticia."
    service.ports.describe_remote_vision = remote
    facade = PresentationFacade.__new__(PresentationFacade)
    facade._hands, facade._closing = service, False
    window = MainWindow()
    qtbot.addWidget(window)
    window.show_conversation_view()
    window.conversation.render(snapshot("s1"))
    jobs = []
    def spawn(coro):
        job = asyncio.create_task(coro)
        jobs.append(job)
        return job
    controller = ObservationController(window, facade, spawn)
    try:
        controller.open_picker()
        await asyncio.gather(*jobs)
        picker = controller.dialog
        combos = picker.findChildren(QComboBox)
        choices, interpretation = combos
        assert interpretation.currentData() is False and interpretation.count() == 2
        interpretation.setCurrentIndex(1)
        assert not service.observation.state.active and not calls
        start = next(b for b in picker.findChildren(QPushButton) if b.text() == "Observar con OpenAI")
        assert not start.isEnabled()
        from PySide6.QtWidgets import QLabel
        copy = " ".join(label.text() for label in picker.findChildren(QLabel))
        assert "enviarás una captura" in copy and "No se envían imágenes automáticamente" in copy
        choices.setCurrentIndex(0)
        start.click()
        assert service.observation.state.interpretation == "OpenAI al preguntar"
        assert "OpenAI al preguntar" in controller.bar.label.text()
        assert "OpenAI al preguntar" in controller.overlay.label.text()
        assert not calls
        controller.bar.stop.click()
        assert not service.observation.state.active
        controller.open_picker()
        await asyncio.gather(*jobs)
        choices, interpretation = controller.dialog.findChildren(QComboBox)
        assert interpretation.currentData() is True
        assert choices.currentIndex() == -1 and not service.observation.state.active
        assert not calls
        # Cancelling a draft local choice must not overwrite the accepted choice.
        interpretation.setCurrentIndex(0)
        controller.dialog.reject()
        assert observation_preferences.value("interpretation") == "openai"
        controller.open_picker()
        await asyncio.gather(*jobs)
        choices, interpretation = controller.dialog.findChildren(QComboBox)
        interpretation.setCurrentIndex(0)
        choices.setCurrentIndex(0)
        next(b for b in controller.dialog.findChildren(QPushButton) if b.text() == "Observar esta ventana").click()
        assert observation_preferences.value("interpretation") == "local"
        assert service.observation.state.interpretation != "OpenAI al preguntar" and not calls
    finally:
        await controller.aclose()
        await service.aclose()
        await asyncio.gather(*jobs, return_exceptions=True)


@pytest.mark.parametrize("remote_available", [False, True])
async def test_saved_provider_preference_never_restarts_observation(qtbot, db, persona_dir,
                                                                  observation_preferences, remote_available):
    observation_preferences.setValue("interpretation", "openai")
    chat, provider, service, desktop = compose(db, persona_dir)
    await desktop.launch("test-editor.exe")
    calls = []
    async def remote(frame):
        calls.append(frame)
        return "Una imagen ficticia."
    service.ports.describe_remote_vision = remote if remote_available else None
    facade = PresentationFacade.__new__(PresentationFacade)
    facade._hands, facade._closing = service, False
    window = MainWindow()
    qtbot.addWidget(window)
    window.conversation.render(snapshot("s1"))
    jobs = []
    def spawn(coro):
        job = asyncio.create_task(coro)
        jobs.append(job)
        return job
    controller = ObservationController(window, facade, spawn)
    try:
        assert not service.observation.state.active and not calls
        controller.open_picker()
        await asyncio.gather(*jobs)
        choices, interpretation = controller.dialog.findChildren(QComboBox)
        assert interpretation.currentData() is remote_available
        assert choices.currentIndex() == -1
        assert not service.observation.state.active and not calls
        start_text = "Observar con OpenAI" if remote_available else "Observar esta ventana"
        assert not next(b for b in controller.dialog.findChildren(QPushButton) if b.text() == start_text).isEnabled()
        # Even a loaded preference cannot survive a session switch as a window grant.
        window.conversation.render(snapshot("s2"))
        assert controller.dialog is None and not service.observation.state.active and not calls
    finally:
        await controller.aclose()
        await service.aclose()
        await asyncio.gather(*jobs, return_exceptions=True)
