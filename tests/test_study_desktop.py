"""Real Qt intents → study/conversation controllers → encrypted facade/core."""
import asyncio

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QFileDialog, QInputDialog

from asuna.interfaces.desktop.main_window import MainWindow
from asuna.interfaces.desktop.views.study import StudyDesk
from asuna.interfaces.desktop.controllers.study import StudyController
from asuna.interfaces.desktop.controllers.conversation import ConversationController
from asuna.interfaces.desktop.conversation_binder import ConversationBinder
from test_desktop_conversation_controller import Tracker, drain
from test_pdf_documents import compose, write_pdf, db, persona_dir


async def compose_ui(qtbot, db, persona_dir):
    core, provider, documents, facade = compose(db, persona_dir)
    window = MainWindow()
    qtbot.addWidget(window)
    window.resize(900, 600)
    window.show_conversation_view()
    binder = ConversationBinder(window.conversation, on_ember=window.set_ember, on_chip=lambda _: None)
    tracker = Tracker()
    chat = ConversationController(facade, binder, tracker.spawn)
    binder.attach(chat)
    desk = StudyDesk(window.conversation)
    window.conversation.install_study_desk(desk)
    study = StudyController(desk, window.conversation, facade, chat, tracker.spawn)
    window.study_action.setEnabled(True)
    chat.start()
    window.show()
    await drain(tracker)
    window.study_action.trigger()
    await drain(tracker)
    return window, desk, chat, study, tracker, facade, provider


async def test_real_desk_subject_pdf_page_question_and_session_change(qtbot, db, persona_dir, tmp_path, monkeypatch):
    window, desk, chat, study, tracker, facade, provider = await compose_ui(qtbot, db, persona_dir)
    assert desk.isVisible() and not window.conversation._conversation_column.isVisible()
    monkeypatch.setattr(QInputDialog, 'open', lambda self: None)
    qtbot.mouseClick(desk.new, Qt.MouseButton.LeftButton)
    desk._dialogs[-1].textValueSelected.emit('Biología celular')
    desk._dialogs[-1].finished.emit(1)
    await drain(tracker)
    assert desk.spaces.currentText() == 'Biología celular' and desk.add.isEnabled()
    monkeypatch.setattr(QFileDialog, 'open', lambda self: None)
    qtbot.mouseClick(desk.add, Qt.MouseButton.LeftButton)
    picker = desk._dialogs[-1]
    picker.fileSelected.emit(str(write_pdf(tmp_path / 'guide.pdf', ('Page one fact.', 'Page two fact.'))))
    picker.finished.emit(1)
    await drain(tracker)
    assert desk.source.toPlainText() == 'Page one fact.'
    desk.number.setValue(2)
    await drain(tracker)
    assert desk.source.toPlainText() == 'Page two fact.'
    window.conversation.set_draft('Keep my own question')
    qtbot.mouseClick(desk.tasks[0], Qt.MouseButton.LeftButton)
    await drain(tracker)
    assert len(provider.captured_requests) == 1
    assert 'páginas 2 de 2' in chat.current_snapshot().turnos[-1].texto
    assert not desk.isVisible() and window.conversation._conversation_column.isVisible()
    assert window.conversation.input_text() == 'Keep my own question'
    window.study_action.trigger()
    await drain(tracker)
    old_session = chat.current_snapshot().session_activa
    chat.new_session()
    await drain(tracker)
    assert chat.current_snapshot().session_activa != old_session
    assert desk.source.toPlainText() == '' and desk.documents.count() == 0
    await study.aclose()
    await chat.aclose()
    assert tracker.all_done()


async def test_late_page_after_hiding_desk_does_not_restore_private_text(qtbot, db, persona_dir, tmp_path):
    window, desk, chat, study, tracker, facade, provider = await compose_ui(qtbot, db, persona_dir)
    session = chat.current_snapshot().session_activa
    await facade.create_study_space(session, 'Materia')
    document = await facade.add_study_document(session, str(write_pdf(tmp_path / 'guide.pdf')))
    started, release = asyncio.Event(), asyncio.Event()
    original = facade.read_study_page
    async def late(*args):
        started.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            await release.wait()
        return await original(*args)
    facade.read_study_page = late
    study.refresh()
    await started.wait()
    desk.back.click()
    assert desk.source.toPlainText() == ''
    release.set()
    await drain(tracker)
    assert desk.source.toPlainText() == '' and desk.documents.count() == 0
    await study.aclose()
    await chat.aclose()
