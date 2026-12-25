"""Auditoría adversarial autónoma de la consolidación pre-voz (Fase A, PV-6).

Sondas que la fase no cubría y ahora quedan como regresión: modificación de
filas entre páginas, migración 0014 (índice de EXPRESIÓN idéntico al rango de
la consulta y plan sin TEMP B-TREE), planes indexados del tablero y de Hoy,
sobre corrupto con la política vigente (fallo cerrado sin filtrar), total
múltiplo exacto de página, inventario vacío, cierre con página en vuelo,
ausencia de huérfanos y de señales duplicadas tras renders incrementales,
alternancia «pensando» sin referencias retenidas, y límites del día de Hoy
con DST, medianoche y cambio de año en la zona real. (El formato cerrado de
los cursores vive en `test_cursores_formato.py`.)
"""

from __future__ import annotations

import asyncio
import gc
import re
import weakref
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from asuna.core.memory.envelope import MemoryEnvelopeError
from asuna.core.reminders.service import ReminderService
from asuna.interfaces.presentation.dtos import MemoryDisclosureProfile
from asuna.security.crypto import FieldCrypto
from asuna.storage.db import transaction
from asuna.storage.migrations_runner import discover_migrations
from asuna.storage.repos.memories import _RANGO_CATEGORIA_SQL, sql_pagina_activa
from asuna.storage.repos.pending_actions import PendingActionsRepo
from asuna.storage.repos.proposal_reservations import ProposalReservationsRepo
from asuna.storage.repos.reminders import (
    RemindersRepo,
    sql_pagina_activa_tablero,
    sql_ventana_activa,
)
from asuna.storage.timefmt import to_utc_iso
from test_paginacion_fachada import TS, ids_de, recorrer_memoria
from test_paginacion_keyset import sembrar_memorias, sembrar_recordatorios
from test_presentation_facade import KEY, NOW, Clock, make

REPO = Path(__file__).resolve().parent.parent
MIGRACIONES = REPO / "src" / "asuna" / "storage" / "migrations"
DESKTOP = MemoryDisclosureProfile.DESKTOP_SHARED


async def _plan(db, sql: str, params: tuple) -> str:  # noqa: ANN001
    filas = await db.run(
        lambda conn: conn.execute("EXPLAIN QUERY PLAN " + sql, params).fetchall()
    )
    return " | ".join(str(f[3]) for f in filas)


# --------------------------------------------------------------------------
# A2 · almacenamiento y servicios
# --------------------------------------------------------------------------


class TestAlmacenamiento:
    @pytest.mark.asyncio
    async def test_modificacion_entre_paginas_ni_duplica_ni_rompe(self, tmp_path) -> None:  # noqa: ANN001
        """Una corrección mueve la fila al frente (updated_at más reciente).
        Continuar desde el cursor no la repite ni se detiene; un refresco la
        muestra una sola vez y al frente."""
        db, facade, mem, *_ = await make(tmp_path)
        await sembrar_memorias(mem, db, 130, categorias=("cotidiano",), timestamps=TS)
        p1 = await facade.get_memory_inventory_page(DESKTOP)
        vistos = ids_de([p1])
        resto_antes = ids_de(await _continuar(facade, p1.cursor_siguiente))
        objetivo_fuera = resto_antes[10]     # aún no mostrado
        objetivo_dentro = vistos[3]          # ya mostrado en la página 1
        nuevo = to_utc_iso(NOW)

        def corregir(conn) -> None:  # noqa: ANN001
            with transaction(conn):
                for mid in (objetivo_fuera, objetivo_dentro):
                    conn.execute(
                        "UPDATE memories SET updated_at = ? WHERE id = ?", (nuevo, mid)
                    )

        await db.run(corregir)
        continuacion = ids_de(await _continuar(facade, p1.cursor_siguiente))
        assert len(continuacion) == len(set(continuacion))
        assert not set(continuacion) & set(vistos)          # sin duplicados
        assert objetivo_fuera not in continuacion          # se movió al frente
        assert len(continuacion) == 130 - 50 - 1
        fresco = ids_de(await recorrer_memoria(facade))
        assert len(fresco) == 130 and len(set(fresco)) == 130
        assert set(fresco[:2]) == {objetivo_fuera, objetivo_dentro}

    def test_migracion_0014_indice_de_expresion_identico_al_rango(self) -> None:
        ruta = MIGRACIONES / "0014_indice_rango_memoria.sql"
        sql = ruta.read_text(encoding="utf-8")
        sentencias = "\n".join(
            linea for linea in sql.splitlines() if not linea.strip().startswith("--")
        )
        assert "CREATE INDEX IF NOT EXISTS idx_memories_active_rango" in sentencias
        for prohibido in ("ALTER", "DROP", "UPDATE", "DELETE", "INSERT", "CREATE TABLE"):
            assert not re.search(rf"\b{prohibido}\b", sentencias), prohibido
        expresion = re.search(r"\((CASE.*?END)\)", sentencias, re.S).group(1)
        assert " ".join(expresion.split()) == " ".join(_RANGO_CATEGORIA_SQL.split())
        nombres = [m.name for m in discover_migrations(MIGRACIONES)]
        assert nombres[13] == "0014_indice_rango_memoria.sql" and len(nombres) == 27
        # Las anteriores no se renumeran ni se tocan; 0015 (enlaces, M2-B1) va después.
        assert nombres[12] == "0013_paginacion_keyset.sql"
        assert nombres[14] == "0015_memory_links.sql"
        assert nombres[15] == "0016_revision_de_contexto.sql"  # M2-C: revisión de invalidación (aditiva)
        assert nombres[17] == "0018_confirm_ledger_enlaces.sql"  # M2-D3: ledger de enlaces
        assert nombres[18] == "0019_conversation_documents.sql"  # PDF por conversación
        assert nombres[19:] == [
            "0020_study_spaces.sql", "0021_memory_semantic.sql",
            "0022_daily_routine.sql", "0023_brightspace_agenda.sql",
            "0024_local_exports.sql", "0025_notion_notes.sql",
            "0026_hands_tasks.sql",  # Manos: diario de tareas + dominio 'hands'
            "0027_shared_memory.sql",  # Memoria compartida entre aparatos (aditiva)
        ]

    @pytest.mark.asyncio
    async def test_plan_memoria_usa_el_indice_de_expresion_sin_temp_btree(self, tmp_path) -> None:  # noqa: ANN001
        db, facade, mem, *_ = await make(tmp_path)
        await sembrar_memorias(mem, db, 300, categorias=("cotidiano", "salud"), timestamps=TS)
        plan1 = await _plan(db, sql_pagina_activa(False), ("max", 51))
        plan2 = await _plan(
            db, sql_pagina_activa(True),
            ("max", 1, 1, to_utc_iso(NOW), to_utc_iso(NOW), "m000010", 51),
        )
        for plan in (plan1, plan2):
            assert "idx_memories_active_rango" in plan, plan
            assert "TEMP B-TREE" not in plan, plan
            assert "SCAN memories" not in plan, plan
        # Y sigue devolviendo lo mismo que el recorrido de referencia.
        paginas = await recorrer_memoria(facade)
        ids = ids_de(paginas)
        assert len(ids) == 300 and len(set(ids)) == 300

    @pytest.mark.asyncio
    async def test_planes_de_tablero_y_hoy_indexados(self, tmp_path) -> None:  # noqa: ANN001
        db, facade, mem, rem, *_ = await make(tmp_path)
        ini, fin = rem._limites_de_hoy(NOW)
        ahora, ini_iso, fin_iso = to_utc_iso(NOW), to_utc_iso(ini), to_utc_iso(fin)
        tablero = await _plan(db, sql_pagina_activa_tablero(False), (ahora, ini_iso, fin_iso, 51))
        assert "USING INDEX" in tablero or "COVERING INDEX" in tablero, tablero
        assert "SCAN reminders" not in tablero, tablero
        ventana = await _plan(db, sql_ventana_activa(), (ini_iso, fin_iso, 200))
        assert "next_fire_utc>?" in ventana and "next_fire_utc<?" in ventana, ventana
        assert "SCAN reminders" not in ventana, ventana
        # Documentado (P2-6): el tablero ordena secciones calculadas con la
        # referencia y por eso sí usa un TEMP B-TREE sobre los activos.
        assert "TEMP B-TREE" in tablero

    @pytest.mark.asyncio
    async def test_sobre_corrupto_falla_cerrado_sin_filtrar(self, tmp_path) -> None:  # noqa: ANN001
        """Política vigente (igual que el inventario completo): un sobre que no
        abre invalida la página entera; nunca una fila a medias ni contenido
        en el error."""
        db, facade, mem, *_ = await make(tmp_path)
        ids = await sembrar_memorias(mem, db, 60, categorias=("cotidiano",), timestamps=TS)
        corrupto = ids[1]  # i=1 → everyday: su sobre SÍ se abre en Desktop

        def corromper(conn) -> None:  # noqa: ANN001
            with transaction(conn):
                conn.execute(
                    "UPDATE memories SET content_ciphertext = ? WHERE id = ?",
                    (b"\x00corrupto", corrupto),
                )

        await db.run(corromper)
        with pytest.raises(MemoryEnvelopeError) as exc_pagina:
            await facade.get_memory_inventory_page(DESKTOP)
        with pytest.raises(MemoryEnvelopeError):
            await facade.get_memory_inventory(DESKTOP)
        assert "Contenido" not in str(exc_pagina.value)

    @pytest.mark.asyncio
    async def test_total_multiplo_exacto_de_pagina_y_vacio(self, tmp_path) -> None:  # noqa: ANN001
        db, facade, mem, *_ = await make(tmp_path)
        vacio = await facade.get_memory_inventory_page(DESKTOP)
        assert vacio.cargados == 0 and vacio.total == 0 and vacio.cursor_siguiente is None
        tablero_vacio = await facade.get_reminders_board_page()
        assert tablero_vacio.cargados == 0 and tablero_vacio.totales == (0, 0, 0)
        assert tablero_vacio.cursor_siguiente is None
        await sembrar_memorias(mem, db, 100, categorias=("cotidiano",), timestamps=TS)
        paginas = await recorrer_memoria(facade)
        assert [p.cargados for p in paginas] == [50, 50]
        assert paginas[-1].cursor_siguiente is None  # sin tercera página vacía


async def _continuar(facade, cursor):  # noqa: ANN001, ANN201
    paginas = []
    while cursor is not None:
        pagina = await facade.get_memory_inventory_page(DESKTOP, cursor)
        paginas.append(pagina)
        cursor = pagina.cursor_siguiente
    return paginas


# --------------------------------------------------------------------------
# A3 · controladores y vistas
# --------------------------------------------------------------------------


class TestControladores:
    @pytest.mark.asyncio
    async def test_cierre_con_pagina_en_vuelo_memoria(self) -> None:
        from asuna.interfaces.desktop.controllers.memory import MemoryState
        from test_paginacion_controladores import PagedMemoryFacade, memoria_visible, pasos

        f = PagedMemoryFacade()
        f.page_gate = asyncio.Event()
        ctrl, view, tr = await memoria_visible(f)
        ctrl.load_more()
        await pasos()
        renders = len(view.snapshots)
        await ctrl.aclose()
        assert ctrl.state is MemoryState.CLOSED
        f.page_gate.set()
        await pasos()
        assert len(view.snapshots) == renders  # la página en vuelo murió con el cierre
        assert all(t.done() for t in tr.tasks)

    @pytest.mark.asyncio
    async def test_cierre_con_pagina_en_vuelo_recordatorios(self) -> None:
        from asuna.interfaces.desktop.controllers.reminders import RemindersState
        from test_paginacion_controladores import PagedRemindersFacade, pasos, tablero_visible

        f = PagedRemindersFacade()
        f.page_gate = asyncio.Event()
        ctrl, view, tr = await tablero_visible(f)
        ctrl.load_more()
        await pasos()
        renders = len(view.snapshots)
        await ctrl.aclose()
        assert ctrl.state is RemindersState.CLOSED
        f.page_gate.set()
        await pasos()
        assert len(view.snapshots) == renders
        assert all(t.done() for t in tr.tasks)

    @pytest.mark.asyncio
    async def test_total_multiplo_exacto_sin_tercera_consulta(self) -> None:
        from test_paginacion_controladores import PagedMemoryFacade, memoria_visible, pasos

        f = PagedMemoryFacade(n=100, corte=100)
        ctrl, view, tr = await memoria_visible(f)
        ctrl.load_more()
        await pasos()
        s = view.last
        assert (s.paginacion.cargados, s.paginacion.paginas, s.paginacion.hay_mas) == (100, 2, False)
        assert f.page_calls == [None, "m0049"]
        ctrl.load_more()
        await pasos()
        assert f.page_calls == [None, "m0049"]


@pytest.mark.usefixtures("qtbot")
class TestVistas:
    def test_sin_huerfanos_ni_senales_duplicadas_tras_renders_incrementales(self, qtbot) -> None:  # noqa: ANN001
        pytest.importorskip("PySide6")
        from PySide6.QtCore import QCoreApplication, QEvent
        from PySide6.QtWidgets import QApplication, QWidget

        from asuna.interfaces.desktop.controllers.memory import MemoryGroupView
        from asuna.interfaces.desktop.views.memory import MemoryView
        from asuna.interfaces.desktop.widgets.paginacion import BotonCargarMas
        from test_desktop_memory_view import snap
        from test_paginacion_vista import filas_memoria, pag

        def asentar() -> None:
            QApplication.processEvents()
            QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
            QApplication.processEvents()

        view = MemoryView()
        qtbot.addWidget(view)
        emitidos: list[int] = []
        view.load_more_requested.connect(lambda: emitidos.append(1))
        conteos = []
        for k in range(1, 6):
            view.render(snap(
                grupos=(MemoryGroupView(categoria="Cotidiano", filas=filas_memoria(50 * k), total=300),),
                paginacion=pag(cargados=50 * k, total=300, paginas=k),
                foco=f"fila:m{50 * (k - 1):04d}" if k > 1 else None,
            ))
            asentar()
            botones = view.findChildren(BotonCargarMas)
            assert len(botones) == 1, f"página {k}: {len(botones)} controles"
            conteos.append(len(view.findChildren(QWidget)))
        # Crecimiento por página CONSTANTE (solo las filas nuevas + la cola).
        deltas = [b - a for a, b in zip(conteos, conteos[1:])]
        assert len(set(deltas)) == 1, deltas
        # Una sola señal por clic, sin conexiones acumuladas de cola en cola.
        view.findChildren(BotonCargarMas)[0].click()
        assert emitidos == [1]

    def test_alternar_pensando_meseta_y_sin_referencias_retenidas(self, qtbot) -> None:  # noqa: ANN001
        pytest.importorskip("PySide6")
        import shiboken6
        from PySide6.QtCore import QCoreApplication, QEvent
        from PySide6.QtWidgets import QApplication, QWidget

        from asuna.interfaces.desktop import fake_facade
        from asuna.interfaces.desktop.views.conversation import ConversationView

        def asentar() -> None:
            QApplication.processEvents()
            QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
            QApplication.processEvents()

        view = ConversationView()
        qtbot.addWidget(view)
        vivos: list[int] = []
        indicadores: list[weakref.ref] = []
        for i in range(40):
            view.render(
                fake_facade.conversation_thinking() if i % 2 else fake_facade.conversation_history()
            )
            asentar()
            if i % 2 and view._thinking is not None:
                indicadores.append(weakref.ref(view._thinking))
            vivos.append(len(view.findChildren(QWidget)))
        gc.collect()
        asentar()
        # Meseta por paridad en el último tercio.
        for paridad in (0, 1):
            cola = vivos[paridad::2][-6:]
            assert max(cola) - min(cola) <= 2, cola
        # Ningún indicador anterior sigue vivo: ni envoltorio ni objeto C++.
        muertos = sum(1 for r in indicadores[:-1] if r() is None or not shiboken6.isValid(r()))
        assert muertos == len(indicadores) - 1, (muertos, len(indicadores))


# --------------------------------------------------------------------------
# A4 · Hoy: límites del día en la zona real
# --------------------------------------------------------------------------


def _servicio_madrid(db, clock) -> ReminderService:  # noqa: ANN001
    return ReminderService(
        RemindersRepo(db), PendingActionsRepo(db), FieldCrypto(KEY),
        timezone_name="Europe/Madrid", owner_id="max",
        reservations=ProposalReservationsRepo(db), clock=clock,
    )


class TestHoyLimites:
    @pytest.mark.asyncio
    async def test_dst_medianoche_y_cambio_de_ano(self, tmp_path) -> None:  # noqa: ANN001
        db, *_ = await make(tmp_path)
        madrid = ZoneInfo("Europe/Madrid")
        rem = _servicio_madrid(db, Clock(NOW))
        # Día de 23 h (entra el horario de verano) y de 25 h (sale).
        ini, fin = rem._limites_de_hoy(datetime(2026, 3, 29, 12, tzinfo=madrid))
        assert fin - ini == timedelta(hours=23)
        ini, fin = rem._limites_de_hoy(datetime(2026, 10, 25, 12, tzinfo=madrid))
        assert fin - ini == timedelta(hours=25)
        # Un segundo antes de medianoche del 31 de diciembre: sigue siendo ese día.
        ini, fin = rem._limites_de_hoy(datetime(2026, 12, 31, 23, 59, 59, tzinfo=madrid))
        assert ini == datetime(2026, 12, 31, tzinfo=madrid)
        assert fin == datetime(2027, 1, 1, tzinfo=madrid)
        # Medianoche exacta: ya es el día siguiente (cambio de año).
        ini2, fin2 = rem._limites_de_hoy(datetime(2027, 1, 1, 0, 0, 0, tzinfo=madrid))
        assert ini2 == fin and fin2 == datetime(2027, 1, 2, tzinfo=madrid)

    @pytest.mark.asyncio
    async def test_bordes_exactos_y_solo_estados_activos(self, tmp_path) -> None:  # noqa: ANN001
        db, *_ = await make(tmp_path)
        madrid = ZoneInfo("Europe/Madrid")
        ahora = datetime(2026, 10, 25, 12, tzinfo=madrid)  # día de 25 h
        rem = _servicio_madrid(db, Clock(ahora))
        ini, fin = rem._limites_de_hoy(ahora)
        filas = [
            {"id": "borde_ini", "contenido": "en el inicio", "nf": ini, "status": "scheduled"},
            {"id": "ultimo_seg", "contenido": "ultimo segundo", "nf": fin - timedelta(seconds=1), "status": "claimed"},
            {"id": "entregado_hoy", "contenido": "entregado con proximo", "nf": ahora, "status": "delivered"},
            {"id": "borde_fin", "contenido": "ya es manana", "nf": fin, "status": "scheduled"},
            {"id": "ayer", "contenido": "ayer", "nf": ini - timedelta(seconds=1), "status": "scheduled"},
            {"id": "completado", "contenido": "terminado hoy", "nf": ahora, "status": "completed"},
            {"id": "cancelado", "contenido": "cancelado hoy", "nf": ahora, "status": "cancelled"},
            {"id": "fallido", "contenido": "fallido hoy", "nf": ahora, "status": "failed"},
            {"id": "sin_proximo", "contenido": "entregado sin proximo", "nf": None, "status": "delivered"},
        ]
        await sembrar_recordatorios(db, FieldCrypto(KEY), filas)
        hoy = await rem.list_reminders_today(now=ahora)
        assert [v.id for v in hoy.items] == ["borde_ini", "entregado_hoy", "ultimo_seg"]
        assert hoy.total == 3
        # Equivalencia con el filtro previo en Python sobre todos los activos.
        legado = [
            v.id for v in await rem.list_reminders(include_finished=False)
            if v.next_fire_utc is not None
            and v.next_fire_utc.astimezone(madrid).date() == ahora.date()
        ]
        assert legado == [v.id for v in hoy.items]
