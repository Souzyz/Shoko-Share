"""Native Windows file effects plus real encrypted SQLite receipts."""
import asyncio
from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import subprocess
from threading import Event
import uuid

import pytest

from asuna.actions_local import ExportConflict, ExportError, LocalNotesExporter, NotesSource
from asuna.actions_local import filesystem as fs
from asuna.config.actions_local import LocalActionsSettings
from asuna.security.crypto import FieldCrypto
from asuna.security.secrets import generate_master_key
from asuna.storage.db import Database
from asuna.storage.migrations_runner import apply_migrations
from asuna.storage.repos.actions_local import LocalExportsRepo

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Native Windows export guard; other platforms fail closed")
SOURCE = NotesSource(source_id="fictional-session:turn-2", revision="r2", title="Ley de Ohm",
                     markdown="# Ley de Ohm\n\nV = I × R.\n\nFuente ficticia, página 3.\n")
CRYPTO = FieldCrypto(generate_master_key().encode())


@pytest.fixture
async def setup(tmp_path):
    db = Database(tmp_path / "ledger.sqlite")
    await apply_migrations(db)
    folder = tmp_path / "chosen"
    folder.mkdir()
    repo = LocalExportsRepo(db)
    services = []
    def make(**kwargs):
        svc = LocalNotesExporter(repo, CRYPTO, owner_id=kwargs.pop("owner_id", "fictional"), **kwargs)
        services.append(svc)
        return svc
    yield db, repo, folder, make
    for svc in services:
        await svc.aclose()
    await db.close()


async def draft(svc, folder, request=None, source=SOURCE, filename="apuntes.md"):
    return await svc.prepare(request or uuid.uuid4().hex, source, folder, filename)


async def test_exact_export_durable_repeat_and_encrypted_ledger(setup):
    db, repo, folder, make = setup
    svc = make()
    preview = await draft(svc, folder)
    assert preview.markdown == SOURCE.markdown and not preview.path.exists()
    result = await svc.execute(preview.request_id, preview.review_token, SOURCE)
    assert result.status == "created" and result.success
    assert result.path.read_bytes() == SOURCE.markdown.encode()
    assert result.observed_sha256 == hashlib.sha256(result.path.read_bytes()).hexdigest()
    row = await repo.get("fictional", preview.request_id)
    assert SOURCE.markdown.encode() not in row.payload and str(folder).encode() not in row.payload
    again = await make().execute(preview.request_id, preview.review_token, SOURCE)
    assert again.status == "verified" and len(list(folder.iterdir())) == 1


async def test_missing_export_never_recreated_even_after_reprepare(setup):
    _, _, folder, make = setup
    svc = make()
    preview = await draft(svc, folder)
    await svc.execute(preview.request_id, preview.review_token, SOURCE)
    preview.path.unlink()
    other = make()
    repreview = await draft(other, folder, preview.request_id)
    assert repreview.review_token == "" and repreview.status == "complete"
    assert (await other.execute(preview.request_id, "", SOURCE)).status == "missing"
    assert not preview.path.exists()


async def test_deleted_ledger_id_is_tombstoned(setup):
    db, _, folder, make = setup
    svc = make()
    preview = await draft(svc, folder)
    await db.execute("DELETE FROM local_exports WHERE id = ?", (preview.request_id,))
    with pytest.raises(ExportConflict):
        await draft(make(), folder, preview.request_id)
    assert not list(folder.iterdir())


async def test_existing_foreign_file_is_never_overwritten_or_claimed(setup):
    _, _, folder, make = setup
    (folder / "apuntes.md").write_text("Foreign notes", encoding="utf-8")
    svc = make()
    preview = await draft(svc, folder)
    result = await svc.execute(preview.request_id, preview.review_token, SOURCE)
    assert result.status == "conflict" and not result.success
    assert preview.path.read_text() == "Foreign notes"
    assert (await make().verify(preview.request_id)).status == "conflict"


async def test_source_revision_or_content_change_requires_new_review(setup):
    _, _, folder, make = setup
    svc = make()
    preview = await draft(svc, folder)
    changed = SOURCE.model_copy(update={"revision": "r3"})
    with pytest.raises(ExportConflict):
        await svc.execute(preview.request_id, preview.review_token, changed)
    with pytest.raises(ExportConflict):
        await draft(svc, folder, preview.request_id, changed)
    assert not preview.path.exists()


async def test_old_restart_token_and_expired_token_cannot_write(setup):
    _, _, folder, make = setup
    now = [10.0]
    svc = make(clock=lambda: now[0])
    preview = await draft(svc, folder)
    with pytest.raises(ExportConflict):
        await svc.execute(preview.request_id, "not-the-preview", SOURCE)
    now[0] = preview.expires_at
    with pytest.raises(ExportConflict):
        await svc.execute(preview.request_id, preview.review_token, SOURCE)
    restarted = make(clock=lambda: 11.0)
    with pytest.raises(ExportConflict):
        await restarted.execute(preview.request_id, preview.review_token, SOURCE)
    refreshed = await draft(restarted, folder, preview.request_id)
    assert (await restarted.execute(refreshed.request_id, refreshed.review_token, SOURCE)).status == "created"


async def test_cancellation_is_durable_and_not_a_deleted_receipt(setup):
    _, repo, folder, make = setup
    svc = make()
    preview = await draft(svc, folder)
    assert (await svc.cancel(preview.request_id)).status == "cancelled"
    assert (await make().execute(preview.request_id, preview.review_token, SOURCE)).status == "cancelled"
    assert (await repo.get("fictional", preview.request_id)).state == "cancelled"
    assert not preview.path.exists()


@pytest.mark.parametrize("filename", ["../x.md", "sub/x.md", "sub\\x.md", "x.md:secret", "CON.md", "nul.txt.md", "LPT1.md", "COM¹.md", "x.md ", "x.txt", ".md", "a?.md"])
async def test_filename_boundary_rejects_paths_devices_and_streams(setup, filename):
    _, _, folder, make = setup
    with pytest.raises(ExportError):
        await draft(make(), folder, filename=filename)
    assert not list(folder.iterdir())


async def test_chosen_directory_cannot_be_replaced_after_review(setup):
    _, _, folder, make = setup
    svc = make()
    preview = await draft(svc, folder)
    old = folder.with_name("old-chosen")
    folder.rename(old)
    folder.mkdir()
    assert (await svc.execute(preview.request_id, preview.review_token, SOURCE)).status == "conflict"
    assert not list(folder.iterdir()) and not list(old.iterdir())


async def test_real_junction_and_parent_junction_are_rejected(setup):
    _, _, folder, make = setup
    target = folder / "target"
    target.mkdir()
    nested = target / "nested"
    nested.mkdir()
    link = folder / "junction"
    result = subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(target)], capture_output=True)
    assert result.returncode == 0, result.stderr.decode(errors="replace")
    for selected in (link, link / "nested"):
        with pytest.raises(ExportError):
            await draft(make(), selected)
    assert not list(nested.iterdir())


async def test_guard_holds_folder_against_concurrent_rename_and_releases(setup):
    _, _, folder, _ = setup
    moved = folder.with_name("moved")
    with fs.guarded_folder(folder):
        with pytest.raises(PermissionError):
            folder.rename(moved)
    folder.rename(moved)
    assert moved.is_dir()


async def test_hardlinked_or_modified_receipt_is_not_success(setup):
    _, _, folder, make = setup
    svc = make()
    preview = await draft(svc, folder)
    await svc.execute(preview.request_id, preview.review_token, SOURCE)
    link = folder / "linked.md"
    os.link(preview.path, link)
    assert (await svc.verify(preview.request_id)).status == "conflict"
    link.unlink()
    preview.path.write_text("Changed", encoding="utf-8")
    assert (await svc.verify(preview.request_id)).status == "conflict"


async def test_restart_after_file_written_but_receipt_commit_lost_recovers(setup, monkeypatch):
    _, repo, folder, make = setup
    svc = make()
    preview = await draft(svc, folder)
    replace = repo.replace
    async def interrupted(row, version):
        if row.state == "complete":
            raise RuntimeError("synthetic crash boundary")
        return await replace(row, version)
    monkeypatch.setattr(repo, "replace", interrupted)
    with pytest.raises(RuntimeError, match="synthetic"):
        await svc.execute(preview.request_id, preview.review_token, SOURCE)
    monkeypatch.setattr(repo, "replace", replace)
    assert preview.path.exists() and (await repo.get("fictional", preview.request_id)).state == "attempted"
    assert (await make().verify(preview.request_id)).status == "verified"
    assert (await repo.get("fictional", preview.request_id)).state == "complete"
    assert len(list(folder.iterdir())) == 1


async def test_lost_attempt_before_creation_remains_ambiguous_without_retry(setup, monkeypatch):
    _, _, folder, make = setup
    svc = make()
    preview = await draft(svc, folder)
    def crash(*args):
        raise RuntimeError("synthetic crash before create")
    monkeypatch.setattr(fs, "create_markdown", crash)
    with pytest.raises(RuntimeError):
        await svc.execute(preview.request_id, preview.review_token, SOURCE)
    # execute must NOT call create_markdown again after the durable attempt.
    assert (await make().execute(preview.request_id, "", SOURCE)).status == "ambiguous"
    assert not preview.path.exists()


async def test_partial_write_is_ambiguous_then_conflict_not_overwritten(setup, monkeypatch):
    _, _, folder, make = setup
    svc = make()
    preview = await draft(svc, folder)
    original = fs._file
    @contextmanager
    def broken(path, *, create):
        with original(path, create=create) as stream:
            if not create:
                yield stream
                return
            class Faulty:
                def write(self, content):
                    stream.write(content[:5])
                    raise OSError("synthetic disk error")
            yield Faulty()
    monkeypatch.setattr(fs, "_file", broken)
    assert (await svc.execute(preview.request_id, preview.review_token, SOURCE)).status == "ambiguous"
    assert preview.path.read_bytes() == SOURCE.markdown.encode()[:5]
    assert (await make().verify(preview.request_id)).status == "conflict"
    assert preview.path.read_bytes() == SOURCE.markdown.encode()[:5]


@pytest.mark.parametrize("after_write", [False, True])
async def test_task_cancel_waits_for_owned_worker_and_records_actual_effect(setup, monkeypatch, after_write):
    _, repo, folder, make = setup
    svc = make()
    preview = await draft(svc, folder)
    entered, release = Event(), Event()
    create = fs.create_markdown
    def gated(*args):
        result = create(*args) if after_write else None
        entered.set()
        assert release.wait(3)
        return result if after_write else create(*args)
    monkeypatch.setattr(fs, "create_markdown", gated)
    task = asyncio.create_task(svc.execute(preview.request_id, preview.review_token, SOURCE))
    assert await asyncio.to_thread(entered.wait, 2)
    task.cancel()
    await asyncio.sleep(.01)
    task.cancel()  # repeated cancellation must not orphan the worker
    await asyncio.sleep(.01)
    assert not task.done()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert (await repo.get("fictional", preview.request_id)).state == ("complete" if after_write else "cancelled")
    assert preview.path.exists() == after_write
    assert (await make().verify(preview.request_id)).status == ("verified" if after_write else "cancelled")


async def test_duplicate_click_is_one_file_and_owner_is_enforced(setup):
    _, _, folder, make = setup
    svc = make()
    preview = await draft(svc, folder)
    results = await asyncio.gather(*(svc.execute(preview.request_id, preview.review_token, SOURCE) for _ in range(2)))
    assert {r.status for r in results} == {"created", "verified"}
    assert len(list(folder.iterdir())) == 1
    with pytest.raises(ExportError):
        await make(owner_id="other").verify(preview.request_id)


async def test_note_size_is_bounded_before_creating_ledger(setup):
    _, _, folder, make = setup
    svc = make(settings=LocalActionsSettings(max_note_bytes=1024))
    with pytest.raises(ExportError):
        await draft(svc, folder, source=SOURCE.model_copy(update={"markdown": "á" * 600}))
    assert not list(folder.iterdir())


async def test_close_drains_pending_worker_before_returning(setup, monkeypatch):
    _, repo, folder, make = setup
    svc = make()
    preview = await draft(svc, folder)
    entered, release = Event(), Event()
    create = fs.create_markdown
    def gated(*args):
        entered.set()
        assert release.wait(3)
        return create(*args)
    monkeypatch.setattr(fs, "create_markdown", gated)
    task = asyncio.create_task(svc.execute(preview.request_id, preview.review_token, SOURCE))
    assert await asyncio.to_thread(entered.wait, 2)
    closing = asyncio.create_task(svc.aclose())
    await asyncio.sleep(.01)
    assert not closing.done()
    release.set()
    await closing
    assert (await task).status == "cancelled"
    assert (await repo.get("fictional", preview.request_id)).state == "cancelled"
    assert not preview.path.exists()
    with pytest.raises(ExportError):
        await svc.prepare(uuid.uuid4().hex, SOURCE, folder, "another.md")


async def test_close_during_preparation_does_not_create_late_ledger(setup, monkeypatch):
    _, repo, folder, make = setup
    svc = make()
    request = uuid.uuid4().hex
    entered, release = Event(), Event()
    inspect = fs.inspect_folder
    def gated(*args):
        result = inspect(*args)
        entered.set()
        assert release.wait(3)
        return result
    monkeypatch.setattr(fs, "inspect_folder", gated)
    preparing = asyncio.create_task(draft(svc, folder, request))
    assert await asyncio.to_thread(entered.wait, 2)
    closing = asyncio.create_task(svc.aclose())
    await asyncio.sleep(.01)
    assert not closing.done()
    release.set()
    await closing
    with pytest.raises(ExportError):
        await preparing
    assert await repo.get("fictional", request) is None
