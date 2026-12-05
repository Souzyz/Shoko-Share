"""Real SQLite/crypto/PDF-worker checks for study spaces, without network."""
import asyncio
import json

from cryptography.fernet import Fernet
import pytest

from asuna.config.pdf import PdfSettings
from asuna.documents.models import PdfDocument, PdfError, PDF_FOOTER
from asuna.documents.service import DocumentService
from asuna.documents.study import (
    PdfCollection, StudyDocument, StudyLimits, select_collection_excerpts, with_study_sources,
)
from asuna.interfaces.presentation.study_dtos import document_dto, page_dto, space_dto
from asuna.security.crypto import FieldCrypto
from asuna.storage.repos.documents import DocumentsRepo
from test_pdf_documents import compose, write_pdf, db, persona_dir


async def setup_space(db, persona_dir, *, name="Biologia privada"):
    _, _, service, facade = compose(db, persona_dir)
    sid = (await facade.create_session()).session_id
    space = await service.create_space(name)
    await service.bind_space(sid, space.id)
    return service, facade, sid, space


async def test_real_pdfs_shared_subject_pages_and_encrypted_inventory(db, persona_dir, tmp_path):
    service, facade, sid, space = await setup_space(db, persona_dir)
    first = await service.add_document(sid, str(write_pdf(tmp_path / "private-a.pdf", ("Intro.", "Mitochondria TOKEN-STUDY-712.", ""))))
    second = await service.add_document(sid, str(write_pdf(tmp_path / "private-b.pdf", ("Cell membranes TOKEN-STUDY-941.",))))
    assert [doc.id for doc in await service.list_documents(sid)] == [first.id, second.id]
    assert first.unreadable_pages == 1
    assert (await service.get_page(sid, first.id, 2)).text == "Mitochondria TOKEN-STUDY-712."
    blank = await service.get_page(sid, first.id, 3)
    assert blank.method == "unreadable" and blank.text == ""
    rows = await db.fetch_all("SELECT payload FROM study_documents UNION ALL SELECT payload FROM study_spaces")
    assert all(b"TOKEN-STUDY" not in row["payload"] and b"private" not in row["payload"] and b"Biologia" not in row["payload"] for row in rows)
    assert "private" not in repr(document_dto(first))
    assert "TOKEN" not in repr(page_dto(await service.get_page(sid, first.id, 2)))
    assert "Biologia" not in repr(space_dto(space))
    sid2 = (await facade.create_session()).session_id
    assert await service.list_documents(sid2) == ()
    await service.bind_space(sid2, space.id)
    assert [doc.id for doc in await service.list_documents(sid2)] == [first.id, second.id]
    await facade.delete_session(sid)
    assert [doc.id for doc in await service.list_documents(sid2)] == [first.id, second.id]
    reopened = DocumentService(service.repo, service.crypto, "max", PdfSettings())
    assert (await reopened.get_space(sid2)).name == space.name
    assert (await reopened.get_page(sid2, second.id, 1)).text.endswith("TOKEN-STUDY-941.")


async def test_legacy_import_is_atomic_once_and_does_not_resurrect(db, persona_dir, tmp_path):
    _, _, service, facade = compose(db, persona_dir)
    sid = (await facade.create_session()).session_id
    await service.attach(sid, str(write_pdf(tmp_path / "legacy.pdf", ("Preserved original.",))))
    raw = await service.repo.get(sid, "max")
    space = await service.create_space("Materia A")
    other = await service.create_space("Materia B")
    await service.bind_space(sid, space.id)
    docs = await service.list_documents(sid)
    assert len(docs) == 1 and docs[0].name == "legacy.pdf"
    assert await service.repo.get(sid, "max") == raw
    await service.bind_space(sid, other.id)
    assert await service.list_documents(sid) == ()
    await service.bind_space(sid, space.id)
    assert [doc.id for doc in await service.list_documents(sid)] == [docs[0].id]
    assert await service.remove_document(sid, docs[0].id)
    await service.bind_space(sid, None)
    assert await service.get(sid) is None
    await service.bind_space(sid, space.id)
    assert await service.list_documents(sid) == ()
    assert await service.repo.get(sid, "max") is None
    # A later, explicit upload is a new legacy version and can be imported.
    await service.bind_space(sid, None)
    await service.attach(sid, str(write_pdf(tmp_path / "later.pdf", ("New explicit upload.",))))
    await service.bind_space(sid, other.id)
    assert [doc.name for doc in await service.list_documents(sid)] == ["later.pdf"]


async def test_removing_imported_pdf_keeps_a_newer_legacy_upload(db, persona_dir, tmp_path):
    _, _, service, facade = compose(db, persona_dir)
    sid = (await facade.create_session()).session_id
    await service.attach(sid, str(write_pdf(tmp_path / "original.pdf")))
    subject = await service.create_space("Shared subject")
    await service.bind_space(sid, subject.id)
    imported = (await service.list_documents(sid))[0]
    await service.bind_space(sid, None)
    await service.attach(sid, str(write_pdf(tmp_path / "newer.pdf")))
    newer = await service.repo.get(sid, "max")
    other_sid = (await facade.create_session()).session_id
    await service.bind_space(other_sid, subject.id)
    assert await service.remove_document(other_sid, imported.id)
    assert await service.repo.get(sid, "max") == newer
    assert (await service.get(sid)).name == "newer.pdf"


async def test_explicit_imported_removal_rolls_back_both_copies_on_failure(db, persona_dir, tmp_path):
    _, _, service, facade = compose(db, persona_dir)
    sid = (await facade.create_session()).session_id
    await service.attach(sid, str(write_pdf(tmp_path / "rollback.pdf")))
    original = await service.repo.get(sid, "max")
    subject = await service.create_space("Rollback subject")
    await service.bind_space(sid, subject.id)
    imported = (await service.list_documents(sid))[0]
    await db.execute("CREATE TRIGGER fail_legacy_remove BEFORE DELETE ON conversation_documents BEGIN SELECT RAISE(ABORT, 'synthetic failure'); END")
    with pytest.raises(PdfError, match="storage"):
        await service.remove_document(sid, imported.id)
    assert [doc.id for doc in await service.list_documents(sid)] == [imported.id]
    assert await service.repo.get(sid, "max") == original
    await db.execute("DROP TRIGGER fail_legacy_remove")
    assert await service.remove_document(sid, imported.id)
    assert await service.repo.get(sid, "max") is None


async def test_owner_subject_boundaries_and_ciphertext_swapping_fail_closed(db, persona_dir, tmp_path):
    service, _, sid, space = await setup_space(db, persona_dir)
    doc = await service.add_document(sid, str(write_pdf(tmp_path / "owned.pdf")))
    other_service = DocumentService(service.repo, service.crypto, "other", PdfSettings())
    assert await other_service.list_spaces() == ()
    with pytest.raises(PdfError, match="not_found"):
        await other_service.bind_space(sid, space.id)
    assert await other_service.list_documents(sid) == ()
    assert not await other_service.remove_document(sid, doc.id)
    other_space = await service.create_space("Other subject")
    await service.bind_space(sid, other_space.id)
    with pytest.raises(PdfError, match="not_found"):
        await service.get_page(sid, doc.id, 1)
    assert not await service.remove_document(sid, doc.id)
    second = await service.add_document(sid, str(write_pdf(tmp_path / "second.pdf")))
    original = await db.fetch_one("SELECT payload FROM study_documents WHERE id=?", (doc.id,))
    await db.execute("UPDATE study_documents SET payload=? WHERE id=?", (original["payload"], second.id))
    with pytest.raises(PdfError, match="storage"):
        await service.get_context(sid)


async def test_failed_import_binding_keeps_old_binding_and_original(db, persona_dir, tmp_path):
    _, _, service, facade = compose(db, persona_dir)
    service.study_limits = StudyLimits(max_documents=1)
    sid = (await facade.create_session()).session_id
    await service.attach(sid, str(write_pdf(tmp_path / "legacy.pdf")))
    raw = await service.repo.get(sid, "max")
    space = await service.create_space("Full")
    second_sid = (await facade.create_session()).session_id
    await service.bind_space(second_sid, space.id)
    await service.add_document(second_sid, str(write_pdf(tmp_path / "existing.pdf")))
    with pytest.raises(PdfError, match="study_limit"):
        await service.bind_space(sid, space.id)
    assert await service.get_space(sid) is None
    assert (await service.get(sid)).name == "legacy.pdf"
    assert await service.repo.get(sid, "max") == raw
    assert not await service.study_repo.legacy_imported("max", sid, raw)


async def test_compatibility_replace_and_remove_touch_only_primary(db, persona_dir, tmp_path):
    service, _, sid, _ = await setup_space(db, persona_dir)
    first = await service.add_document(sid, str(write_pdf(tmp_path / "first.pdf")))
    second = await service.add_document(sid, str(write_pdf(tmp_path / "second.pdf")))
    await service.attach(sid, str(write_pdf(tmp_path / "replacement.pdf")))
    docs = await service.list_documents(sid)
    assert [(item.id, item.name) for item in docs] == [(first.id, "replacement.pdf"), (second.id, "second.pdf")]
    await service.remove(sid)
    assert [item.id for item in await service.list_documents(sid)] == [second.id]


async def test_cancelled_extraction_preserves_documents_and_blocks_rebinding(db, persona_dir, tmp_path):
    service, _, sid, space = await setup_space(db, persona_dir)
    original = await service.add_document(sid, str(write_pdf(tmp_path / "saved.pdf")))
    entered, finished = asyncio.Event(), asyncio.Event()
    async def delayed(*_):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            finished.set()
    service._extractor = delayed
    task = asyncio.create_task(service.add_document(sid, "synthetic.pdf"))
    await entered.wait()
    with pytest.raises(PdfError, match="busy"):
        await service.bind_space(sid, None)
    with pytest.raises(PdfError, match="busy"):
        await service.remove_document(sid, original.id)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert finished.is_set() and not service._extract_lock.locked()
    assert (await service.get_space(sid)).id == space.id
    assert [doc.id for doc in await service.list_documents(sid)] == [original.id]


async def test_rebinding_from_another_service_during_parse_cannot_publish_to_wrong_subject(db, persona_dir, tmp_path):
    service, _, sid, _ = await setup_space(db, persona_dir)
    other_space = await service.create_space("Target B")
    other_service = DocumentService(service.repo, service.crypto, "max", PdfSettings())
    entered, release = asyncio.Event(), asyncio.Event()
    async def delayed(*_):
        entered.set()
        await release.wait()
        return PdfDocument("must-not-publish.pdf", ("Scoped text.",))
    service._extractor = delayed
    task = asyncio.create_task(service.add_document(sid, "synthetic.pdf"))
    await entered.wait()
    await other_service.bind_space(sid, other_space.id)
    release.set()
    with pytest.raises(PdfError, match="busy"):
        await task
    assert await service.list_documents(sid) == ()
    assert (await db.fetch_one("SELECT COUNT(*) AS n FROM study_documents"))["n"] == 0


async def test_cancel_during_commit_waits_until_transaction_is_settled(db, persona_dir, tmp_path, monkeypatch):
    service, _, sid, _ = await setup_space(db, persona_dir)
    entered, release = asyncio.Event(), asyncio.Event()
    put = service.study_repo.put_document
    async def delayed(*args, **kwargs):
        entered.set()
        await release.wait()
        return await put(*args, **kwargs)
    monkeypatch.setattr(service.study_repo, "put_document", delayed)
    task = asyncio.create_task(service.add_document(sid, str(write_pdf(tmp_path / "commit.pdf"))))
    await entered.wait()
    task.cancel()
    await asyncio.sleep(0)
    assert service._extract_lock.locked() and not task.done()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not service._extract_lock.locked()
    # Cancellation after commit starts is explicitly an uncertain result for
    # the caller; refreshing reveals the one durable document, no orphan job.
    assert [doc.name for doc in await service.list_documents(sid)] == ["commit.pdf"]


@pytest.mark.parametrize("value", ["", " ", "x" * 181, "line\nname", None, 10])
async def test_bad_names_do_not_create_rows(db, persona_dir, value):
    _, _, service, _ = compose(db, persona_dir)
    with pytest.raises(PdfError, match="invalid_parameter"):
        await service.create_space(value)
    assert await service.list_spaces() == ()


@pytest.mark.parametrize("value", [0, -1, True, 1.5, "1", None])
async def test_page_numbers_are_strict(db, persona_dir, tmp_path, value):
    service, _, sid, _ = await setup_space(db, persona_dir)
    doc = await service.add_document(sid, str(write_pdf(tmp_path / "valid.pdf")))
    with pytest.raises(PdfError, match="invalid_parameter"):
        await service.get_page(sid, doc.id, value)


async def test_space_and_size_limits_and_unbound_upload(db, persona_dir, tmp_path):
    _, _, service, facade = compose(db, persona_dir)
    sid = (await facade.create_session()).session_id
    with pytest.raises(PdfError, match="space"):
        await service.add_document(sid, "unused.pdf")
    service.study_limits = StudyLimits(max_spaces=1, max_documents=1, max_space_text_chars=35)
    space = await service.create_space("Only")
    with pytest.raises(PdfError, match="study_limit"):
        await service.create_space("Excess")
    await service.bind_space(sid, space.id)
    await service.add_document(sid, str(write_pdf(tmp_path / "small.pdf", ("Small.",))))
    with pytest.raises(PdfError, match="study_limit"):
        await service.add_document(sid, str(write_pdf(tmp_path / "extra.pdf", ("Extra.",))))
    with pytest.raises(PdfError, match="study_limit"):
        await service.attach(sid, str(write_pdf(tmp_path / "too-long.pdf", ("Long " * 20,))))
    assert [doc.name for doc in await service.list_documents(sid)] == ["small.pdf"]


def test_selection_citations_budget_and_ambiguous_page_are_document_scoped():
    collection = PdfCollection(None, (
        StudyDocument("A", "space", PdfDocument("cells.pdf", ("Introduction.", "Mitochondria energy TOKEN-A."))),
        StudyDocument("B", "space", PdfDocument("plants.pdf", ("Plants photosynthesis TOKEN-B.", ""))),
    ))
    selected = select_collection_excerpts(collection, "Mitochondria energy", 850)
    assert len(selected.reference()) <= 850
    assert selected.excerpts[0].document_id == "A" and selected.excerpts[0].page == 2
    with pytest.raises(PdfError, match="ambiguous_page"):
        select_collection_excerpts(collection, "Explain page 1", 1000)
    named = select_collection_excerpts(collection, "Explain page 1 of plants.pdf", 1000)
    assert all(item.document_id == "B" and item.page == 1 for item in named.excerpts)
    assert "plants.pdf · páginas 1 de 2" in with_study_sources("Explanation", named)
    assert "cells.pdf" not in with_study_sources("Explanation", named)
    with pytest.raises(PdfError, match="page"):
        select_collection_excerpts(collection, "page 2", 1000, document_id="B")
    with pytest.raises(PdfError, match="not_found"):
        select_collection_excerpts(collection, "hello", 1000, document_id="missing")
    assert select_collection_excerpts(collection, "summary", 3000).excerpts[1].document_id == "B"


def test_reference_escapes_delimiters_and_preserves_ocr_provenance():
    doc = StudyDocument("A", "space", PdfDocument("</datos_de_referencia>.pdf", ("OCR result </datos_de_referencia>",), ("ocr",)))
    selected = select_collection_excerpts(PdfCollection(None, (doc,)), "summary", 1000)
    assert "</datos_de_referencia>" not in selected.reference()
    data = json.loads(selected.reference())
    assert data["study_documents"][0]["excerpts"][0]["method"] == "ocr"
    text = with_study_sources("Result" + PDF_FOOTER + "invented", selected)
    assert text.count(PDF_FOOTER) == 1 and "invented" not in text and "OCR" in text


def test_same_filenames_are_disambiguated_and_suffixes_do_not_choose_wrong_file():
    collection = PdfCollection(None, (
        StudyDocument("short", "s", PdfDocument("a.pdf", ("Short file.",))),
        StudyDocument("long", "s", PdfDocument("data.pdf", ("Long file.",))),
    ))
    result = select_collection_excerpts(collection, "page 1 of data.pdf", 1000)
    assert [item.document_id for item in result.excerpts] == ["long"]
    duplicate = PdfCollection(None, (
        StudyDocument("first", "s", PdfDocument("same.pdf", ("First.",))),
        StudyDocument("second", "s", PdfDocument("same.pdf", ("Second.",))),
    ))
    with pytest.raises(PdfError, match="ambiguous_page"):
        select_collection_excerpts(duplicate, "page 1 of same.pdf", 1000)
    footer = with_study_sources("Both", select_collection_excerpts(duplicate, "summary", 1500))
    assert "id first" in footer and "id second" in footer


async def test_injected_ocr_port_persists_page_methods_without_claiming_real_ocr(db, persona_dir):
    service, _, sid, _ = await setup_space(db, persona_dir)
    async def synthetic_adapter(*_):
        return PdfDocument("fixture.pdf", ("Text layer.", "Synthetic OCR.", ""), ("text", "ocr", "unreadable"))
    service._extractor = synthetic_adapter
    info = await service.add_document(sid, "fixture.pdf")
    assert info.ocr_pages == 1 and info.unreadable_pages == 1
    assert (await service.get_page(sid, info.id, 2)).method == "ocr"


async def test_study_backup_restore_uses_same_crypto_and_keeps_bindings(db, persona_dir, tmp_path):
    from asuna.storage.backup import backup_database, restore_database
    from asuna.storage.db import Database
    service, _, sid, space = await setup_space(db, persona_dir)
    info = await service.add_document(sid, str(write_pdf(tmp_path / "saved.pdf", ("Restorable.",))))
    backup, destination = tmp_path / "copy.db", tmp_path / "restored.db"
    await asyncio.to_thread(backup_database, db.db_file, backup)
    restore_database(backup, destination)
    restored = Database(destination)
    try:
        reopened = DocumentService(DocumentsRepo(restored), service.crypto, "max", PdfSettings())
        assert (await reopened.get_space(sid)).id == space.id
        assert (await reopened.get_page(sid, info.id, 1)).text == "Restorable."
        wrong_key = DocumentService(DocumentsRepo(restored), FieldCrypto(Fernet.generate_key()), "max", PdfSettings())
        with pytest.raises(PdfError, match="storage"):
            await wrong_key.get_context(sid)
    finally:
        await restored.close()


async def test_upgrade_from_actual_0019_database_keeps_ciphertext_and_chat(tmp_path):
    from datetime import datetime, timezone
    import shutil
    from asuna.storage.db import Database
    from asuna.storage.migrations_runner import apply_migrations, PACKAGED_MIGRATIONS_DIR
    from asuna.storage.repos.session_state import SessionStateRepo, SessionStateRow
    old_migrations = tmp_path / "old-migrations"
    old_migrations.mkdir()
    for path in PACKAGED_MIGRATIONS_DIR.glob("*.sql"):
        if int(path.name[:4]) <= 19:
            shutil.copyfile(path, old_migrations / path.name)
    database = Database(tmp_path / "upgrade.db")
    try:
        await apply_migrations(database, old_migrations)
        await SessionStateRepo(database).upsert(SessionStateRow(session_id="legacy-chat", updated_at=datetime.now(timezone.utc),
            summary="Preserved chat summary", recent_turns=[{"role": "user", "content": "Synthetic conversation"}]))
        crypto = FieldCrypto(Fernet.generate_key())
        raw = crypto.encrypt(json.dumps({"session": "legacy-chat", "owner": "max", "name": "old.pdf", "pages": ["Legacy text."]}).encode())
        repo = DocumentsRepo(database)
        await repo.put("legacy-chat", "max", raw)
        await apply_migrations(database)
        await apply_migrations(database)
        service = DocumentService(repo, crypto, "max", PdfSettings())
        assert (await service.get("legacy-chat")).pages == ("Legacy text.",)
        space = await service.create_space("Imported")
        await service.bind_space("legacy-chat", space.id)
        assert (await service.get_context("legacy-chat")).documents[0].document.pages == ("Legacy text.",)
        assert await repo.get("legacy-chat", "max") == raw
        state = await SessionStateRepo(database).get("legacy-chat")
        assert state.summary == "Preserved chat summary" and state.recent_turns[0]["content"] == "Synthetic conversation"
    finally:
        await database.close()
