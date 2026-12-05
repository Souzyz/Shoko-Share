"""Pruebas del dominio de memoria: canonicalización, clasificación, sobre
cifrado con ligado tipo-AAD y modelos sin fugas."""

from __future__ import annotations

import pytest

from asuna.core.memory.canonicalize import (
    canonicalize,
    extract_terms,
    normalize_content,
)
from asuna.core.memory.classify import classify
from asuna.core.memory.envelope import MemoryEnvelopeCrypto, MemoryEnvelopeError
from asuna.core.memory.models import (
    CategoryGeneral,
    InvalidMemoryContentError,
    MemoryClass,
    MemoryEnvelope,
    ProvenanceKind,
    Sensitivity,
)
from asuna.security.crypto import FieldCrypto
from asuna.security.secrets import generate_master_key

CRYPTO = FieldCrypto(generate_master_key().encode("ascii"))


class TestCanonicalize:
    def test_preserves_accents_folds_case(self) -> None:
        assert canonicalize("Café SIN Azúcar") == "café sin azúcar"

    def test_collapses_whitespace_and_control(self) -> None:
        assert canonicalize("  hola\t\nmundo\x00 ") == "hola mundo"

    def test_terms_dedup_and_min_length(self) -> None:
        terms = extract_terms("Leo Leo el el cumpleaños")
        assert "leo" in terms
        assert "cumpleaños" in terms
        assert "el" not in terms  # < 3
        assert terms.count("leo") == 1

    def test_normalize_rejects_empty_and_oversize(self) -> None:
        with pytest.raises(InvalidMemoryContentError):
            normalize_content("   ")
        with pytest.raises(InvalidMemoryContentError):
            normalize_content("x" * 5000)


class TestClassify:
    @pytest.mark.parametrize(
        ("content", "category", "sensitivity"),
        [
            ("café sin azúcar", CategoryGeneral.COTIDIANO, Sensitivity.EVERYDAY),
            (
                "mi meta de ahorro es 50 mil",
                CategoryGeneral.FINANZAS,
                Sensitivity.HIGHLY_SENSITIVE,
            ),
            (
                "me mandaron estudios de la tiroides",
                CategoryGeneral.SALUD,
                Sensitivity.HIGHLY_SENSITIVE,
            ),
            (
                "mi pelea con Ana sigue",
                CategoryGeneral.RELACIONES,
                Sensitivity.HIGHLY_SENSITIVE,
            ),
            (
                "vivo en la calle Reforma",
                CategoryGeneral.UBICACION,
                Sensitivity.PRIVATE,
            ),
        ],
    )
    def test_sensitive_categories(self, content, category, sensitivity) -> None:
        cat, sens = classify(content, MemoryClass.PRACTICAL_FACT)
        assert cat is category
        assert sens is sensitivity

    def test_person_neutral_is_personal(self) -> None:
        cat, sens = classify("Leo es mi hermano, cumple el 16 de marzo",
                             MemoryClass.PERSON)
        assert cat is CategoryGeneral.PERSONAS
        assert sens is Sensitivity.PERSONAL


class TestEnvelope:
    def _envelope(self, memory_id="m1", owner="max") -> MemoryEnvelope:
        return MemoryEnvelope(
            memory_id=memory_id,
            owner_id=owner,
            memory_class=MemoryClass.PERSON,
            sensitivity=Sensitivity.PERSONAL,
            provenance_kind=ProvenanceKind.EXPLICIT_REQUEST,
            provenance_at="2026-07-22",
            content="CONTENIDO-TRAMPA-ENV",
            title="TITULO-TRAMPA",
        )

    def _open(self, crypto, sealed, **overrides):
        kwargs = dict(
            expected_memory_id="m1",
            expected_owner="max",
            expected_class=MemoryClass.PERSON,
            expected_sensitivity=Sensitivity.PERSONAL,
        )
        kwargs.update(overrides)
        return crypto.open(sealed, **kwargs)

    def test_seal_open_roundtrip(self) -> None:
        crypto = MemoryEnvelopeCrypto(CRYPTO)
        sealed = crypto.seal(self._envelope())
        opened = self._open(crypto, sealed)
        assert opened.content == "CONTENIDO-TRAMPA-ENV"
        assert opened.title == "TITULO-TRAMPA"

    def test_binding_rejects_wrong_row(self) -> None:
        crypto = MemoryEnvelopeCrypto(CRYPTO)
        sealed = crypto.seal(self._envelope(memory_id="m1", owner="max"))
        # Un ciphertext copiado a otra fila/owner falla el ligado.
        with pytest.raises(MemoryEnvelopeError, match="ligado"):
            self._open(crypto, sealed, expected_memory_id="m2")
        with pytest.raises(MemoryEnvelopeError, match="ligado"):
            self._open(crypto, sealed, expected_owner="otro")

    def test_binding_rejects_tampered_class_or_sensitivity(self) -> None:
        # Alterar la columna en claro (clase o sensibilidad) para colar un
        # recuerdo por otra puerta rompe el ligado: el contenido no se abre.
        crypto = MemoryEnvelopeCrypto(CRYPTO)
        sealed = crypto.seal(self._envelope())
        with pytest.raises(MemoryEnvelopeError, match="ligado"):
            self._open(crypto, sealed, expected_sensitivity=Sensitivity.EVERYDAY)
        with pytest.raises(MemoryEnvelopeError, match="ligado"):
            self._open(crypto, sealed, expected_class=MemoryClass.PREFERENCE)

    def test_wrong_key_is_safe_error(self) -> None:
        sealed = MemoryEnvelopeCrypto(CRYPTO).seal(self._envelope())
        other = MemoryEnvelopeCrypto(
            FieldCrypto(generate_master_key().encode("ascii"))
        )
        with pytest.raises(MemoryEnvelopeError) as excinfo:
            self._open(other, sealed)
        assert "CONTENIDO-TRAMPA-ENV" not in str(excinfo.value)

    def test_envelope_repr_hides_content(self) -> None:
        env = self._envelope()
        rendered = repr(env) + str(env)
        assert "CONTENIDO-TRAMPA-ENV" not in rendered
        assert "TITULO-TRAMPA" not in rendered
