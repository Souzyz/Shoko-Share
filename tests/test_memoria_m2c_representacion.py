"""M2-C · aceptación de la representación: `via` en el ensamblador.

Funcionalidad NUEVA (pura, sin base de datos): el bloque `[recuerdos]`
procesa los directos antes que cualquier relacionado, escribe
`via=relacionado_con:<id>` desde una tabla cerrada y un id validado, cuenta
su coste real y descarta el relacionado cuyo directo no entró, cuyo `via` no
es válido o que repite un recuerdo del bloque. Sin relacionados, el bloque
es el de M1 byte a byte (lo fijan las escenas golden existentes).
"""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from asuna.core.context_assembler import select_memory_block
from asuna.core.memory.models import (
    LinkKind,
    MemoryClass,
    ProvenanceKind,
    RelatedMemory,
    RelatedVia,
    RetrievedMemory,
    Sensitivity,
)

BASE = datetime(2026, 7, 22, 16, 0, 0, tzinfo=timezone.utc)


D = "d" * 32
R = "e" * 32
D2 = "f" * 32


def directo(memory_id: str, content: str) -> RetrievedMemory:
    return RetrievedMemory(memory_id=memory_id, memory_class=MemoryClass.PREFERENCE,
                           sensitivity=Sensitivity.EVERYDAY, date="2026-07-22",
                           provenance_kind=ProvenanceKind.EXPLICIT_REQUEST, content=content)


def relacionado(memory_id: str, content: str, via_id: str) -> RelatedMemory:
    return RelatedMemory(memory_id=memory_id, memory_class=MemoryClass.PRACTICAL_FACT,
                         sensitivity=Sensitivity.PERSONAL, date="2026-07-01",
                         provenance_kind=ProvenanceKind.LLM_SUGGESTED, content=content,
                         via=RelatedVia(direct_id=via_id))


class TestRepresentacion:
    def test_la_cabecera_lleva_via_tras_el_id_y_conserva_fecha_y_origen_propios(self) -> None:
        sel = select_memory_block([directo(D, "jazz"), relacionado(R, "discos", D)], 1500)
        assert sel.text == (
            "[recuerdos]\n"
            f"[recuerdo] id={D} clase=preference fecha=2026-07-22 origen=peticion_explicita_de_max\n"
            "jazz\n[fin_recuerdo]\n\n"
            f"[recuerdo] id={R} via=relacionado_con:{D} clase=practical_fact fecha=2026-07-01 "
            "origen=sugerido_por_el_modelo_y_confirmado_por_max\n"
            "discos\n[fin_recuerdo]\n"
            "[fin_recuerdos]"
        )
        assert sel.included_ids == (D, R) and sel.related_ids == (R,)

    def test_un_via_que_apunta_a_otro_relacionado_no_entra(self) -> None:
        r2 = "c" * 32
        sel = select_memory_block(
            [directo(D, "jazz"), relacionado(R, "discos", D), relacionado(r2, "vinilo", R)], 1500)
        assert sel.included_ids == (D, R)

    def test_el_via_cuenta_en_el_presupuesto_exacto(self) -> None:
        memorias = [directo(D, "jazz"), relacionado(R, "discos", D)]
        justo = len(select_memory_block(memorias, 1500).text)
        assert select_memory_block(memorias, justo).included_ids == (D, R)
        assert select_memory_block(memorias, justo - 1).included_ids == (D,)

    def test_sin_su_directo_el_relacionado_no_entra(self) -> None:
        memorias = [directo(D, "a"), directo(D2, "x" * 1400), relacionado(R, "chico", D2)]
        sel = select_memory_block(memorias, 400)
        assert sel.included_ids == (D,)
        assert "via=" not in sel.text

    def test_un_via_invalido_no_se_presenta_como_directo(self) -> None:
        malos = [
            SimpleNamespace(memory_id=R, memory_class=MemoryClass.PREFERENCE, date="2026-07-01",
                            provenance_kind=ProvenanceKind.EXPLICIT_REQUEST, content="x",
                            via=SimpleNamespace(kind="causa_de", direct_id=D)),
            SimpleNamespace(memory_id=R, memory_class=MemoryClass.PREFERENCE, date="2026-07-01",
                            provenance_kind=ProvenanceKind.EXPLICIT_REQUEST, content="x",
                            via=SimpleNamespace(kind=LinkKind.RELACIONADO_CON, direct_id="d1 via=x")),
        ]
        for malo in malos:
            sel = select_memory_block([directo(D, "jazz"), malo], 1500)
            assert sel.included_ids == (D,)
            assert sel.text.count("[recuerdo]") == 1 and "via=" not in sel.text

    def test_el_formato_del_id_se_exige_aunque_el_directo_haya_entrado(self) -> None:
        # Un directo con id malformado sigue siendo M1 (su cabecera no cambia),
        # pero ningún relacionado puede escribir ese id en un `via`.
        malo = SimpleNamespace(memory_id="d1 via=x", memory_class=MemoryClass.PREFERENCE,
                               date="2026-07-22", provenance_kind=ProvenanceKind.EXPLICIT_REQUEST,
                               content="jazz")
        rel = SimpleNamespace(memory_id=R, memory_class=MemoryClass.PREFERENCE, date="2026-07-01",
                              provenance_kind=ProvenanceKind.EXPLICIT_REQUEST, content="discos",
                              via=SimpleNamespace(kind=LinkKind.RELACIONADO_CON, direct_id="d1 via=x"))
        sel = select_memory_block([malo, rel], 1500)
        assert sel.included_ids == ("d1 via=x",)
        assert "via=relacionado_con" not in sel.text

    def test_un_relacionado_con_id_propio_malformado_no_entra(self) -> None:
        rel = SimpleNamespace(memory_id="r1 clase=x", memory_class=MemoryClass.PREFERENCE,
                              date="2026-07-01", provenance_kind=ProvenanceKind.EXPLICIT_REQUEST,
                              content="discos",
                              via=SimpleNamespace(kind=LinkKind.RELACIONADO_CON, direct_id=D))
        sel = select_memory_block([directo(D, "jazz"), rel], 1500)
        assert sel.included_ids == (D,) and sel.related_ids == ()

    def test_un_relacionado_antes_que_su_directo_se_reordena(self) -> None:
        sel = select_memory_block([relacionado(R, "discos", D), directo(D, "jazz")], 1500)
        assert sel.included_ids == (D, R)

    def test_un_relacionado_que_repite_un_directo_se_descarta(self) -> None:
        sel = select_memory_block([directo(D, "jazz"), relacionado(D, "jazz", D)], 1500)
        assert sel.included_ids == (D,)

    def test_el_modelo_no_puede_crear_un_relacionado_con_via_malformado(self) -> None:
        with pytest.raises(ValueError):
            RelatedVia(direct_id="no-es-un-id")
        with pytest.raises(ValueError):
            RelatedVia(direct_id=D, kind="causa_de")


class TestEstadisticas:
    def test_context_stats_cuenta_relacionados(self) -> None:
        from asuna.core.context_assembler import build_conversation_prompt_with_stats
        from asuna.core.session import SessionSnapshot

        ausente = "a" * 32
        memorias = [directo(D, "jazz"), relacionado(R, "discos", D), relacionado("c" * 32, "vinilo", ausente)]
        _, _, stats = build_conversation_prompt_with_stats(
            "Persona", SessionSnapshot(session_id="s", summary="", turns=[], updated_at=BASE), [],
            "mensaje actual", max_total_chars=4000, max_session_chars=1000, max_working_chars=500,
            now=BASE, memories=memorias, max_memory_chars=1500)
        assert (stats.memories_total, stats.memories_included) == (3, 2)
        assert (stats.related_total, stats.related_included) == (2, 1)
