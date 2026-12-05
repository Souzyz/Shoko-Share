"""M2-E a · la revisión esperada llega hasta la propuesta.

Clasificación explícita de lo que hay aquí:

- `TestHechoActual` documenta la conducta de HOY, que Pixel reprodujo: la
  comprobación transaccional de `propose` liga «lo que leí» con «lo que
  inserto», pero **no** con «lo que había en el contexto». Pasa en los dos
  árboles: no es un defecto de la ruta explícita del usuario, que debe seguir
  proponiendo con lo que hay cuando él lo pide.
- `TestReferenciasEsperadas` es **aceptación de funcionalidad nueva**
  (`propose(..., expected=)`): en el padre falla por `TypeError`, no por
  conducta, y así se declara.
- `TestControlVentanaTransaccional` pasa en los dos árboles: esa ventana ya
  estaba cubierta y no se toca.

Compuertas deterministas (`tras`/interceptación del arnés de M2-C): la otra
operación ocurre justo antes o después del método interceptado.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from test_memoria_m2c_aceptacion import Arnes

from asuna.core.memory.models import MemoryConflictError

A = "duermo mal desde que cambie de turno"
B = "a media tarde me cuesta concentrarme"
OTRA_REDACCION = "el mismo dato, redactado de otra forma"


async def par(h: Arnes) -> tuple[str, str]:
    return await h.recuerdo(A), await h.recuerdo(B)


async def version(h: Arnes, memory_id: str) -> int:
    fila = await h.db.fetch_one(
        "SELECT row_version FROM memories WHERE id = ?", (memory_id,))
    return int(fila[0])


async def estado(h: Arnes) -> tuple[int, int]:
    """(propuestas de enlace, eventos de propuesta mostrada)."""
    p = await h.db.fetch_one(
        "SELECT COUNT(*) FROM memory_links WHERE status = 'proposed'")
    e = await h.db.fetch_one("SELECT COUNT(*) FROM proposal_shown_events")
    return int(p[0]), int(e[0])


async def sellada(h: Arnes, link_id: str) -> tuple[int, int]:
    fila = await h.db.fetch_one(
        "SELECT id, owner_id, status, endpoint_low, endpoint_high, payload_ciphertext"
        " FROM memory_links WHERE id = ?", (link_id,))
    carga = h.enlaces.open_payload(fila)
    return carga.a_version, carga.b_version


class TestHechoActual:
    """Conducta de hoy, reproducida. Pasa en los dos árboles."""

    async def test_propose_sella_la_version_del_momento(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a, b = await par(h)
            assert (await version(h, a), await version(h, b)) == (1, 1)
            await h.corregir(a, OTRA_REDACCION)
            assert await version(h, a) == 2
            out = await h.enlaces.propose("s1", a, b)
            # Sin referencias esperadas, `propose` sella lo que lee AHORA.
            assert await sellada(h, out.link_id) == (2, 1)


class TestReferenciasEsperadas:
    """Aceptación de funcionalidad NUEVA: `propose(..., expected=)`."""

    @pytest.mark.parametrize("cual", ["a", "b"])
    async def test_un_extremo_corregido_antes_de_proponer(
        self, cual: str, tmp_path: Path
    ) -> None:
        async with Arnes(tmp_path) as h:
            a, b = await par(h)
            esperadas = ((a, 1), (b, 1))
            await h.corregir(a if cual == "a" else b, OTRA_REDACCION)
            antes = await estado(h)

            with pytest.raises(MemoryConflictError):
                await h.enlaces.propose("s1", a, b, expected=esperadas)

            assert await estado(h) == antes  # ni propuesta ni evento

    async def test_un_par_estable_sigue_funcionando(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a, b = await par(h)
            out = await h.enlaces.propose("s1", a, b, expected=((a, 1), (b, 1)))
            assert await sellada(h, out.link_id) == (1, 1)

    async def test_la_correccion_entre_la_validacion_y_la_lectura(
        self, tmp_path: Path
    ) -> None:
        """Compuerta justo antes de que `propose` lea los extremos."""
        async with Arnes(tmp_path) as h:
            a, b = await par(h)
            hecho = {"n": 0}
            original = h.enlaces._memories.get

            async def leer(owner, memory_id):  # noqa: ANN001, ANN202
                if not hecho["n"]:
                    hecho["n"] += 1
                    await h.corregir(a, OTRA_REDACCION)
                return await original(owner, memory_id)

            h.enlaces._memories.get = leer
            try:
                antes = await estado(h)
                with pytest.raises(MemoryConflictError):
                    await h.enlaces.propose("s1", a, b, expected=((a, 1), (b, 1)))
            finally:
                h.enlaces._memories.get = original
            assert hecho["n"] == 1
            # La corrección de la compuerta añade su propio evento; lo que no
            # puede haber es propuesta de enlace ni un evento por ELLA.
            assert (await estado(h))[0] == antes[0] == 0

    async def test_una_referencia_de_un_recuerdo_ajeno_o_inexistente(
        self, tmp_path: Path
    ) -> None:
        async with Arnes(tmp_path) as h:
            a, b = await par(h)
            with pytest.raises(MemoryConflictError):
                await h.enlaces.propose("s1", a, b, expected=((a, 1), ("0" * 32, 1)))
            assert (await estado(h))[0] == 0

    async def test_una_referencia_incompleta_no_se_acepta(self, tmp_path: Path) -> None:
        """Exigir referencias significa exigirlas para los DOS extremos."""
        async with Arnes(tmp_path) as h:
            a, b = await par(h)
            with pytest.raises(MemoryConflictError):
                await h.enlaces.propose("s1", a, b, expected=((a, 1),))
            assert (await estado(h))[0] == 0


class TestControlVentanaTransaccional:
    """Entre la lectura de `propose` y la inserción. Ya estaba cubierto: pasa
    en los dos árboles y se conserva."""

    async def test_correccion_entre_la_lectura_y_la_insercion(
        self, tmp_path: Path
    ) -> None:
        async with Arnes(tmp_path) as h:
            a, b = await par(h)
            hecho = {"n": 0}
            original = h.enlaces._links.active_pair_exists

            async def corregir_una_vez(*_args: object, **_kw: object) -> bool:
                if not hecho["n"]:
                    hecho["n"] += 1
                    await h.corregir(a, OTRA_REDACCION)
                return False

            h.enlaces._links.active_pair_exists = corregir_una_vez
            try:
                with pytest.raises(MemoryConflictError):
                    await h.enlaces.propose("s1", a, b)
            finally:
                h.enlaces._links.active_pair_exists = original
            assert hecho["n"] == 1
            assert (await estado(h))[0] == 0


class TestRevisionDesconocida:
    """Una revisión que no se pudo leer **no** se sustituye por un valor por
    defecto: el recuerdo simplemente no entra en la lista blanca."""

    def test_sin_revision_no_entra_en_la_lista(self) -> None:
        from asuna.core.context_assembler import select_memory_block
        from asuna.core.memory.models import (
            MemoryClass,
            ProvenanceKind,
            RetrievedMemory,
            Sensitivity,
        )

        con = RetrievedMemory(
            memory_id="a" * 32, memory_class=MemoryClass.PREFERENCE,
            sensitivity=Sensitivity.EVERYDAY, date="2026-07-22",
            provenance_kind=ProvenanceKind.EXPLICIT_REQUEST,
            content="duermo mal desde que cambie de turno", row_version=3)
        sin = RetrievedMemory(
            memory_id="b" * 32, memory_class=MemoryClass.ROUTINE,
            sensitivity=Sensitivity.EVERYDAY, date="2026-07-22",
            provenance_kind=ProvenanceKind.EXPLICIT_REQUEST,
            content="a media tarde me cuesta concentrarme")
        assert sin.row_version is None
        sel = select_memory_block([con, sin], 4000)
        assert sel.included_ids == ("a" * 32, "b" * 32)   # los dos se muestran
        assert sel.revisions == (("a" * 32, 3),)           # solo uno es candidato

    async def test_la_recuperacion_real_siempre_la_rellena(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a, _ = await par(h)
            await h.corregir(a, "duermo mal desde que cambie al turno de noche")
            recuperados = await h.recuperar("turno")
            assert recuperados
            for r in recuperados:
                assert r.row_version == await version(h, r.memory_id)
