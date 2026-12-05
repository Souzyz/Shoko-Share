import asyncio
from dataclasses import replace

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QFileDialog

from asuna.documents.models import PdfError
from asuna.interfaces.presentation.dtos import DocumentStatusDTO
from asuna.interfaces.desktop.views.conversation import ConversationView
from asuna.interfaces.desktop.conversation_binder import ConversationBinder
from asuna.interfaces.desktop.controllers.conversation import ConversationController, ConversationState
from test_desktop_conversation_controller import FakeFacade, Tracker, start, drain, sess
from test_desktop_conversation_view import _snap
from test_pdf_documents import compose, write_pdf, db, persona_dir


class PdfFacade(FakeFacade):
    def __init__(self):
        super().__init__()
        self.sessions = [sess('A'), sess('B')]
        self.document = DocumentStatusDTO(available=True, name='original.pdf', pages=3)
        self.entered, self.release = asyncio.Event(), asyncio.Event()
        self.fail = False
    async def get_document(self, sid):
        return self.document if sid == 'A' else DocumentStatusDTO(available=True)
    async def attach_document(self, sid, path):
        self.entered.set()
        await self.release.wait()
        if self.fail:
            raise PdfError('scanned')
        self.document = DocumentStatusDTO(available=True, name='new.pdf', pages=8)
        return self.document


async def test_controller_busy_close_and_failure_preserve_attachment():
    facade = PdfFacade()
    controller, view, tracker = await start(facade)
    assert controller.attach_pdf('new.pdf')
    await facade.entered.wait()
    assert view.last.document_busy and not view.last.puede_enviar
    controller.select_session('B')
    controller.new_session()
    controller.delete_session('A')
    assert view.last.session_activa == 'A' and not controller.send('hello')
    assert not controller.remove_pdf()
    facade.fail = True
    facade.release.set()
    await drain(tracker)
    assert 'escaneado' in view.last.document_notice and view.last.document.name == 'original.pdf'
    facade.release.clear()
    assert controller.attach_pdf('later.pdf')
    await controller.aclose()
    assert tracker.all_done() and view.last.estado is ConversationState.CLOSED
    assert view.last.document.name is None


async def test_real_binder_upload_question_remove_and_session_switch(qtbot, db, persona_dir, tmp_path):
    core, provider, documents, facade = compose(db, persona_dir)
    view = ConversationView()
    qtbot.addWidget(view)
    binder = ConversationBinder(view, on_ember=lambda _: None, on_chip=lambda _: None)
    tracker = Tracker()
    controller = ConversationController(facade, binder, tracker.spawn)
    binder.attach(controller)
    controller.start()
    await drain(tracker)
    assert view._pdf_attach.isEnabled()
    view._input.setPlainText('Explain page 2')
    view.attach_pdf_requested.emit(str(write_pdf(tmp_path / 'guide.pdf', ('Introduction.', 'Page two fact.'))))
    await drain(tracker)
    assert 'guide.pdf' in view._pdf_status.text() and view._input.toPlainText() == 'Explain page 2'
    view.send_requested.emit(view._input.toPlainText())
    await drain(tracker)
    assert provider.captured_requests and 'Páginas consultadas del PDF' in controller._snapshot().turnos[-1].texto
    sid = controller._snapshot().session_activa
    view.new_session_requested.emit()
    await drain(tracker)
    assert view._pdf_remove.isHidden() and controller._snapshot().document.name is None
    view.session_selected.emit(sid)
    await drain(tracker)
    assert controller._snapshot().document.name == 'guide.pdf'
    qtbot.mouseClick(view._pdf_remove, Qt.MouseButton.LeftButton)
    await drain(tracker)
    assert await documents.get(sid) is None and view._pdf_remove.isHidden()
    await controller.aclose()


def test_picker_is_async_filters_pdf_and_ignores_stale_selection(qtbot, monkeypatch):
    monkeypatch.setattr(QFileDialog, 'open', lambda self: None)
    view = ConversationView()
    qtbot.addWidget(view)
    snapshot = replace(_snap(), document=DocumentStatusDTO(available=True))
    view.render(snapshot)
    paths = []
    view.attach_pdf_requested.connect(paths.append)
    view._pdf_attach.click()
    picker = view._pdf_picker
    assert picker is not None and picker.nameFilters() == ['Documentos PDF (*.pdf)']
    picker.fileSelected.emit('synthetic.pdf')
    assert paths == ['synthetic.pdf']
    view.render(replace(snapshot, session_activa='B'))
    picker.fileSelected.emit('late.pdf')
    assert paths == ['synthetic.pdf']
    picker.finished.emit(0)
    assert view._pdf_picker is None


def test_busy_status_and_long_filename_plain_text(qtbot):
    view = ConversationView()
    qtbot.addWidget(view)
    doc = DocumentStatusDTO(available=True, name='<a href="file:///private">' + 'long' * 40 + '.pdf', pages=40, unreadable_pages=3)
    snapshot = replace(_snap(), document=doc)
    view.render(snapshot)
    assert '3 sin texto' in view._pdf_status.text() and view._pdf_status.textFormat() == Qt.TextFormat.PlainText
    assert 'private' not in repr(snapshot) and 'private' not in repr(doc)
    view.render(replace(snapshot, document_busy=True, puede_enviar=False))
    assert view._pdf_status.text() == 'Procesando PDF…' and not view._pdf_attach.isEnabled()
    assert not view._send_button.isEnabled() and not view._pdf_remove.isEnabled()
