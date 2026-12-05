"""The real notes dialog must not confirm a remotely changed formula."""
from test_goal_composition import composed, persona_dir
from test_notes_desktop import setup, finish
from test_notion_notes import Tokens
from test_notion_verification import ChangedReadback


async def test_changed_formula_shows_unverified_and_recovery_never_duplicates(qtbot, composed, tmp_path):
    app, _ = composed
    remote = ChangedReadback('1.5', '15')
    app.notion_service._client = remote
    app.notion_service._storage = Tokens()
    window, chat, notes, _ = await setup(qtbot, composed, tmp_path)
    try:
        dialog = notes._dialog
        dialog.text_edit.setPlainText('## Cálculo ficticio\nResultado: 1.5 mol/L.')
        dialog.destination.setCurrentIndex(1)
        dialog.prepare.click()
        await finish(notes)
        assert remote.creates == 0
        dialog.confirm.click()
        await finish(notes)
        assert remote.creates == 1
        assert 'No pude confirmar' in dialog.status.text()
        assert dialog.recovery.isVisible() and dialog.recovery.text().startswith('https://www.notion.so/')
        dialog.confirm.click()
        await finish(notes)
        assert remote.creates == 1 and 'No pude confirmar' in dialog.status.text()
        remote.changed = False
        dialog.confirm.click()
        await finish(notes)
        assert remote.creates == 1 and 'guardado y comprobado' in dialog.status.text()
    finally:
        await notes.aclose()
        await chat.aclose()
