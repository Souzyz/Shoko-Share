"""G3: actual build_app/facade/core + pinned CPU encoder + encrypted temp DB.

The final language provider is a capture-only FakeProvider: these tests prove
what reaches the language model, not the quality of generated dialogue. No
profile, .env, private memory, network or model download is used. Model assets
are an explicit optional local prerequisite, never silently simulated.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import shutil
from types import SimpleNamespace
from uuid import uuid4

from cryptography.fernet import Fernet
import pytest

from test_app_composition import make_settings, persona_dir
from asuna.app import build_app
from asuna.core.context_assembler import REFERENCE_DATA_OPEN
from asuna.core.memory.canonicalize import canonicalize, extract_terms
from asuna.core.memory.envelope import MemoryEnvelopeCrypto
from asuna.core.memory.models import MemoryCandidate, MemoryClass, MemoryEnvelope, ProvenanceKind, Sensitivity
from asuna.interfaces.presentation.facade import PresentationFacade
from asuna.interfaces.presentation.refs import CandidateRef
from asuna.llm.providers.fake import FakeProvider
from asuna.security.crypto import FieldCrypto
from asuna.security.keyed_digest import DOMAIN_CANONICAL, DOMAIN_SEARCH, KeyedDigest
from asuna.security.secrets import MasterKey
from asuna.storage.repos.memories import MemoriesRepo, MemoryRow


MODEL = Path(__file__).resolve().parents[1] / "data/models/memory/paraphrase-multilingual-MiniLM-L12-v2"
NOW = datetime(2026, 9, 20, 16, tzinfo=timezone.utc)
OWNER = "synthetic-memory-composition"
# Frozen examples from the earlier ten-question held-out set. They are now
# regression inputs, not a newly unseen benchmark and not model training.
FROZEN_HOLDOUT = (
    ("Prefiero cocinar pasta en casa", "Dame una comida que me guste preparar"),
    ("Me gusta leer novelas de misterio", "¿Qué género literario disfruto?"),
    ("Mi forma favorita de aprender es resolver ejercicios", "How do I prefer to learn?"),
)


def settings_for(tmp_path, persona_dir):
    settings = make_settings(tmp_path, persona_dir)
    settings.identity.owner_id = OWNER
    settings.memory_functional.max_proposals_per_hour = 100
    return settings


def require_model():
    for module in ("onnxruntime", "tokenizers", "numpy"):
        pytest.importorskip(module, reason="Real local CPU memory backend required")
    if not all((MODEL / name).is_file() for name in ("manifest.json", "model.onnx", "tokenizer.json")):
        pytest.skip("Pinned local memory model is not installed; this test never downloads it")


async def compose(settings, *, key=None, provider=None):
    key = key or MasterKey(Fernet.generate_key())
    provider = provider or FakeProvider(capture_requests=True, capture_limit=30)
    app = await build_app(settings, provider=provider, master_key=key)
    facade = PresentationFacade.from_app(app)
    clock = SimpleNamespace(now=NOW)
    facade._clock = lambda: clock.now
    if app.memory_service is not None:
        app.memory_service._clock = lambda: clock.now
    return SimpleNamespace(app=app, facade=facade, clock=clock, key=key, provider=provider)


async def confirm(h, session):
    for _ in range(2):
        card = await h.facade.get_pending_confirmation(session)
        assert card is not None
        result = await h.facade.confirm_pending_action(card.ref)
        if result.status.value == "ok":
            return
        assert result.status.value == "reinforce_needed"
    raise AssertionError("Confirmation did not complete")


async def remember(h, content):
    session = (await h.facade.create_session()).session_id
    outcome = await h.app.memory_service.propose(session, MemoryCandidate(content=content,
        memory_class=MemoryClass.PREFERENCE, provenance_kind=ProvenanceKind.EXPLICIT_REQUEST))
    await confirm(h, session)
    row = await MemoriesRepo(h.app.db).get(OWNER, outcome.action_id)
    assert row is not None and row.status == "active"
    return CandidateRef(memory_id=row.id, row_version=row.row_version,
                        sensitivity=row.sensitivity, category=row.category_general)


async def ask(h, question, *, session=None):
    session = session or (await h.facade.create_session()).session_id
    before = h.provider.call_count
    result = await h.facade.send_message(session, question)
    assert result.completa and result.persistida
    assert h.provider.call_count == before + 1  # No accidental local-intent bypass.
    return session, h.provider.captured_requests[-1]


def memory_data(request):
    return "\n".join(message.content for message in request.messages
        if message.role == "user" and message.content.startswith(REFERENCE_DATA_OPEN) and "[recuerdos]" in message.content)


async def test_default_model_path_reaches_conversation_for_frozen_paraphrases(tmp_path, persona_dir):
    require_model()
    settings = settings_for(tmp_path, persona_dir)
    assert settings.memory_functional.semantic_model_dir is None
    # Exercise production's derived default path without reading runtime DBs.
    # Read-only hardlinks keep the 128 MB immutable assets out of test copies.
    directory = settings.paths.data_dir / "models/memory/paraphrase-multilingual-MiniLM-L12-v2"
    directory.mkdir(parents=True)
    for name in ("manifest.json", "model.onnx", "tokenizer.json"):
        try:
            (directory / name).hardlink_to(MODEL / name)
        except OSError:
            shutil.copyfile(MODEL / name, directory / name)
    h = await compose(settings)
    try:
        semantic = h.app.conversation._memory_retrieval._semantic
        assert semantic is not None and semantic._encoder._directory == directory
        assert semantic._encoder._session is None  # Lazy at actual app boot.
        refs = [await remember(h, content) for content, _ in FROZEN_HOLDOUT]
        for content, question in FROZEN_HOLDOUT:
            assert not set(extract_terms(content)) & set(extract_terms(question))
            _, request = await ask(h, question)
            assert content in memory_data(request)
            assert content not in request.system
            assert "origen=peticion_explicita_de_max" in memory_data(request)
        assert semantic._encoder._session.get_providers() == ["CPUExecutionProvider"]
        assert semantic._encoder._threads <= 2
        rows = await h.app.db.fetch_all("SELECT memory_id, payload_ciphertext FROM memory_semantic")
        assert {row["memory_id"] for row in rows} == {ref.memory_id for ref in refs}
        assert all(b"vector" not in row["payload_ciphertext"] for row in rows)
        _, unrelated = await ask(h, "¿Cómo se forman los agujeros negros?")
        assert not memory_data(unrelated)
    finally:
        await h.app.close()


async def test_ui_correction_and_forgetting_replace_index_and_remove_old_dialogue(tmp_path, persona_dir):
    require_model()
    settings = settings_for(tmp_path, persona_dir)
    settings.memory_functional.semantic_model_dir = MODEL
    old = FROZEN_HOLDOUT[2][0]
    corrected = "Mi forma favorita de aprender es leer ejemplos resueltos"
    h = await compose(settings, provider=FakeProvider(script=[old, corrected, "No synthetic detail available"],
        capture_requests=True))
    try:
        ref = await remember(h, old)
        session, request = await ask(h, FROZEN_HOLDOUT[2][1])
        assert old in memory_data(request)
        assert await h.app.db.fetch_one("SELECT 1 FROM memory_semantic WHERE memory_id=?", (ref.memory_id,))
        h.clock.now += timedelta(minutes=1)
        preview = await h.facade.propose_memory_correction(ref, corrected)
        assert preview.kind == "ok" and preview.tarjeta is not None
        await confirm(h, preview.tarjeta.ref.session_id)
        assert await h.app.db.fetch_one("SELECT 1 FROM memory_semantic WHERE memory_id=?", (ref.memory_id,)) is None
        h.clock.now += timedelta(minutes=1)
        _, request = await ask(h, FROZEN_HOLDOUT[2][1], session=session)
        assert corrected in memory_data(request) and "origen=correccion_de_max" in memory_data(request)
        assert old not in request.system + "\n".join(message.content for message in request.messages)
        row = await MemoriesRepo(h.app.db).get(OWNER, ref.memory_id)
        current = CandidateRef(memory_id=row.id, row_version=row.row_version,
                               sensitivity=row.sensitivity, category=row.category_general)
        assert current.row_version > ref.row_version
        assert (await h.facade.forget_memory(ref)).value == "stale"
        h.clock.now += timedelta(minutes=1)
        assert (await h.facade.forget_memory(current)).value == "ok"
        assert await h.app.db.fetch_one("SELECT 1 FROM memory_semantic WHERE memory_id=?", (ref.memory_id,)) is None
        h.clock.now += timedelta(minutes=1)
        _, request = await ask(h, FROZEN_HOLDOUT[2][1], session=session)
        assert not memory_data(request)
        combined = request.system + "\n".join(message.content for message in request.messages)
        assert old not in combined and corrected not in combined
    finally:
        await h.app.close()


async def seed_gate_row(h, sensitivity, *, owner=OWNER):
    key = h.key.material()
    crypto, digest = FieldCrypto(key), KeyedDigest(key)
    content = FROZEN_HOLDOUT[2][0] + " · " + owner + " · " + sensitivity.value
    mid = uuid4().hex
    encrypted = MemoryEnvelopeCrypto(crypto).seal(MemoryEnvelope(memory_id=mid, owner_id=owner,
        memory_class=MemoryClass.PREFERENCE, sensitivity=sensitivity,
        provenance_kind=ProvenanceKind.EXPLICIT_REQUEST, provenance_at=NOW.date().isoformat(), content=content))
    row = MemoryRow(id=mid, owner_id=owner, status="active", **{"class": "preference"},
        sensitivity=sensitivity.value, content_ciphertext=encrypted,
        canonical_hmac=digest.digest(DOMAIN_CANONICAL, owner, "preference", canonicalize(content)),
        category_general="cotidiano", created_at=NOW, updated_at=NOW, confirmed_at=NOW, row_version=1,
        idempotency_key=f"synthetic:{owner}:{mid}")
    terms = tuple(digest.digest(DOMAIN_SEARCH, owner, "", term) for term in extract_terms(content))
    await MemoriesRepo(h.app.db).insert_proposal(row, terms)
    return mid, encrypted


async def test_ambient_conversation_gates_private_owner_and_unconfirmed_before_decrypt(tmp_path, persona_dir, monkeypatch):
    require_model()
    settings = settings_for(tmp_path, persona_dir)
    settings.memory_functional.semantic_model_dir = MODEL
    h = await compose(settings)
    try:
        allowed = [await seed_gate_row(h, value) for value in (Sensitivity.EVERYDAY, Sensitivity.PERSONAL)]
        forbidden = [await seed_gate_row(h, value) for value in (Sensitivity.PRIVATE, Sensitivity.HIGHLY_SENSITIVE)]
        forbidden.append(await seed_gate_row(h, Sensitivity.EVERYDAY, owner="another-synthetic-owner"))
        draft = await h.app.memory_service.propose("synthetic-unconfirmed", MemoryCandidate(
            content="Prefiero aprender con ejercicios de álgebra", memory_class=MemoryClass.PREFERENCE,
            provenance_kind=ProvenanceKind.EXPLICIT_REQUEST))
        proposed = await MemoriesRepo(h.app.db).get(OWNER, draft.action_id)
        forbidden.append((proposed.id, proposed.content_ciphertext))
        tokens = {cipher for _, cipher in forbidden}
        actual_decrypt = FieldCrypto.decrypt
        opened = []

        def guarded(crypto, token):
            assert token not in tokens, "Unauthorized ciphertext reached decryption"
            if any(token == cipher for _, cipher in allowed):
                opened.append(token)
            return actual_decrypt(crypto, token)

        monkeypatch.setattr(FieldCrypto, "decrypt", guarded)
        _, request = await ask(h, FROZEN_HOLDOUT[2][1])
        assert memory_data(request) and set(opened) == {cipher for _, cipher in allowed}
        assert "another-synthetic-owner" not in memory_data(request)
        assert "highly_sensitive" not in memory_data(request) and "private" not in memory_data(request)
        indices = await h.app.db.fetch_all("SELECT memory_id FROM memory_semantic")
        assert {row[0] for row in indices} == {mid for mid, _ in allowed}
    finally:
        await h.app.close()


@pytest.mark.parametrize("mode", ["disabled", "missing_assets"])
async def test_configured_lexical_fallback_is_honest_and_uses_no_semantic_index(tmp_path, persona_dir, mode):
    settings = settings_for(tmp_path, persona_dir)
    settings.memory_functional.semantic_enabled = mode != "disabled"
    settings.memory_functional.semantic_model_dir = tmp_path / "not-installed"
    h = await compose(settings)
    try:
        assert h.app.conversation._memory_retrieval._semantic is None
        content, paraphrase = FROZEN_HOLDOUT[2]
        await remember(h, content)
        _, request = await ask(h, paraphrase)
        assert not memory_data(request)
        _, lexical = await ask(h, "Podemos hablar de resolver ejercicios")
        assert content in memory_data(lexical)
        assert await h.app.db.fetch_one("SELECT 1 FROM memory_semantic") is None
    finally:
        await h.app.close()


async def test_absent_master_key_never_constructs_encoder_or_decrypts_memories(tmp_path, persona_dir, monkeypatch):
    import asuna.app as composition
    import asuna.core.memory.semantic_encoder as encoders
    settings = settings_for(tmp_path, persona_dir)
    settings.memory_functional.semantic_enabled = False
    h = await compose(settings)
    try:
        await remember(h, FROZEN_HOLDOUT[2][0])
    finally:
        await h.app.close()
    # The key boundary is deliberately absent; do not consult the user's env or key file.
    monkeypatch.setattr(composition, "_resolve_key_bytes", lambda settings, key: None)
    settings.memory_functional.semantic_enabled = True
    monkeypatch.setattr(encoders, "LocalOnnxMemoryEncoder", lambda *a, **kw: pytest.fail("Encoder constructed without key"))
    monkeypatch.setattr(FieldCrypto, "decrypt", lambda *a: pytest.fail("Decryption without key"))
    provider = FakeProvider(capture_requests=True)
    app = await build_app(settings, provider=provider)
    facade = PresentationFacade.from_app(app)
    try:
        assert app.memory_service is None and app.conversation._memory_retrieval is None
        session = await facade.create_session()
        reply = await facade.send_message(session.session_id, FROZEN_HOLDOUT[2][1])
        assert reply.completa and len(provider.captured_requests) == 1
        assert not memory_data(provider.captured_requests[0])
        assert not any(tool.name == "suggest_memory" for tool in provider.captured_requests[0].tools_declared)
    finally:
        await app.close()
