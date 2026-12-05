"""Preserve the exact reviewed Markdown across both destinations and reopen."""
from uuid import uuid4
import re

import pytest

from asuna.notion.errors import NotionError
from asuna.storage.repos.notion_notes import NotionNotesRepo
from test_goal_composition import composed, persona_dir
from test_notes_desktop import setup, finish
from test_notion_notes import Remote, Tokens, db, service


BODY = '    total = 1.5\n    print(total)  \n\n'


async def test_notion_service_preserves_indentation_and_edge_whitespace(db):
    remote = Remote()
    svc = service(db, remote)
    preview = await svc.prepare(uuid4().hex, title='Código ficticio', markdown=BODY, source_id='fixture:1')
    assert preview.markdown == BODY
    assert remote.creates == 0
    result = await svc.publish(preview.request_id, preview.review_token)
    assert result.status == 'verified' and remote.creates == 1
    assert remote.pages[result.page_id]['content'] == BODY + '\n\n---\n' + svc._marker(preview.request_id)
    again = await service(db, remote).prepare(preview.request_id, title=preview.title,
                                            markdown=BODY, source_id='fixture:1')
    assert again.markdown == BODY and again.stage == 'verified'
    with pytest.raises(NotionError):
        await svc.prepare(preview.request_id, title=preview.title,
                          markdown=BODY.strip(), source_id='fixture:1')


@pytest.mark.parametrize('body', ['', '  \n\t\r\n '])
async def test_notion_rejects_whitespace_only_without_changing_state_or_sending(db, body):
    remote = Remote()
    request = uuid4().hex
    with pytest.raises(NotionError):
        await service(db, remote).prepare(request, title='Vacío', markdown=body, source_id='fixture:1')
    assert remote.creates == 0
    assert await NotionNotesRepo(db).get('synthetic', request) is None


@pytest.mark.parametrize(('body', 'imported'), [
    ('\n\n# Encabezado\nTexto.\n\n', '\n\n## Encabezado\nTexto.\n\n'),
    ('\r\n  # Encabezado\r\nTexto.  ', '\r\n  ## Encabezado\r\nTexto.  '),
    ('    # Comentario de código\n    total = 1.5\n', '    # Comentario de código\n    total = 1.5\n'),
])
async def test_leading_whitespace_survives_heading_import_and_indented_code_is_not_demoted(db, body, imported):
    class HeadingImport(Remote):
        async def call(self, name, args):
            result = await super().call(name, args)
            if name == 'notion-create-pages':
                for page in self.pages.values():
                    lines = page['content'].splitlines(keepends=True)
                    for index, line in enumerate(lines):
                        if line.strip():
                            if re.match(r'^ {0,3}#\s', line):
                                del lines[index]  # initial H1 interpreted as metadata
                            break
                    page['content'] = ''.join(lines)
            return result
    remote = HeadingImport()
    svc = service(db, remote)
    preview = await svc.prepare(uuid4().hex, title='Apunte ficticio', markdown=body, source_id='fixture:heading')
    assert preview.markdown == body
    receipt = await svc.publish(preview.request_id, preview.review_token)
    assert receipt.status == 'verified'
    assert remote.pages[receipt.page_id]['content'] == imported + '\n\n---\n' + svc._marker(preview.request_id)
    assert remote.creates == 1


@pytest.mark.parametrize('destination', ['local', 'notion'])
async def test_dialog_saves_reviewed_body_exactly_and_reopens_as_verification(qtbot, composed, tmp_path, destination):
    app, _ = composed
    remote = Remote()
    app.notion_service._client = remote
    app.notion_service._storage = Tokens()
    window, chat, notes, _ = await setup(qtbot, composed, tmp_path)
    folder = tmp_path / 'notes'
    folder.mkdir()

    async def prepare():
        dialog = notes._dialog
        dialog.text_edit.setPlainText(BODY)
        assert dialog.text_edit.toPlainText() == BODY
        if destination == 'notion':
            dialog.destination.setCurrentIndex(1)
            dialog.prepare.click()
        else:
            dialog.prepare_file_requested.emit(str(folder))
        await finish(notes)
        return dialog

    try:
        dialog = await prepare()
        assert notes._preview.markdown == BODY
        assert not list(folder.iterdir()) and remote.creates == 0
        request = notes._preview.request_id
        dialog.confirm.click()
        await finish(notes)
        if destination == 'local':
            files = list(folder.glob('*.md'))
            assert len(files) == 1 and files[0].read_bytes() == BODY.encode('utf-8')
        else:
            assert remote.creates == 1
            assert next(iter(remote.pages.values()))['content'].startswith(BODY + '\n\n---\n')
            assert 'guardado y comprobado' in dialog.status.text()
        dialog.reject()
        window.save_notes_action.trigger()
        dialog = await prepare()
        assert notes._preview.request_id == request
        expected = 'Comprobar apunte' if destination == 'notion' else 'Comprobar archivo'
        assert dialog.confirm.text() == expected
        assert 'Se comprobará' in dialog.status.text() and 'Se creará' not in dialog.status.text()
        dialog.confirm.click()
        await finish(notes)
        if destination == 'local':
            assert list(folder.glob('*.md')) == files
            assert files[0].read_bytes() == BODY.encode('utf-8')
        else:
            assert remote.creates == 1 and 'guardado y comprobado' in dialog.status.text()
    finally:
        await notes.aclose()
        await chat.aclose()


async def test_reopened_uncertain_notion_send_offers_check_and_never_creates_again(qtbot, composed, tmp_path):
    app, _ = composed
    remote = Remote()
    remote.lose_response = True
    app.notion_service._client = remote
    app.notion_service._storage = Tokens()
    window, chat, notes, _ = await setup(qtbot, composed, tmp_path)
    try:
        dialog = notes._dialog
        dialog.destination.setCurrentIndex(1)
        dialog.prepare.click()
        await finish(notes)
        request = notes._preview.request_id
        dialog.confirm.click()
        await finish(notes)
        assert remote.creates == 1 and 'No pude confirmar' in dialog.status.text()
        dialog.reject()
        window.save_notes_action.trigger()
        dialog = notes._dialog
        dialog.destination.setCurrentIndex(1)
        dialog.prepare.click()
        await finish(notes)
        assert notes._preview.request_id == request and notes._preview.stage == 'sending'
        assert dialog.confirm.text() == 'Comprobar apunte'
        assert 'Se comprobará' in dialog.status.text() and 'Se creará' not in dialog.status.text()
        dialog.confirm.click()
        await finish(notes)
        assert remote.creates == 1 and dialog.recovery.isVisible()
    finally:
        await notes.aclose()
        await chat.aclose()
