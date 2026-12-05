"""One user request, one authorization, real files and multiple app adapters."""
import hashlib
import asyncio
from dataclasses import replace

import pytest

from asuna.hands.files import WorkspaceFiles
from asuna.hands.intent import parse
from asuna.hands.models import TaskIntent, TaskState
from asuna.hands.spotify import SpotifyController
from test_hands_spotify import SpotifyDesktop
from test_hands_conversation import compose, wait_done
from test_conversation import NOW, db, persona_dir  # noqa: F401


@pytest.mark.parametrize('prefix', ['', 'Prepara una sesión de estudio: '])
def test_study_request_preserves_each_step_and_quoted_conjunction(prefix):
    spec = parse(prefix + r'Abre la carpeta "C:\Física y química", organiza sus archivos y reproduce "Luz y sombra" en Spotify')
    assert spec and spec.spec
    assert spec.spec.intents == (TaskIntent.OPEN_FOLDER, TaskIntent.ORGANIZE_FILES, TaskIntent.SPOTIFY)
    assert [p.get('folder') for p in spec.spec.params[:2]] == [r'C:\Física y química'] * 2
    assert spec.spec.params[-1]['query'] == 'Luz y sombra'


def test_review_is_not_silently_discarded_as_a_generic_check():
    request = parse('Abre https://example.com y revisa mi pestaña')
    assert request.spec.intents == (TaskIntent.BROWSE, TaskIntent.OBSERVE_BROWSER)


def test_unquoted_typing_does_not_take_text_from_a_later_quoted_search():
    request = parse('Abre la app de prueba y escribe hola y busca «gatos y perros» en el navegador')
    assert request.spec.intents == (TaskIntent.OPEN_APP, TaskIntent.TYPE_TEXT, TaskIntent.WEB_SEARCH)
    assert request.spec.params[1]['text'] == 'hola'
    assert request.spec.params[2]['query'] == 'gatos y perros'


@pytest.mark.parametrize('operation', ['Abre la carpeta', 'Organiza los archivos de'])
async def test_two_roots_never_silently_apply_both_actions_to_first_folder(db, persona_dir, tmp_path, operation):
    first, second = tmp_path / 'Primera', tmp_path / 'Segunda'
    first.mkdir(); second.mkdir()
    conversation, provider, service, desktop = compose(db, persona_dir)
    service.ports.files = WorkspaceFiles()
    try:
        reply = await conversation.handle('s1', f'{operation} "{first}" y organiza los archivos de "{second}"', now=NOW)
        assert not reply.hands_task_id, reply.text
        assert 'una carpeta' in reply.text
        assert not desktop.calls and not await service.history() and provider.call_count == 0
    finally:
        await service.aclose()


@pytest.mark.parametrize('text', [
    r'No prepares una sesión de estudio: organiza los archivos de "C:\Estudio" y abre Spotify',
    r'Prepara una sesión de estudio mañana: organiza los archivos de "C:\Estudio" y abre Spotify',
    r'Recuérdame preparar una sesión de estudio: organiza los archivos de "C:\Estudio" y abre Spotify',
])
def test_study_wrapper_does_not_drop_negation_or_scheduling(text):
    request = parse(text)
    assert request is None or request.spec is None


class StudyDesktop(SpotifyDesktop):
    def __init__(self, folder):
        super().__init__()
        self.folder = folder

    async def launch(self, path, args=(), cwd=None):
        pid = await super().launch(path, args, cwd)
        if 'explorer' in path.lower():
            for win in self.wins.values():
                if win.info.pid == pid:
                    win.info = replace(win.info, process='explorer.exe', class_name='CabinetWClass')
        return pid

    async def folder_path(self, hwnd, expect_pid):
        self._check(hwnd, expect_pid)
        return self.folder


async def test_study_runs_files_and_music_from_one_chat_authorization(db, persona_dir, tmp_path, monkeypatch):
    folder = tmp_path / 'Física y química'
    folder.mkdir()
    originals = {'apuntes.txt': b'Apuntes propios', 'figura.png': b'Synthetic fixture bytes'}
    for name, data in originals.items():
        (folder / name).write_bytes(data)
    conversation, provider, service, _ = compose(db, persona_dir)
    desktop = StudyDesktop(str(folder))
    service.ports.desktop = desktop
    service.ports.files = WorkspaceFiles()
    monkeypatch.setattr('asuna.hands.runner.GUARD_GRACE_S', 0)
    monkeypatch.setattr('asuna.hands.executor.Executor._spotify_controller',
                        lambda self: SpotifyController(self.desktop, settle_s=.01, poll_s=.001))
    monkeypatch.setattr('asuna.hands.catalog.AppEntry.resolve',
                        lambda self: (rf'C:\Apps\{self.app_id}.exe', ()))
    try:
        reply = await conversation.handle('s1', f'Prepara una sesión de estudio: abre la carpeta "{folder}", organiza sus archivos y reproduce "Luz de prueba" en Spotify', now=NOW)
        assert reply.hands_task_id, reply.text
        assert not desktop.calls and sorted(p.name for p in folder.iterdir()) == sorted(originals)
        await conversation.handle('s1', 'sí', now=NOW)
        final = await wait_done(service, reply.hands_task_id)
        assert final.state is TaskState.COMPLETED, final.report
        actual = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in folder.rglob('*') if p.is_file()}
        assert actual == {name: hashlib.sha256(data).hexdigest() for name, data in originals.items()}
        assert all(p.parent != folder for p in folder.rglob('*') if p.is_file())
        assert desktop.playing and desktop.query.casefold() == 'luz de prueba' and desktop.position > 0
        assert sum(step.tool == 'files.move' for step in final.steps) == 2
        assert sum(step.tool == 'spotify.play' for step in final.steps) == 1
        assert provider.call_count == 0
        assert len([task for task in await service.history() if task.session_id == 's1']) == 1
    finally:
        await service.aclose()


async def test_resume_compound_keeps_completed_moves_and_only_types_missing_text(db, persona_dir, tmp_path, monkeypatch):
    from test_hands_service import wait_state
    folder = tmp_path / 'Estudio'
    folder.mkdir()
    (folder / 'apuntes.txt').write_bytes(b'Original study notes')
    conversation, provider, service, desktop = compose(db, persona_dir)
    service.ports.files = WorkspaceFiles()
    desktop.interrupt_after = 4
    monkeypatch.setattr('asuna.hands.runner.GUARD_GRACE_S', 0)
    try:
        reply = await conversation.handle('s1', f'Organiza los archivos de "{folder}" y abre la aplicación de prueba y escribe «abcdefghij» y abre Spotify', now=NOW)
        assert reply.hands_task_id, reply.text
        await conversation.handle('s1', 'sí', now=NOW)
        paused = await wait_state(service, reply.hands_task_id, TaskState.PAUSED)
        sample = next(w for w in desktop.wins.values() if w.app == 'sample')
        assert sample.value == 'abcd'
        disk_before = {str(p.relative_to(folder)): p.read_bytes() for p in folder.rglob('*') if p.is_file()}
        assert len(disk_before) == 1 and 'apuntes.txt' not in disk_before
        await asyncio.sleep(.02)
        assert sample.value == 'abcd'
        await conversation.handle('s1', 'continúa', now=NOW)
        final = await wait_done(service, reply.hands_task_id)
        assert final.state is TaskState.COMPLETED, final.report
        assert sample.value == 'abcdefghij'
        assert {str(p.relative_to(folder)): p.read_bytes() for p in folder.rglob('*') if p.is_file()} == disk_before
        assert sum(step.tool == 'files.move' for step in final.steps) == 1
        assert [step.params['text'] for step in final.steps if step.tool == 'desktop.type'] == ['abcdefghij', 'efghij']
        assert any(w.info.effective_process == 'spotify.exe' for w in desktop.wins.values())
        assert provider.call_count == 0
    finally:
        await service.aclose()
