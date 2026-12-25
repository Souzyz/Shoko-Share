"""Commit 1 — privacidad e integridad criptográfica de memoria.

- Tras guardar un recuerdo por el flujo conversacional, el contenido trampa NO
  aparece en claro en NINGUNA columna SQLite (solo cifrado en content_ciphertext).
- Alterar la clase o la sensibilidad de la fila nunca permite recuperación.
- La clave Fernet exige Base64 URL-safe estricto.
- Casos sensibles en español (incluido «tengo VIH») nunca son everyday.
- Ni logs, ni errores, ni repr filtran contenido privado.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from asuna.core.memory.capability import MemoryCapability
from asuna.core.memory.classify import classify, classify_suggestion
from asuna.core.memory.models import (
    CategoryGeneral,
    MemoryCandidate,
    MemoryClass,
    ProvenanceKind,
    Sensitivity,
)
from asuna.core.memory.retrieval import MemoryRetrievalService
from asuna.core.memory.service import MemoryService
from asuna.core.conversation import ConversationService
from asuna.core.scope_guard import ScopeGuard
from asuna.core.session import SessionService
from asuna.llm.gateway import LLMGateway
from asuna.llm.providers.fake import FakeProvider
from asuna.memory.store import WorkingMemoryService
from asuna.persona.loader import PersonaLoader
from asuna.security.crypto import (
    InvalidCryptoKeyError,
    decode_fernet_key_strict,
)
from asuna.security.crypto import FieldCrypto
from asuna.security.keyed_digest import KeyedDigest, KeyedDigestError
from asuna.security.secrets import (
    InvalidMasterKeyError,
    _validate_master_key,
    generate_master_key,
)
from asuna.storage.db import Database
from asuna.storage.migrations_runner import apply_migrations
from asuna.storage.repos.context_cutoff import ContextCutoffRepo
from asuna.storage.repos.memories import MemoriesRepo
from asuna.storage.repos.memory_exclusions import MemoryExclusionsRepo
from asuna.storage.repos.memory_records import MemoryRecordsRepo
from asuna.storage.repos.memory_selections import MemorySelectionsRepo
from asuna.storage.repos.proposal_reservations import ProposalReservationsRepo
from asuna.storage.repos.session_state import SessionStateRepo

NOW = datetime(2026, 7, 22, 16, 0, 0, tzinfo=timezone.utc)
KEY = generate_master_key().encode("ascii")
TRAP = "TURQUESAXYZTRAMPA"

PERSONA_FILES = {
    "principios.md": "# Principios\nSoy ASUNA.",
    "comunicacion.md": "# Comunicación\nClara.",
    "preferencias.yaml": "idioma:\n  principal: es-MX\n",
    "limites.md": "# Límites\nNo invento.",
}


class Clock:
    def __init__(self, m: datetime) -> None:
        self.m = m

    def __call__(self) -> datetime:
        return self.m

    def advance(self, **k: int) -> None:
        self.m = self.m + timedelta(**k)


async def make_db(tmp_path: Path) -> Database:
    db = Database(tmp_path / "asuna.db")
    await apply_migrations(db)
    return db


def mem_service(db: Database, clock: Clock) -> MemoryService:
    return MemoryService(
        MemoriesRepo(db), MemoryExclusionsRepo(db),
        ProposalReservationsRepo(db), FieldCrypto(KEY), KeyedDigest(KEY),
        owner_id="max", selections=MemorySelectionsRepo(db), clock=clock,
    )


async def make_conv(tmp_path: Path, provider: FakeProvider):
    persona = tmp_path / "persona"
    persona.mkdir()
    for n, c in PERSONA_FILES.items():
        (persona / n).write_text(c, encoding="utf-8")
    db = await make_db(tmp_path)
    clock = Clock(NOW)
    crypto, digest = FieldCrypto(KEY), KeyedDigest(KEY)
    svc = MemoryService(
        MemoriesRepo(db), MemoryExclusionsRepo(db),
        ProposalReservationsRepo(db), crypto, digest, owner_id="max",
        selections=MemorySelectionsRepo(db), clock=clock,
    )
    conv = ConversationService(
        persona_loader=PersonaLoader(persona),
        session=SessionService(SessionStateRepo(db)),
        working_memory=WorkingMemoryService(MemoryRecordsRepo(db), ttl_hours=36),
        gateway=LLMGateway(provider),
        scope_guard=ScopeGuard(),
        memories=MemoryCapability(svc, "max"),
        memory_retrieval=MemoryRetrievalService(MemoriesRepo(db), crypto, digest),
        cutoff_repo=ContextCutoffRepo(db),
        owner_id="max",
    )
    return db, conv, svc, clock


async def _all_tables(db: Database) -> list[str]:
    rows = await db.fetch_all(
        "SELECT name FROM sqlite_master WHERE type = 'table'"
        " AND name NOT LIKE 'sqlite_%'"
    )
    return [r["name"] for r in rows]


async def _find_plaintext(db: Database, needle: str) -> list[tuple[str, str]]:
    """Ubicaciones (tabla, columna) donde `needle` aparece en claro."""
    hits: list[tuple[str, str]] = []
    for table in await _all_tables(db):
        for row in await db.fetch_all(f"SELECT * FROM {table}"):  # noqa: S608
            for col in row.keys():
                value = row[col]
                if isinstance(value, bytes):
                    try:
                        text = value.decode("utf-8", errors="ignore")
                    except Exception:  # noqa: BLE001
                        continue
                elif value is None:
                    continue
                else:
                    text = str(value)
                if needle in text:
                    hits.append((table, col))
    return hits


_ALL_SENS = (
    Sensitivity.EVERYDAY, Sensitivity.PERSONAL,
    Sensitivity.PRIVATE, Sensitivity.HIGHLY_SENSITIVE,
)

# Tablas de memoria que DEBEN existir y quedar cubiertas por el escaneo.
_RELEVANT_TABLES = {
    "session_state", "memories", "memory_terms", "memory_exclusions",
    "memory_selections", "memory_forget_audit", "proposal_reservations",
    "proposal_shown_events",
}


def _candidate(content: str) -> MemoryCandidate:
    return MemoryCandidate(
        content=content, memory_class=MemoryClass.PREFERENCE,
        provenance_kind=ProvenanceKind.EXPLICIT_REQUEST,
    )


class TestNoPlaintextInSqlite:
    async def test_saved_memory_content_only_in_ciphertext(
        self, tmp_path: Path
    ) -> None:
        provider = FakeProvider(script=["hola"])
        db, conv, svc, clock = await make_conv(tmp_path, provider)
        try:
            # Guardar por el flujo conversacional (poblará session_state).
            await conv.handle("s1", f"recuerda que me gusta el {TRAP}", now=clock())
            reply = await conv.handle("s1", "sí", now=clock())
            assert "ya lo recuerdo" in reply.text
            # El recuerdo está y se puede descifrar (existe de verdad).
            rows = await MemoriesRepo(db).list_active("max")
            assert len(rows) == 1
            assert TRAP in (await svc.show(rows[0].id[:8], reveal_sensitive=False)).content
            # Escaneo GLOBAL: el trampa no aparece en claro en ninguna columna
            # (ni siquiera dentro del ciphertext, que está cifrado).
            assert await _find_plaintext(db, TRAP) == []
            # session_state quedó con marcadores redactados, no el texto.
            snap = await SessionService(SessionStateRepo(db)).load("s1")
            joined = "\n".join(t.content for t in snap.turns)
            assert TRAP not in joined
            assert "operación de memoria" in joined
        finally:
            await db.close()

    async def test_all_memory_tables_scanned_and_clean(
        self, tmp_path: Path
    ) -> None:
        """Puebla session_state, memories (activo + propuesto), terms,
        exclusiones, selección y auditoría con el trampa y confirma que el
        escaneo cubre TODAS esas tablas sin filtrar el texto en claro."""
        provider = FakeProvider(script=["hola"])
        db, conv, svc, clock = await make_conv(tmp_path, provider)
        try:
            # session_state + activo M1.
            await conv.handle("s1", f"recuerda que me gusta el {TRAP}", now=clock())
            await conv.handle("s1", "sí", now=clock())
            # Exclusión: proponer y rechazar (HMAC, sin texto).
            clock.advance(hours=2)
            await svc.propose("s2", _candidate(f"no guardes {TRAP} secreto"))
            await svc.reject("s2")
            # Segundo activo M3 (para una selección de 2 candidatos).
            clock.advance(hours=2)
            await svc.propose("s3", _candidate(f"el {TRAP} es azul"))
            await svc.confirm("s3")
            # Selección pendiente sobre los dos activos con el trampa.
            refs = await svc.resolve(TRAP, allowed=_ALL_SENS)
            assert len(refs) >= 2
            assert await svc.create_selection(
                "s4", "correct", refs, stage="awaiting_choice"
            )
            # Propuesta pendiente M4 (memories status='proposed' + reserva).
            clock.advance(hours=2)
            await svc.propose("s5", _candidate(f"pendiente {TRAP}"))
            # Propuesta de Shoko: es la que cuenta para el límite por hora.
            await svc.propose("s6", MemoryCandidate(
                content=f"suelo tomar {TRAP}", memory_class=MemoryClass.ROUTINE,
                provenance_kind=ProvenanceKind.LLM_SUGGESTED))
            # Auditoría: olvidar un activo.
            active = await MemoriesRepo(db).list_active("max")
            await svc.forget_by_id(active[0].id)

            # Cobertura: todas las tablas relevantes existen y tienen filas.
            scanned = set(await _all_tables(db))
            assert _RELEVANT_TABLES <= scanned
            for table in _RELEVANT_TABLES:
                n = (await db.fetch_all(
                    f"SELECT COUNT(*) AS n FROM {table}"  # noqa: S608
                ))[0]["n"]
                assert n > 0, f"tabla sin datos para el escaneo: {table}"

            # Ni una sola columna filtra el texto en claro.
            assert await _find_plaintext(db, TRAP) == []
        finally:
            await db.close()


class TestRowTamperingRejected:
    async def test_tampered_sensitivity_never_retrieved(
        self, tmp_path: Path
    ) -> None:
        db = await make_db(tmp_path)
        try:
            clock = Clock(NOW)
            svc = mem_service(db, clock)
            # Recuerdo highly_sensitive (salud).
            await svc.propose("s1", MemoryCandidate(
                content=f"tengo {TRAP} en el expediente de salud",
                memory_class=MemoryClass.LIFE_CONTEXT,
                provenance_kind=ProvenanceKind.EXPLICIT_REQUEST,
            ))
            r = await svc.confirm("s1")
            if r.kind == "reinforced_needed":
                r = await svc.confirm("s1")
            mid = r.view.id
            row = await MemoriesRepo(db).get("max", mid)
            assert row.sensitivity == "highly_sensitive"
            # Ataque: bajar la sensibilidad de la columna en claro a everyday.
            await db.execute(
                "UPDATE memories SET sensitivity = 'everyday' WHERE id = ?",
                (mid,),
            )
            # La recuperación ambiental NO expone el contenido (fila omitida).
            crypto, digest = FieldCrypto(KEY), KeyedDigest(KEY)
            retrieval = MemoryRetrievalService(MemoriesRepo(db), crypto, digest)
            from asuna.core.memory.models import (
                AccessIntent,
                MemoryAccessContext,
            )
            got = await retrieval.retrieve(
                MemoryAccessContext(owner_id="max", access_intent=AccessIntent.AMBIENT),
                f"algo del {TRAP}",
            )
            assert got == ()
            # Y mostrarlo directo NO finge que no existe: devuelve un error
            # seguro de integridad (ligado roto), sin contenido.
            from asuna.core.memory.envelope import MemoryEnvelopeError
            with pytest.raises(MemoryEnvelopeError) as exc:
                await svc.show(mid[:8], reveal_sensitive=True)
            msg = str(exc.value)
            assert TRAP not in msg
            assert "ligado" in msg  # error de integridad, no de inexistencia
            assert "no existe" not in msg.lower()
        finally:
            await db.close()


class TestStrictBase64:
    def test_valid_key_roundtrips(self) -> None:
        key = generate_master_key().encode("ascii")
        assert len(decode_fernet_key_strict(key)) == 32
        assert _validate_master_key(key.decode("ascii"), "prueba") == key
        KeyedDigest(key)  # no lanza

    @pytest.mark.parametrize(
        ("label", "mutate"),
        [
            ("longitud_43", lambda k: k[:-1]),
            ("longitud_45", lambda k: k + b"A"),
            ("padding_removido_33bytes", lambda k: k[:-1] + b"A"),
            ("char_invalido_insertado", lambda k: k[:20] + b"!" + k[20:]),
            ("char_invalido_prefijado_len44", lambda k: b"!" + k[1:]),
            ("char_invalido_prefijado_len45", lambda k: b"!" + k),
            ("char_invalido_anadido", lambda k: k + b"!"),
            ("espacio_insertado", lambda k: k[:20] + b" " + k[21:]),
            ("char_fuera_de_alfabeto", lambda k: k[:20] + b"!" + k[21:]),
            ("alfabeto_estandar_no_urlsafe", lambda k: k[:20] + b"+" + k[21:]),
            ("prefijo_valido_cambia_longitud", lambda k: b"AA" + k),
        ],
    )
    def test_invalid_variants_rejected_everywhere(self, label, mutate) -> None:
        bad = mutate(generate_master_key().encode("ascii"))
        with pytest.raises(InvalidCryptoKeyError):
            decode_fernet_key_strict(bad)
        with pytest.raises(InvalidMasterKeyError):
            _validate_master_key(bad.decode("ascii", errors="ignore"), "prueba")
        with pytest.raises(KeyedDigestError):
            KeyedDigest(bad)

    def test_error_never_shows_key(self) -> None:
        bad = generate_master_key().encode("ascii")[:-1]
        with pytest.raises(InvalidCryptoKeyError) as exc:
            decode_fernet_key_strict(bad)
        assert bad.decode("ascii") not in str(exc.value)


class TestSensitiveClassification:
    @pytest.mark.parametrize(
        "content",
        [
            "tengo VIH",
            "soy seropositivo desde hace años",
            "me diagnosticaron depresión",
            "estoy en terapia psicológica",
            "tomo antidepresivos a diario",
            "mi presión arterial está alta",
            "mi deuda con el banco es enorme",
            "mi meta de ahorro es grande",
            "mi novia me engañó",
            "me peleé con mi pareja",
            "vivo en la calle Juárez 123",
            "mi dirección es privada",
        ],
    )
    def test_sensitive_never_everyday(self, content: str) -> None:
        for cls in (MemoryClass.PRACTICAL_FACT, MemoryClass.LIFE_CONTEXT):
            _, sens = classify(content, cls)
            assert sens is not Sensitivity.EVERYDAY, content

    def test_vih_is_health_highly_sensitive(self) -> None:
        cat, sens = classify("tengo VIH", MemoryClass.PRACTICAL_FACT)
        assert cat is CategoryGeneral.SALUD
        assert sens is Sensitivity.HIGHLY_SENSITIVE

    def test_suggestion_allowlist_accepts_everyday(self) -> None:
        # Forma cotidiana clara → aceptada como everyday/personal.
        out = classify_suggestion(
            "al usuario le gusta el jazz", MemoryClass.PREFERENCE
        )
        assert out is not None and out[1] in (
            Sensitivity.EVERYDAY, Sensitivity.PERSONAL
        )

    @pytest.mark.parametrize(
        "content",
        [
            "la deuda del usuario con el banco es grande",  # sensible
            "el usuario anda estresado por cosas del trabajo",  # ambiguo, sin allowlist
            "algo importante pasó ayer",  # ambiguo
        ],
    )
    def test_suggestion_discards_sensitive_or_ambiguous(
        self, content: str
    ) -> None:
        assert classify_suggestion(content, MemoryClass.PRACTICAL_FACT) is None


class TestNoLeakInReprAndLogs:
    def test_reprs_hide_content(self) -> None:
        from asuna.core.memory.models import (
            MemoryEnvelope,
            RetrievedMemory,
        )

        env = MemoryEnvelope(
            memory_id="m1", owner_id="max", memory_class=MemoryClass.PREFERENCE,
            sensitivity=Sensitivity.EVERYDAY,
            provenance_kind=ProvenanceKind.EXPLICIT_REQUEST,
            provenance_at="2026-07-22", content=f"{TRAP} secreto",
        )
        cand = MemoryCandidate(
            content=f"{TRAP} secreto", memory_class=MemoryClass.PREFERENCE,
            provenance_kind=ProvenanceKind.EXPLICIT_REQUEST,
        )
        retrieved = RetrievedMemory(
            memory_id="m1", memory_class=MemoryClass.PREFERENCE,
            sensitivity=Sensitivity.EVERYDAY, date="2026-07-22",
            provenance_kind=ProvenanceKind.EXPLICIT_REQUEST,
            content=f"{TRAP} secreto",
        )
        for obj in (env, cand, retrieved):
            assert TRAP not in (repr(obj) + str(obj))

    async def test_save_and_forget_flow_logs_no_content(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        provider = FakeProvider(script=["hola", "adiós"])
        db, conv, svc, clock = await make_conv(tmp_path, provider)
        try:
            with caplog.at_level(logging.DEBUG):
                await conv.handle("s1", f"recuerda que {TRAP} es mi color", now=clock())
                await conv.handle("s1", "sí", now=clock())
                clock.advance(minutes=1)
                await conv.handle("s1", f"olvida lo de {TRAP}", now=clock())
                await conv.handle("s1", "sí", now=clock())
            assert TRAP not in caplog.text
        finally:
            await db.close()


class TestMemoryMarkers:
    def test_persisted_markers_carry_no_content_or_secrets(self) -> None:
        from asuna.core.conversation import (
            _MEMORY_ASSISTANT_DEFAULT,
            _MEMORY_ASSISTANT_MARKERS,
            _MEMORY_USER_MARKER,
        )
        from asuna.security.redaction import contains_secret_material

        markers = [
            _MEMORY_USER_MARKER,
            _MEMORY_ASSISTANT_DEFAULT,
            *_MEMORY_ASSISTANT_MARKERS.values(),
        ]
        # Un secreto de ejemplo que NO debe aparecer en ningún marcador.
        secret_like = "sk-abcdEFGH1234abcdEFGH1234abcdEFGH1234"
        for marker in markers:
            assert TRAP not in marker
            assert secret_like not in marker
            # Los marcadores no disparan el detector de secretos ni contienen
            # contenido personal: son estructurales y estables.
            assert not contains_secret_material(marker, ())
            assert marker.startswith("[operación de memoria")
