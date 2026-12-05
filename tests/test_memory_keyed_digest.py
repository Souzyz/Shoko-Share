"""Pruebas del digest keyed por dominio: determinismo, separación de
subclaves, validación de la clave Base64 y ausencia de secretos en repr."""

from __future__ import annotations

import pytest

from asuna.security.keyed_digest import (
    DOMAIN_CANONICAL,
    DOMAIN_EXCLUSION,
    DOMAIN_SEARCH,
    KeyedDigest,
    KeyedDigestError,
)
from asuna.security.secrets import generate_master_key

KEY_A = generate_master_key().encode("ascii")
KEY_B = generate_master_key().encode("ascii")


class TestDeterminismAndSeparation:
    def test_same_key_domain_input_is_equal(self) -> None:
        d1 = KeyedDigest(KEY_A)
        d2 = KeyedDigest(KEY_A)
        a = d1.digest(DOMAIN_CANONICAL, "max", "preference", "cafe sin azucar")
        b = d2.digest(DOMAIN_CANONICAL, "max", "preference", "cafe sin azucar")
        assert a == b
        assert isinstance(a, bytes) and len(a) == 32

    def test_domain_separation(self) -> None:
        d = KeyedDigest(KEY_A)
        args = ("max", "preference", "mismo dato")
        canonical = d.digest(DOMAIN_CANONICAL, *args)
        exclusion = d.digest(DOMAIN_EXCLUSION, *args)
        search = d.digest(DOMAIN_SEARCH, *args)
        # El mismo dato JAMÁS rinde el mismo digest entre dominios.
        assert len({canonical, exclusion, search}) == 3

    def test_owner_class_key_change_the_digest(self) -> None:
        d = KeyedDigest(KEY_A)
        base = d.digest(DOMAIN_CANONICAL, "max", "preference", "x")
        assert d.digest(DOMAIN_CANONICAL, "otro", "preference", "x") != base
        assert d.digest(DOMAIN_CANONICAL, "max", "person", "x") != base
        assert KeyedDigest(KEY_B).digest(
            DOMAIN_CANONICAL, "max", "preference", "x"
        ) != base

    def test_class_agnostic_search_terms(self) -> None:
        # Términos de búsqueda con clase "" son agnósticos de clase.
        d = KeyedDigest(KEY_A)
        a = d.digest(DOMAIN_SEARCH, "max", "", "leo")
        b = d.digest(DOMAIN_SEARCH, "max", "", "leo")
        assert a == b


class TestKeyValidation:
    def test_invalid_base64_is_safe_error(self) -> None:
        with pytest.raises(KeyedDigestError) as excinfo:
            KeyedDigest(b"no-es-base64-!!!")
        assert "no se muestra" in str(excinfo.value)

    def test_wrong_length_is_rejected(self) -> None:
        import base64

        short = base64.urlsafe_b64encode(b"\x00" * 16)  # 16 bytes, no 32
        with pytest.raises(KeyedDigestError):
            KeyedDigest(short)

    def test_non_bytes_rejected(self) -> None:
        with pytest.raises(KeyedDigestError):
            KeyedDigest("clave-como-str")  # type: ignore[arg-type]

    def test_unknown_domain_rejected(self) -> None:
        with pytest.raises(KeyedDigestError):
            KeyedDigest(KEY_A).digest("inventado", "max", "preference", "x")


class TestNoSecretLeak:
    def test_repr_hides_subkeys(self) -> None:
        d = KeyedDigest(KEY_A)
        rendered = repr(d) + str(d)
        assert "subkeys ocultas" in rendered
        assert KEY_A.decode("ascii") not in rendered
