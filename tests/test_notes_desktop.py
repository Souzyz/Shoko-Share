import asyncio
from pathlib import Path

from PySide6.QtCore import Qt

from asuna.interfaces.desktop.main_window import MainWindow
from asuna.interfaces.desktop.controllers.conversation import ConversationController
from asuna.interfaces.desktop.controllers.notes import NotesController
from asuna.interfaces.desktop.conversation_binder import ConversationBinder
from test_desktop_conversation_controller import Tracker, drain
from test_goal_composition import composed, persona_dir
from test_pdf_documents import write_pdf
from test_notion_notes import Remote, Tokens


async def setup(qtbot, composed, tmp_path):
    app, facade = composed
    window = MainWindow()
    qtbot.addWidget(window)
    window.resize(900, 600)
    window.show_conversation_view()
    window.avatar_host.hide()
    binder = ConversationBinder(window.conversation, on_ember=window.set_ember, on_chip=lambda _: None)
    tasks = Tracker()
    chat = ConversationController(facade, binder, tasks.spawn)
    binder.attach(chat)
    notes = NotesController(window, facade)
    window.show()
    chat.start()
    await drain(tasks)
    session = chat.current_snapshot().session_activa
    await facade.create_study_space(session, 'Biología')
    document = await facade.add_study_document(session, str(write_pdf(tmp_path / 'guide.pdf', ('Mitochondria provide energy.',))))
    await chat.refresh_document()
    assert chat.send('Resume esta página en apuntes.', study_selection=(document.id, 1))
    await drain(tasks)
    assert window.save_notes_action.isEnabled()
    window.save_notes_action.trigger()
    assert notes._dialog is not None
    return window, chat, notes, tasks


async def finish(notes):
    if notes._task is not None:
        await notes._task


async def test_real_study_reply_review_folder_confirm_and_retry_one_file(qtbot, composed, tmp_path):
    window, chat, notes, tasks = await setup(qtbot, composed, tmp_path)
    folder = tmp_path / 'exported'
    folder.mkdir()
    dialog = notes._dialog
    expected = dialog.text_edit.toPlainText()
    dialog.prepare_file_requested.emit(str(folder))
    await finish(notes)
    assert notes._preview is not None, dialog.status.text()
    assert not list(folder.iterdir()) and dialog.confirm.isVisible()
    qtbot.mouseClick(dialog.confirm, Qt.MouseButton.LeftButton)
    await finish(notes)
    paths = list(folder.glob('*.md'))
    assert len(paths) == 1 and paths[0].read_text('utf-8') == expected
    assert 'comprobé' in dialog.status.text()
    dialog.reject()
    window.save_notes_action.trigger()
    dialog = notes._dialog
    dialog.prepare_file_requested.emit(str(folder))
    await finish(notes)
    dialog.confirm.click()
    await finish(notes)
    assert list(folder.glob('*.md')) == paths
    assert 'otra copia' in dialog.status.text()
    await notes.aclose()
    await chat.aclose()


async def test_notion_review_confirmation_and_session_change(qtbot, composed, tmp_path):
    app, facade = composed
    remote = Remote()
    app.notion_service._client = remote
    app.notion_service._storage = Tokens()
    window, chat, notes, tasks = await setup(qtbot, composed, tmp_path)
    dialog = notes._dialog
    dialog.destination.setCurrentIndex(1)
    dialog.prepare.click()
    await finish(notes)
    assert remote.creates == 0 and 'privada' in dialog.status.text()
    dialog.confirm.click()
    await finish(notes)
    assert remote.creates == 1 and 'comprobado' in dialog.status.text()
    chat.new_session()
    await drain(tasks)
    assert notes._dialog is None and notes._source is None
    assert not window.save_notes_action.isEnabled()
    assert remote.creates == 1
    await notes.aclose()
    await chat.aclose()


async def test_plain_message_does_not_enable_study_export(qtbot, composed, tmp_path):
    window, chat, notes, tasks = await setup(qtbot, composed, tmp_path)
    notes._dialog.reject()
    assert chat.send('Hola, Shoko')
    await drain(tasks)
    assert not window.save_notes_action.isEnabled()
    await notes.aclose()
    await chat.aclose()
