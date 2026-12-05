import asyncio
from dataclasses import replace

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QLabel

from asuna.interfaces.desktop.views.conversation import ConversationView, CuerpoDeTurno, _open_source
from asuna.web.models import Source, WebResult, with_sources
from test_desktop_conversation_view import _snap
from asuna.interfaces.desktop.controllers.conversation import TurnView, ConversationState
from test_desktop_conversation_controller import FakeFacade, start, drain, settle, sess
from asuna.interfaces.presentation.dtos import ChatReplyDTO


def answer():
    return with_sources("Let's study algebra.", WebResult((Source("University guide", "https://example.edu/study", "topic", True),), "today"))


def test_sources_click_only_explicit_activation_and_keyboard(qtbot, monkeypatch):
    opened = []
    monkeypatch.setattr("asuna.interfaces.desktop.views.conversation.QDesktopServices.openUrl", lambda u: opened.append(u.toString()))
    view = ConversationView()
    qtbot.addWidget(view)
    view.resize(900, 600)
    view.render(_snap(turnos=(TurnView("assistant", answer()),)))
    view.show()
    link = view.findChild(QLabel, "webSource")
    assert link is not None and "example.edu" in link.text() and "Abrir fuente" in link.accessibleName()
    assert not opened and not link.openExternalLinks()
    assert view.findChild(CuerpoDeTurno).toPlainText() == "Let's study algebra."
    link.setFocus(Qt.FocusReason.TabFocusReason)
    qtbot.keyClick(link, Qt.Key.Key_Return)
    assert opened == ["https://example.edu/study"]
    _open_source("file:///C:/secret")
    _open_source("http://127.0.0.1/")
    assert len(opened) == 1


def test_user_lookalike_footer_is_plain_and_never_clickable(qtbot):
    view = ConversationView()
    qtbot.addWidget(view)
    view.render(_snap(turnos=(TurnView("user", answer()),)))
    assert not view.findChildren(QLabel, "webSource")


def test_search_progress_updates_existing_indicator(qtbot):
    view = ConversationView()
    qtbot.addWidget(view)
    snapshot = replace(_snap(estado=ConversationState.SENDING, pensando=True, puede_enviar=False), actividad="Buscando…")
    view.render(snapshot)
    label = view.findChild(QLabel, "thinking")
    assert label.text() == "Buscando…"
    view.render(replace(snapshot, actividad="Leyendo fuentes…"))
    assert view.findChild(QLabel, "thinking") is label and label.text() == "Leyendo fuentes…"


async def test_controller_drops_progress_from_other_session_and_closed_turn():
    class Facade(FakeFacade):
        def __init__(self):
            super().__init__()
            self.entered, self.release = asyncio.Event(), asyncio.Event()
        async def send_message_observed(self, sid, text, speech, progress):
            self.progress = progress
            progress("searching")
            self.entered.set()
            await self.release.wait()
            progress("answering")
            return await self.send_message(sid, text)
    facade = Facade()
    facade.sessions = [sess("A"), sess("B")]
    controller, view, tracker = await start(facade)
    assert controller.send("busca tema")
    await facade.entered.wait()
    assert view.last.actividad == "Buscando…" and view.last.pensando
    controller.select_session("B")
    await settle()
    count = len(view.snapshots)
    facade.progress("reading")
    assert len(view.snapshots) == count
    facade.release.set()
    await drain(tracker)
    await controller.aclose()
    count = len(view.snapshots)
    facade.progress("reading")
    assert len(view.snapshots) == count


async def test_final_voice_does_not_speak_sources(voice):
    from test_voice_desktop import settled
    voice.bar.speak.setChecked(True)
    speech = voice.begin_turn()
    assert not voice.tts.calls
    speech.finish(answer())
    await settled(voice)
    assert voice.tts.calls == ["Let's study algebra."]
    await voice.aclose()


from test_voice_desktop import voice
