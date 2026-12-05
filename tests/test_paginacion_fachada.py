"""PV-2 (consolidación pre-voz): paginación REAL en la fachada de presentación.

`get_memory_inventory_page` y `get_reminders_board_page` consultan acotado
(keyset, `TAMANO_PAGINA`), descifran SOLO la página, conservan el orden total
visual, entregan totales sin descifrar y cursores tipados opacos; el tablero
fija el instante de referencia para toda la secuencia de páginas.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from pydantic import ValidationError

from asuna.interfaces.presentation.dtos import (
    TAMANO_PAGINA,
    MemoriaCursorDTO,
    MemoryDisclosureProfile,
    MemoryInventoryPageDTO,
    RecordatorioCursorDTO,
    RemindersBoardPageDTO,
)
from asuna.interfaces.presentation.facade import PresentationFacade
from asuna.security.crypto import FieldCrypto
from test_paginacion_keyset import sembrar_memorias, sembrar_recordatorios
from test_presentation_facade import KEY, NOW, TZ, make

CATS = ("cotidiano", "salud", "otros")
TS = (
    NOW - timedelta(days=1), NOW - timedelta(days=2),
    NOW - timedelta(days=3), NOW - timedelta(days=1),
)
ORDEN_DESKTOP = (
    "cotidiano", "personas", "salud", "finanzas", "relaciones",
    "ubicacion", "otros",
)


async def recorrer_memoria(facade, profile=MemoryDisclosureProfile.DESKTOP_SHARED):  # noqa: ANN001
    paginas: list[MemoryInventoryPageDTO] = []
    cursor: MemoriaCursorDTO | None = None
    while True:
        pagina = await facade.get_memory_inventory_page(profile, cursor)
        paginas.append(pagina)
        cursor = pagina.cursor_siguiente
        if cursor is None:
            break
        assert len(paginas) < 100, "cursor sin fin"
    return paginas


def ids_de(paginas) -> list[str]:  # noqa: ANN001
    return [f.candidate.memory_id for p in paginas for g in p.grupos for f in g.filas]


async def recorrer_tablero(facade):  # noqa: ANN001
    paginas: list[RemindersBoardPageDTO] = []
    cursor: RecordatorioCursorDTO | None = None
    while True:
        pagina = await facade.get_reminders_board_page(cursor)
        paginas.append(pagina)
        cursor = pagina.cursor_siguiente
        if cursor is None:
            break
        assert len(paginas) < 100, "cursor sin fin"
    return paginas


def filas_recordatorios(n_pend_vencidos=30, n_entregados=30, n_hoy=30, n_prox=30):
    filas = []
    i = 0
    for _ in range(n_pend_vencidos):
        filas.append({"id": f"r{i:04d}", "contenido": f"vencido {i}",
                      "nf": NOW - timedelta(hours=1 + i % 5), "status": "scheduled"})
        i += 1
    for _ in range(n_entregados):
        filas.append({"id": f"r{i:04d}", "contenido": f"entregado {i}",
                      "nf": None, "status": "delivered"})
        i += 1
    for _ in range(n_hoy):
        # NOW = 10:30 local; +1 h..+4 h sigue siendo HOY en la zona real.
        filas.append({"id": f"r{i:04d}", "contenido": f"hoy {i}",
                      "nf": NOW + timedelta(hours=1 + i % 4), "status": "scheduled"})
        i += 1
    for _ in range(n_prox):
        filas.append({"id": f"r{i:04d}", "contenido": f"proximo {i}",
                      "nf": NOW + timedelta(days=3 + i % 2), "status": "scheduled"})
        i += 1
    for k in range(5):
        filas.append({"id": f"h{k:04d}", "contenido": f"terminado {k}",
                      "nf": None, "status": "completed"})
    return filas


class TestTamanoDePagina:
    def test_tamano_unico_documentado(self) -> None:
        assert TAMANO_PAGINA == 50


class TestInventarioPorPaginas:
    @pytest.mark.asyncio
    async def test_pagina_acotada_orden_total_y_totales(self, tmp_path) -> None:  # noqa: ANN001
        db, facade, mem, *_ = await make(tmp_path)
        await sembrar_memorias(mem, db, 130, categorias=CATS, timestamps=TS)
        paginas = await recorrer_memoria(facade)
        assert [p.cargados for p in paginas] == [50, 50, 30]
        assert paginas[0].total == 130 and paginas[-1].total == 130
        assert sum(paginas[0].totales.values()) == 130
        ids = ids_de(paginas)
        assert len(ids) == 130 and len(set(ids)) == 130  # sin duplicados ni pérdidas
        # Orden de categorías idéntico al visual del Desktop (no alfabético).
        cats = []
        for p in paginas:
            for g in p.grupos:
                if not cats or cats[-1] != g.categoria:
                    cats.append(g.categoria)
        assert cats == [c for c in ORDEN_DESKTOP if c in CATS]
        # Mismo contenido por categoría que el inventario completo.
        completo = await facade.get_memory_inventory(
            MemoryDisclosureProfile.DESKTOP_SHARED
        )
        por_cat_completo = {g.categoria: [f.candidate.memory_id for f in g.filas] for g in completo}
        por_cat_paginas: dict[str, list[str]] = {}
        for p in paginas:
            for g in p.grupos:
                por_cat_paginas.setdefault(g.categoria, []).extend(
                    f.candidate.memory_id for f in g.filas
                )
        assert por_cat_paginas == por_cat_completo
        # El total por categoría es el REAL, no lo cargado en la página.
        for p in paginas:
            for g in p.grupos:
                assert g.total == len(por_cat_completo[g.categoria])
                assert p.totales[g.categoria] == g.total

    @pytest.mark.asyncio
    async def test_desktop_vela_y_descifra_solo_la_pagina(self, tmp_path, monkeypatch) -> None:  # noqa: ANN001
        db, facade, mem, *_ = await make(tmp_path)
        await sembrar_memorias(mem, db, 130, categorias=CATS, timestamps=TS)
        abiertos = 0
        original = mem._envelope.open

        def contar(*a, **k):  # noqa: ANN001, ANN202
            nonlocal abiertos
            abiertos += 1
            return original(*a, **k)

        monkeypatch.setattr(mem._envelope, "open", contar)
        pagina = await facade.get_memory_inventory_page(
            MemoryDisclosureProfile.DESKTOP_SHARED
        )
        filas = [f for g in pagina.grupos for f in g.filas]
        assert len(filas) == 50
        everyday = [f for f in filas if not f.protegido]
        protegidos = [f for f in filas if f.protegido]
        assert protegidos and all(f.etiqueta == "" for f in protegidos)
        assert everyday and all(f.etiqueta for f in everyday)
        # Solo los sobres etiquetables DE LA PÁGINA (jamás los 130).
        assert abiertos == len(everyday)

    @pytest.mark.asyncio
    async def test_ambient_y_perfil_desconocido(self, tmp_path) -> None:  # noqa: ANN001
        db, facade, mem, *_ = await make(tmp_path)
        await sembrar_memorias(mem, db, 12, categorias=CATS, timestamps=TS)
        pagina = await facade.get_memory_inventory_page(MemoryDisclosureProfile.AMBIENT)
        assert pagina.cargados == 12 and pagina.cursor_siguiente is None
        with pytest.raises(ValueError):
            await facade.get_memory_inventory_page("ambient")  # type: ignore[arg-type]

    @pytest.mark.asyncio
    async def test_sin_servicio_pagina_vacia(self) -> None:
        facade = PresentationFacade(
            provider_name="fake", conversation=None, session=None, budget=None,
            memory_service=None, timezone_name=TZ,
        )
        pagina = await facade.get_memory_inventory_page()
        assert pagina.cargados == 0 and pagina.total == 0
        assert pagina.cursor_siguiente is None

    @pytest.mark.asyncio
    async def test_cursor_de_otra_posicion_no_duplica_ni_pierde(self, tmp_path) -> None:  # noqa: ANN001
        """Insertar entre páginas: lo nuevo con timestamp posterior queda ANTES
        del cursor y no aparece al seguir (sin duplicados); lo antiguo después
        del cursor sí aparece. Un refresco desde la primera página lo trae."""
        db, facade, mem, *_ = await make(tmp_path)
        await sembrar_memorias(mem, db, 60, categorias=("cotidiano",), timestamps=TS)
        p1 = await facade.get_memory_inventory_page(MemoryDisclosureProfile.DESKTOP_SHARED)
        assert p1.cursor_siguiente is not None
        await sembrar_memorias(
            mem, db, 1, categorias=("cotidiano",), timestamps=(NOW,), prefijo="nuevo",
        )
        await sembrar_memorias(
            mem, db, 1, categorias=("cotidiano",),
            timestamps=(NOW - timedelta(days=30),), prefijo="viejo",
        )
        p2 = await facade.get_memory_inventory_page(
            MemoryDisclosureProfile.DESKTOP_SHARED, p1.cursor_siguiente
        )
        ids = ids_de([p1, p2])
        assert len(ids) == len(set(ids))
        assert "viejo000000" in ids and "nuevo000000" not in ids
        assert p2.total == 62  # el total ya refleja lo nuevo
        fresco = await recorrer_memoria(facade)
        assert ids_de(fresco)[0] == "nuevo000000"

    def test_cursor_estricto_y_repr_sin_contenido(self) -> None:
        with pytest.raises(ValidationError):
            MemoriaCursorDTO(rango=-1, updated_at_iso="x", memory_id="m")
        with pytest.raises(ValidationError):
            MemoriaCursorDTO(rango="1", updated_at_iso="x", memory_id="m")  # type: ignore[arg-type]
        with pytest.raises(ValidationError):
            MemoriaCursorDTO(rango=1, updated_at_iso="x", memory_id="m", extra=1)  # type: ignore[call-arg]
        pagina = MemoryInventoryPageDTO()
        assert "cargados=0" in repr(pagina) and "grupos" not in repr(pagina)


class TestTableroPorPaginas:
    @pytest.mark.asyncio
    async def test_pagina_acotada_secciones_totales_e_historial(self, tmp_path) -> None:  # noqa: ANN001
        db, facade, *_ = await make(tmp_path)
        await sembrar_recordatorios(db, FieldCrypto(KEY), filas_recordatorios())
        paginas = await recorrer_tablero(facade)
        assert [p.cargados for p in paginas] == [50, 50, 20]
        p1 = paginas[0]
        assert p1.total_activos == 120 and p1.totales == (60, 30, 30)
        # Sección 0 primero: vencidos (nf ascendente) y luego entregados ('~').
        assert len(p1.pendientes) == 50 and not p1.hoy and not p1.proximos
        assert len(paginas[1].pendientes) == 10 and len(paginas[1].hoy) == 30
        assert len(paginas[1].proximos) == 10 and len(paginas[2].proximos) == 20
        # Historial SOLO con la primera página.
        assert len(p1.historial) == 5 and p1.historial_total == 5
        assert paginas[1].historial == () and paginas[1].historial_total == 0
        # Misma partición que el tablero completo, sin duplicados ni pérdidas.
        completo = await facade.get_reminders_board()
        for seccion in ("pendientes", "hoy", "proximos"):
            ids = [c.reminder_id for p in paginas for c in getattr(p, seccion)]
            assert len(ids) == len(set(ids))
            assert set(ids) == {c.reminder_id for c in getattr(completo, seccion)}
        # Atraso coherente con la referencia: vencidos y entregados atrasados.
        assert all(c.atrasado for c in p1.pendientes)
        assert not any(c.atrasado for c in paginas[1].hoy)

    @pytest.mark.asyncio
    async def test_referencia_fijada_para_toda_la_secuencia(self, tmp_path) -> None:  # noqa: ANN001
        db, facade, mem, rem, session, clock = await make(tmp_path)
        await sembrar_recordatorios(db, FieldCrypto(KEY), filas_recordatorios())
        p1 = await facade.get_reminders_board_page()
        assert p1.cursor_siguiente is not None
        assert p1.cursor_siguiente.referencia_iso == p1.referencia_iso
        # El reloj avanza dos días entre páginas: los de HOY ya habrían vencido…
        clock.m = NOW + timedelta(days=2)
        p2 = await facade.get_reminders_board_page(p1.cursor_siguiente)
        # …pero la secuencia conserva la referencia: siguen en Hoy y sin atraso.
        assert p2.referencia_iso == p1.referencia_iso
        assert len(p2.hoy) == 30 and not any(c.atrasado for c in p2.hoy)
        # Un tablero FRESCO (sin cursor) fija una referencia nueva.
        fresco = await facade.get_reminders_board_page()
        assert fresco.referencia_iso != p1.referencia_iso
        # 60 pendientes + 30 de «hoy» ya vencidos; los próximos (+3 días) siguen.
        assert fresco.totales == (90, 0, 30)
        assert all(c.atrasado for c in fresco.pendientes)

    @pytest.mark.asyncio
    async def test_sin_servicio_pagina_vacia_con_referencia(self) -> None:
        facade = PresentationFacade(
            provider_name="fake", conversation=None, session=None, budget=None,
            memory_service=None, timezone_name=TZ,
        )
        pagina = await facade.get_reminders_board_page()
        assert pagina.cargados == 0 and pagina.cursor_siguiente is None
        assert pagina.referencia_iso

    def test_cursor_estricto_y_repr_sin_contenido(self) -> None:
        with pytest.raises(ValidationError):
            RecordatorioCursorDTO(seccion=3, nf="~", reminder_id="r", referencia_iso="x")
        with pytest.raises(ValidationError):
            RecordatorioCursorDTO(seccion=0, nf="", reminder_id="r", referencia_iso="x")
        with pytest.raises(ValidationError):
            RecordatorioCursorDTO(
                seccion=0, nf="~", reminder_id="r", referencia_iso="x", extra=1,  # type: ignore[call-arg]
            )
        pagina = RemindersBoardPageDTO()
        assert "pendientes=0" in repr(pagina) and "contenido" not in repr(pagina)
