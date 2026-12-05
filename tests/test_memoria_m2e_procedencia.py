"""M2-E c · la procedencia dice quién INICIÓ la relación.

Aceptación de funcionalidad nueva y de dos cambios de conducta aprobados:

- reconfirmar un enlace **conserva** su procedencia (hoy la reescribe a
  `EXPLICIT_REQUEST`: falla en el padre por conducta);
- una carga que no autentica **no permite afirmar** una procedencia (hoy
  presenta `EXPLICIT_REQUEST`: falla en el padre por conducta).

La procedencia la fija el NÚCLEO al proponer; confirmar no la reescribe, y
la del enlace no se atribuye a los recuerdos que llegaron por él.
"""

from __future__ import annotations

from pathlib import Path

from test_memoria_m2c_aceptacion import Arnes

from asuna.core.memory.models import ProvenanceKind

A = "duermo mal desde que cambie de turno"
B = "a media tarde me cuesta concentrarme"


async def par(h: Arnes) -> tuple[str, str]:
    return await h.recuerdo(A), await h.recuerdo(B)


async def carga(h: Arnes, link_id: str):  # noqa: ANN201
    fila = await h.db.fetch_one(
        "SELECT id, owner_id, status, endpoint_low, endpoint_high, payload_ciphertext"
        " FROM memory_links WHERE id = ?", (link_id,))
    return h.enlaces.open_payload(fila)


class TestProcedenciaAlProponer:
    async def test_por_defecto_sigue_siendo_la_peticion_de_max(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a, b = await par(h)
            out = await h.enlaces.propose("s1", a, b)
            assert (await carga(h, out.link_id)).provenance_kind is (
                ProvenanceKind.EXPLICIT_REQUEST)

    async def test_el_nucleo_puede_fijar_llm_suggested(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a, b = await par(h)
            out = await h.enlaces.propose(
                "s1", a, b, provenance=ProvenanceKind.LLM_SUGGESTED)
            assert (await carga(h, out.link_id)).provenance_kind is (
                ProvenanceKind.LLM_SUGGESTED)

    async def test_confirmar_no_reescribe_el_origen(self, tmp_path: Path) -> None:
        """Que el usuario confirme no convierte la iniciativa en petición suya."""
        async with Arnes(tmp_path) as h:
            a, b = await par(h)
            out = await h.enlaces.propose(
                "s1", a, b, provenance=ProvenanceKind.LLM_SUGGESTED)
            resultado = await h.enlaces.confirm("s1")
            assert resultado.evidence is not None
            assert (await carga(h, out.link_id)).provenance_kind is (
                ProvenanceKind.LLM_SUGGESTED)


class TestReconfirmarConservaElOrigen:
    """Cambio de conducta aprobado: hoy la reconfirmación reescribe a
    `EXPLICIT_REQUEST` y borra que la relación la inició el modelo."""

    async def test_un_enlace_sugerido_sigue_siendo_sugerido(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a, b = await par(h)
            await h.enlaces.propose("s1", a, b, provenance=ProvenanceKind.LLM_SUGGESTED)
            confirmado = await h.enlaces.confirm("s1")
            lid = confirmado.link_id
            await h.corregir(a, "duermo mal desde que cambie al turno de noche")
            await h.enlaces.propose_reconfirmation("s2", lid)
            resellado = await h.enlaces.confirm("s2")
            assert resellado.kind == "reconfirmed"
            assert (await carga(h, lid)).provenance_kind is ProvenanceKind.LLM_SUGGESTED

    async def test_un_enlace_pedido_sigue_siendo_pedido(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a, b = await par(h)
            lid = await h.enlazar_por_servicio(a, b)
            await h.corregir(a, "duermo mal desde que cambie al turno de noche")
            await h.enlaces.propose_reconfirmation("s2", lid)
            assert (await h.enlaces.confirm("s2")).kind == "reconfirmed"
            assert (await carga(h, lid)).provenance_kind is (
                ProvenanceKind.EXPLICIT_REQUEST)


class TestCargaQueNoAutentica:
    """Cambio de conducta aprobado: `None` significa origen no verificable,
    nunca `EXPLICIT_REQUEST` supuesto."""

    async def test_la_vista_no_afirma_una_procedencia(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a, b = await par(h)
            lid = await h.enlazar_por_servicio(a, b)
            await h.db.execute(
                "UPDATE memory_links SET payload_ciphertext = ? WHERE id = ?",
                (b"carga que no abre", lid))
            vista = await h.enlaces.active_link_between(a, b)
            assert vista is not None
            assert vista.motivo == "carga_discordante" and vista.vigente is False
            assert vista.provenance_kind is None

    async def test_una_vista_integra_si_la_afirma(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a, b = await par(h)
            await h.enlazar_por_servicio(a, b)
            vista = await h.enlaces.active_link_between(a, b)
            assert vista is not None
            assert vista.provenance_kind is ProvenanceKind.EXPLICIT_REQUEST
