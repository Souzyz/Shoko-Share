"""P3 (M2-B1): cuarto dominio `link_endpoint` en el digest keyed.

Compatibilidad byte a byte de los tres dominios anteriores: los vectores de
abajo se calcularon sobre el padre `d33aa1e`, ANTES de tocar el módulo, con
una clave Fernet fija de prueba. Si la clave maestra, la versión de derivación
o cualquier subclave anterior cambiara, estos valores cambiarían.
"""

from __future__ import annotations

import pytest

from asuna.security.keyed_digest import (
    DOMAIN_CANONICAL,
    DOMAIN_EXCLUSION,
    DOMAIN_LINK_ENDPOINT,
    DOMAIN_SEARCH,
    KeyedDigest,
    KeyedDigestError,
    _DOMAIN_VERSION,
)

KEY = b"k3yVZ2Q9Xb8m1nJp4rT6uW0yA2cE5gI8kM1oQ4sU7wY="
CASOS = (
    ("max", "preference", "cafe sin azucar"),
    ("max", "", "leo"),
    ("ana", "person", "maria cumple el 3"),
    ("max", "", "orquidea"),
)
# Vectores del padre d33aa1e (hex), por dominio y caso, en el orden de CASOS.
VECTORES = {
    DOMAIN_CANONICAL: (
        "03694d6126e0aec11be78a16437897efcacceac5e9ed4e4555910aa77827cd43",
        "6409ee65197127e33a596cd627774ae21b6aca800382af1e6b7a6adf91d8fa90",
        "bda0746189c88b62c1b1d0217dbed0890a87da8a23941e0bd6f31101d8b5251c",
        "e16ad167c67728a6bf3f387be7c5dd836ebaebc6c5b582aa72e2813055492de9",
    ),
    DOMAIN_EXCLUSION: (
        "98f51603ff2080f189148cdb69c209c45d68a21b9c27011bb59085fc201d9022",
        "12ce1a4b283cbddbd8968206cc64d010613c987240cf047dd81706ad0d4f4dcb",
        "3941752add68a2fd723b0f2782e89a2fda7f504010acacffb8afc37bf016b4bd",
        "1ac9a4808ea51a7f1a529ab5ae766cec17164e7ebe8b5480cdd138f8ea61d36b",
    ),
    DOMAIN_SEARCH: (
        "c828a8e9c9ef04f8326dbba59597653eea54afb75f31b0ad81717f27de5b9193",
        "150ba03ee1ea532804e7f3084058b8c756027da8a0be77d67f4817d2b0f72c9b",
        "cd48fac9a139df4ef49f3a5827f578a7379a66448f09e18fa6a0df47d9e98227",
        "9dad0c8f3622f15c720b0b312cea5e75743b1220e6e8014c8eadeb7dd1b9a9eb",
    ),
}


class TestLosDominiosAnterioresNoCambian:
    @pytest.mark.parametrize("dominio", [DOMAIN_CANONICAL, DOMAIN_EXCLUSION, DOMAIN_SEARCH])
    def test_byte_a_byte_como_en_el_padre(self, dominio: str) -> None:
        d = KeyedDigest(KEY)
        for (owner, clase, dato), esperado in zip(CASOS, VECTORES[dominio], strict=True):
            assert d.digest(dominio, owner, clase, dato).hex() == esperado

    def test_la_version_de_derivacion_no_cambia(self) -> None:
        assert _DOMAIN_VERSION == b"v1"


class TestElDominioNuevo:
    def test_existe_y_es_distinto_de_los_anteriores(self) -> None:
        assert DOMAIN_LINK_ENDPOINT == "link_endpoint"
        d = KeyedDigest(KEY)
        args = ("max", "enlace", "id-de-recuerdo")
        nuevo = d.digest(DOMAIN_LINK_ENDPOINT, *args)
        assert isinstance(nuevo, bytes) and len(nuevo) == 32
        assert nuevo not in {d.digest(x, *args) for x in (DOMAIN_CANONICAL, DOMAIN_EXCLUSION, DOMAIN_SEARCH)}

    def test_determinista_y_sensible_a_owner_y_clave(self) -> None:
        d = KeyedDigest(KEY)
        a = d.digest(DOMAIN_LINK_ENDPOINT, "max", "enlace", "m1")
        assert a == KeyedDigest(KEY).digest(DOMAIN_LINK_ENDPOINT, "max", "enlace", "m1")
        assert a != d.digest(DOMAIN_LINK_ENDPOINT, "ana", "enlace", "m1")
        assert a != d.digest(DOMAIN_LINK_ENDPOINT, "max", "enlace", "m2")

    def test_un_dominio_desconocido_sigue_rechazandose(self) -> None:
        with pytest.raises(KeyedDigestError):
            KeyedDigest(KEY).digest("inventado", "max", "", "x")
