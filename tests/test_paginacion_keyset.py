"""Consolidación pre-voz — paginación real por keyset (capa de almacenamiento
y servicios) para el inventario activo de memoria y el tablero activo de
recordatorios.

Contrato: consulta ACOTADA en SQL (LIMIT + 1), orden total determinista
idéntico al visual, cursor tipado por posición exacta, sin duplicados ni
pérdidas con timestamps iguales e inserciones entre páginas, descifrado solo
de la página, conteos sin descifrar y compatibilidad con los datos existentes
(migración aditiva de índices).
"""

from __future__ import annotations

import math
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError

from asuna.core.memory.models import (
    CategoryGeneral,
    MemoryClass,
    MemoryEnvelope,
    ProvenanceKind,
    Sensitivity,
)
from asuna.storage.db import Database, transaction
from asuna.storage.migrations_runner import apply_migrations, discover_migrations
from asuna.storage.repos.memories import (
    CATEGORIAS_ORDEN,
    MemoriaKeyset,
    MemoriesRepo,
    MemoryRow,
    insert_proposal_on_conn,
)
from asuna.storage.repos.reminders import RecordatorioKeyset, RemindersRepo
from asuna.storage.timefmt import to_utc_iso
from test_memory_service import NOW, Clock, make_db, service_for
from test_reminder_service import START, make_harness

REPO = Path(__file__).resolve().parent.parent
ZONA = ZoneInfo("America/Mexico_City")
PAGINA = 50


# --- Siembra masiva --------------------------------------------------------------


async def sembrar_memorias(
    svc, db: Database, n: int, *, categorias: tuple[str, ...], timestamps: tuple[datetime, ...],  # noqa: ANN001
    prefijo: str = "m",
) -> list[str]:
    """Inserta `n` recuerdos ACTIVOS en UNA transacción (sobres sellados
    coherentes con la fila) y devuelve sus ids."""
    filas: list[MemoryRow] = []
    for i in range(n):
        mid = f"{prefijo}{i:06d}"
        cat = categorias[i % len(categorias)]
        sens = Sensitivity.PRIVATE if i % 5 == 0 else Sensitivity.EVERYDAY
        contenido = f"Contenido {prefijo} {i}"
        envelope = MemoryEnvelope(
            memory_id=mid, owner_id="max", memory_class=MemoryClass.PRACTICAL_FACT,
            sensitivity=sens, provenance_kind=ProvenanceKind.EXPLICIT_REQUEST,
            provenance_at="2026-07-22", content=contenido,
        )
        filas.append(MemoryRow(
            id=mid, owner_id="max", status="active",
            **{"class": MemoryClass.PRACTICAL_FACT.value}, sensitivity=sens.value,
            content_ciphertext=svc._envelope.seal(envelope),
            canonical_hmac=svc._canonical_hmac(MemoryClass.PRACTICAL_FACT, contenido),
            category_general=cat, created_at=NOW,
            updated_at=timestamps[i % len(timestamps)],
            idempotency_key=f"mem:max:{mid}",
        ))

    def work(conn: sqlite3.Connection) -> None:
        with transaction(conn):
            for row in filas:
                insert_proposal_on_conn(conn, row, ())

    await db.run(work)
    return [f.id for f in filas]


def clave_memoria(row: MemoryRow) -> tuple[int, str, str]:
    """Orden total esperado: rango de categoría, updated_at DESC, id ASC. Se
    compara el ISO almacenado, igual que SQLite."""
    iso = to_utc_iso(row.updated_at)
    return (CATEGORIAS_ORDEN.index(row.category_general), iso, row.id)


def ordenar_memorias(rows: list[MemoryRow]) -> list[str]:
    return [
        r.id for r in sorted(
            rows, key=lambda r: (clave_memoria(r)[0], _inverso(clave_memoria(r)[1]), r.id)
        )
    ]


def _inverso(iso: str) -> tuple[int, ...]:
    # updated_at DESC en comparación binaria: invierte cada byte.
    return tuple(255 - b for b in iso.encode("utf-8"))


async def recorrer_memorias(repo: MemoriesRepo, limit: int = PAGINA) -> tuple[list[str], int]:
    ids: list[str] = []
    cursor: MemoriaKeyset | None = None
    paginas = 0
    while True:
        rows, cursor = await repo.list_active_page("max", limit=limit, after=cursor)
        paginas += 1
        ids.extend(r.id for r in rows)
        assert len(rows) <= limit
        if cursor is None:
            break
    return ids, paginas


async def sembrar_recordatorios(db: Database, crypto, filas: list[dict]) -> None:  # noqa: ANN001
    """Inserta recordatorios en UNA transacción con la misma sentencia que
    `RemindersRepo.insert` (contenido cifrado con el crypto del arnés)."""

    def work(conn: sqlite3.Connection) -> None:
        with transaction(conn):
            for f in filas:
                conn.execute(
                    "INSERT INTO reminders"
                    " (id, content_ciphertext, timezone, local_time,"
                    "  recurrence_kind, time_local, days_of_week,"
                    "  day_of_month, monthly_policy, interval_seconds,"
                    "  until_utc, next_fire_utc, status, attempt_count,"
                    "  claimed_by, lease_expires_utc, idempotency_key,"
                    "  created_at, updated_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        f["id"], crypto.encrypt(f["contenido"].encode("utf-8")),
                        "America/Mexico_City", "2026-07-22 08:00", "once", None, None,
                        None, None, None, None,
                        to_utc_iso(f["nf"]) if f["nf"] is not None else None,
                        f["status"], 0, None, None, f"reminder:{f['id']}",
                        to_utc_iso(START), to_utc_iso(START),
                    ),
                )

    await db.run(work)


def seccion_esperada(status: str, nf: datetime | None, now: datetime) -> int:
    """Clasificación de la fachada (`get_reminders_board`)."""
    if status == "delivered" or (nf is not None and nf <= now):
        return 0
    if nf is not None and nf.astimezone(ZONA).date() == now.astimezone(ZONA).date():
        return 1
    return 2


def clave_recordatorio(f: dict, now: datetime) -> tuple[int, str, str]:
    nf = to_utc_iso(f["nf"]) if f["nf"] is not None else "~"
    return (seccion_esperada(f["status"], f["nf"], now), nf, f["id"])


# --- Migración aditiva ---------------------------------------------------------------


class TestMigracion:
    def test_migracion_0013_es_solo_indices_aditivos(self) -> None:
        ruta = REPO / "src" / "asuna" / "storage" / "migrations" / "0013_paginacion_keyset.sql"
        import re

        # Solo sentencias (sin comentarios); palabras completas: `updated_at`
        # no es UPDATE.
        sentencias = "\n".join(
            linea for linea in ruta.read_text(encoding="utf-8").splitlines()
            if not linea.strip().startswith("--")
        ).upper()
        assert sentencias.count("CREATE INDEX") == 2
        for prohibido in ("DROP", "ALTER", "DELETE", "UPDATE", "INSERT", "CREATE TABLE"):
            assert re.search(rf"\b{prohibido}\b", sentencias) is None, prohibido
        nombres = [m.name for m in discover_migrations(ruta.parent)]
        assert "0013_paginacion_keyset.sql" in nombres
        assert nombres[13] == "0014_indice_rango_memoria.sql"  # PV-6: índice de expresión
        assert nombres[14] == "0015_memory_links.sql"  # M2-B1: enlaces (solo aditiva)
        assert nombres[15] == "0016_revision_de_contexto.sql"  # M2-C: revisión de invalidación (aditiva)
        assert nombres[17] == "0018_confirm_ledger_enlaces.sql"  # M2-D3: ledger de enlaces

    async def test_base_existente_sin_indice_migra_sin_perder_datos(self, tmp_path: Path) -> None:
        db = await make_db(tmp_path)
        try:
            svc = service_for(db, Clock(NOW))
            ids = await sembrar_memorias(svc, db, 30, categorias=("cotidiano",), timestamps=(NOW,))
            # Simula una base anterior a 0013: retira los índices y el registro.
            def quitar(conn: sqlite3.Connection) -> None:
                with transaction(conn):
                    conn.execute("DROP INDEX IF EXISTS idx_memories_active_keyset")
                    conn.execute("DROP INDEX IF EXISTS idx_reminders_active_keyset")
                    conn.execute("DELETE FROM schema_migrations WHERE name LIKE '0013_%'")
            await db.run(quitar)
            await apply_migrations(db)  # re-aplica solo la 0013
            rows, _ = await MemoriesRepo(db).list_active_page("max", limit=100)
            assert sorted(r.id for r in rows) == sorted(ids)
            indices = await db.fetch_all("SELECT name FROM sqlite_master WHERE type = 'index'")
            nombres = {r["name"] for r in indices}
            assert {"idx_memories_active_keyset", "idx_reminders_active_keyset"} <= nombres
        finally:
            await db.close()


# --- Memoria: keyset ---------------------------------------------------------------------


class TestMemoriaKeyset:
    def test_orden_de_categorias_es_el_del_modelo_y_del_desktop(self) -> None:
        from asuna.interfaces.desktop.controllers.memory import _CATEGORY_ORDER

        assert CATEGORIAS_ORDEN == tuple(c.value for c in CategoryGeneral)
        assert CATEGORIAS_ORDEN == _CATEGORY_ORDER

    def test_cursor_tipado_estricto(self) -> None:
        c = MemoriaKeyset(rango=1, updated_at_iso="2026-07-22T16:00:00+00:00", id="m1")
        with pytest.raises(ValidationError):
            c.id = "otro"  # type: ignore[misc]
        for malo in (
            {"rango": "1", "updated_at_iso": "x", "id": "m"},
            {"rango": -1, "updated_at_iso": "x", "id": "m"},
            {"rango": 1, "updated_at_iso": "", "id": "m"},
            {"rango": 1, "updated_at_iso": "x", "id": "m", "contenido": "no"},
        ):
            with pytest.raises(ValidationError):
                MemoriaKeyset(**malo)  # type: ignore[arg-type]
        assert "Contenido" not in repr(c)

    async def test_3000_recuerdos_paginas_sin_duplicados_ni_perdidas(self, tmp_path: Path) -> None:
        db = await make_db(tmp_path)
        try:
            svc = service_for(db, Clock(NOW))
            # Solo 4 timestamps distintos: MUCHOS empates que exigen desempate por id.
            ts = tuple(NOW - timedelta(minutes=k) for k in (0, 7, 30, 90))
            categorias = tuple(CATEGORIAS_ORDEN)
            ids = await sembrar_memorias(svc, db, 3000, categorias=categorias, timestamps=ts)
            repo = MemoriesRepo(db)
            completo = await repo.list_active("max")
            esperado = ordenar_memorias(completo)
            paginado, paginas = await recorrer_memorias(repo)
            assert paginado == esperado
            assert len(paginado) == len(set(paginado)) == 3000 == len(ids)
            assert paginas == math.ceil(3000 / PAGINA)
            # Conteos por categoría sin descifrar.
            conteos = await repo.count_active_by_category("max")
            assert sum(conteos.values()) == 3000
            assert set(conteos) == set(categorias)
        finally:
            await db.close()

    async def test_timestamps_todos_iguales_orden_por_id(self, tmp_path: Path) -> None:
        db = await make_db(tmp_path)
        try:
            svc = service_for(db, Clock(NOW))
            ids = await sembrar_memorias(svc, db, 500, categorias=("personas", "cotidiano"), timestamps=(NOW,))
            repo = MemoriesRepo(db)
            paginado, paginas = await recorrer_memorias(repo, limit=37)
            assert paginas == math.ceil(500 / 37)
            cot = sorted(i for k, i in enumerate(ids) if k % 2 == 1)
            per = sorted(i for k, i in enumerate(ids) if k % 2 == 0)
            assert paginado == cot + per  # cotidiano antes que personas; dentro, por id
        finally:
            await db.close()

    async def test_insercion_entre_paginas_no_duplica_ni_pierde(self, tmp_path: Path) -> None:
        db = await make_db(tmp_path)
        try:
            svc = service_for(db, Clock(NOW))
            base = await sembrar_memorias(svc, db, 120, categorias=("cotidiano", "otros"), timestamps=(NOW,))
            repo = MemoriesRepo(db)
            p1, cursor = await repo.list_active_page("max", limit=PAGINA)
            assert cursor is not None
            # Mientras la página 1 está en pantalla: un recuerdo NUEVO (más
            # reciente, antes del cursor) y uno antiguo en 'otros' (después).
            nuevos = await sembrar_memorias(
                svc, db, 1, categorias=("cotidiano",), timestamps=(NOW + timedelta(minutes=1),), prefijo="nuevo"
            )
            viejos = await sembrar_memorias(
                svc, db, 1, categorias=("otros",), timestamps=(NOW - timedelta(days=1),), prefijo="viejo"
            )
            ids = [r.id for r in p1]
            while cursor is not None:
                rows, cursor = await repo.list_active_page("max", limit=PAGINA, after=cursor)
                ids.extend(r.id for r in rows)
            assert len(ids) == len(set(ids))  # cero duplicados
            assert viejos[0] in ids  # posterior al cursor: aparece al seguir
            assert nuevos[0] not in ids  # anterior al cursor: aparece al refrescar
            assert set(base) <= set(ids)  # ninguna pérdida de lo existente
            completo, _ = await recorrer_memorias(repo)
            assert completo.count(nuevos[0]) == 1 and completo.count(viejos[0]) == 1
            assert len(completo) == 122
        finally:
            await db.close()

    async def test_olvidar_entre_paginas_no_pierde_el_resto(self, tmp_path: Path) -> None:
        db = await make_db(tmp_path)
        try:
            svc = service_for(db, Clock(NOW))
            ids = await sembrar_memorias(svc, db, 130, categorias=("cotidiano",), timestamps=(NOW,))
            repo = MemoriesRepo(db)
            p1, cursor = await repo.list_active_page("max", limit=PAGINA)
            # Se olvida (borra) la última fila de la página 1 —el ancla del cursor—
            # y una de la página 2: el keyset sigue siendo válido.
            await db.execute("DELETE FROM memories WHERE id IN (?, ?)", (p1[-1].id, ids[70]))
            resto: list[str] = []
            while cursor is not None:
                rows, cursor = await repo.list_active_page("max", limit=PAGINA, after=cursor)
                resto.extend(r.id for r in rows)
            vistos = [r.id for r in p1] + resto
            assert len(vistos) == len(set(vistos))
            assert set(vistos) == set(ids) - {ids[70]}  # el ancla borrada ya se vio
        finally:
            await db.close()

    async def test_servicio_descifra_solo_la_pagina(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        db = await make_db(tmp_path)
        try:
            svc = service_for(db, Clock(NOW))
            await sembrar_memorias(svc, db, 400, categorias=("cotidiano",), timestamps=(NOW,))
            abiertos = {"n": 0}
            original = svc._open

            def contando(row):  # noqa: ANN001
                abiertos["n"] += 1
                return original(row)

            monkeypatch.setattr(svc, "_open", contando)
            pagina = await svc.summaries_page(limit=PAGINA, label_sensitivities=frozenset({Sensitivity.EVERYDAY}))
            assert len(pagina.items) == PAGINA and pagina.siguiente is not None
            assert pagina.total == 400 and pagina.conteos == {"cotidiano": 400}
            # Solo se abren los sobres etiquetables DE LA PÁGINA (4 de cada 5).
            assert abiertos["n"] == sum(1 for s in pagina.items if s.sensitivity is Sensitivity.EVERYDAY)
            assert abiertos["n"] <= PAGINA
            for s in pagina.items:
                if s.sensitivity is Sensitivity.PRIVATE:
                    assert s.label == "(privado)"
            assert "Contenido" not in repr(pagina)
            ultima = await svc.summaries_page(limit=PAGINA, after=pagina.siguiente)
            assert ultima.items[0].id not in {s.id for s in pagina.items}
        finally:
            await db.close()

    async def test_limite_invalido_falla_cerrado(self, tmp_path: Path) -> None:
        db = await make_db(tmp_path)
        try:
            with pytest.raises(ValueError):
                await MemoriesRepo(db).list_active_page("max", limit=0)
        finally:
            await db.close()


# --- Recordatorios: keyset ------------------------------------------------------------------


class TestRecordatoriosKeyset:
    def _filas(self, n: int, now: datetime) -> list[dict]:
        filas = []
        hoy_local = now.astimezone(ZONA).replace(hour=20, minute=0, second=0, microsecond=0)
        for i in range(n):
            k = i % 10
            if k == 0:
                status, nf = "delivered", None
            elif k == 1:
                status, nf = "scheduled", now - timedelta(hours=2)  # vencido
            elif k == 2:
                status, nf = "claimed", now - timedelta(minutes=1)  # claimed vencido
            elif k in (3, 4):
                status, nf = "scheduled", hoy_local.astimezone(timezone.utc)  # HOY, empates
            elif k == 5:
                status, nf = "scheduled", now + timedelta(minutes=30)  # hoy (dentro del rango)
            elif k == 6:
                status, nf = "completed", now - timedelta(days=3)  # terminal: fuera
            else:
                status, nf = "scheduled", now + timedelta(days=1 + (i % 40))  # próximos, empates
            filas.append({"id": f"r{i:06d}", "contenido": f"Recordatorio {i}", "status": status, "nf": nf})
        return filas

    async def test_3000_recordatorios_paginas_en_el_orden_del_tablero(self, tmp_path: Path) -> None:
        h = await make_harness(tmp_path)
        try:
            now = START
            filas = self._filas(3000, now)
            await sembrar_recordatorios(h.db, h.crypto, filas)
            activos = [f for f in filas if f["status"] in ("scheduled", "claimed", "delivered")]
            esperado = [f["id"] for f in sorted(activos, key=lambda f: clave_recordatorio(f, now))]
            repo = RemindersRepo(h.db)
            svc = h.service
            ini, fin = svc._limites_de_hoy(now)
            ids: list[str] = []
            secciones: list[int] = []
            cursor: RecordatorioKeyset | None = None
            paginas = 0
            while True:
                pares, cursor = await repo.list_active_page(
                    now_iso=to_utc_iso(now), hoy_ini_iso=to_utc_iso(ini), hoy_fin_iso=to_utc_iso(fin),
                    limit=PAGINA, after=cursor,
                )
                paginas += 1
                ids.extend(r.id for r, _ in pares)
                secciones.extend(s for _, s in pares)
                if cursor is None:
                    break
            assert ids == esperado
            assert len(ids) == len(set(ids)) == len(activos)
            assert paginas == math.ceil(len(activos) / PAGINA)
            assert secciones == sorted(secciones)  # pendientes → hoy → próximos
            por_id = {f["id"]: f for f in filas}
            for rid, s in zip(ids, secciones):
                assert s == seccion_esperada(por_id[rid]["status"], por_id[rid]["nf"], now)
            assert await repo.count_active() == len(activos)
        finally:
            await h.db.close()

    async def test_servicio_descifra_solo_la_pagina_y_fija_la_referencia(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        h = await make_harness(tmp_path)
        try:
            await sembrar_recordatorios(h.db, h.crypto, self._filas(600, START))
            descifrados = {"n": 0}
            original = h.crypto.decrypt

            def contando(data):  # noqa: ANN001
                descifrados["n"] += 1
                return original(data)

            monkeypatch.setattr(h.crypto, "decrypt", contando)
            pagina = await h.service.list_active_page(now=START, limit=PAGINA)
            assert len(pagina.items) == PAGINA and descifrados["n"] == PAGINA
            assert pagina.siguiente is not None and pagina.total == 540
            assert pagina.referencia == START
            assert "Recordatorio" not in repr(pagina)
            # La sección viene con cada vista y es monótona.
            assert [s for _, s in pagina.items] == sorted(s for _, s in pagina.items)
            segunda = await h.service.list_active_page(now=START, limit=PAGINA, after=pagina.siguiente)
            assert not ({v.id for v, _ in pagina.items} & {v.id for v, _ in segunda.items})
        finally:
            await h.db.close()

    async def test_cursor_recordatorio_estricto(self) -> None:
        c = RecordatorioKeyset(seccion=1, nf="2026-07-22T16:00:00+00:00", id="r1")
        assert c.nf.startswith("2026")
        for malo in (
            {"seccion": 3, "nf": "x", "id": "r"},
            {"seccion": "1", "nf": "x", "id": "r"},
            {"seccion": 1, "nf": "", "id": "r"},
            {"seccion": 1, "nf": "x", "id": "r", "extra": 1},
        ):
            with pytest.raises(ValidationError):
                RecordatorioKeyset(**malo)  # type: ignore[arg-type]

    async def test_limites_de_hoy_respetan_zona_y_dst(self, tmp_path: Path) -> None:
        h = await make_harness(tmp_path)
        try:
            # 2026-04-05 03:00 UTC = 2026-04-04 21:00 en Ciudad de México (sin DST desde 2022).
            now = datetime(2026, 4, 5, 3, 0, tzinfo=timezone.utc)
            ini, fin = h.service._limites_de_hoy(now)
            assert ini <= now < fin
            assert ini.astimezone(ZONA).hour == 0 and fin.astimezone(ZONA).hour == 0
            assert (fin - ini) == timedelta(hours=24)
            # Zona con DST: el día del cambio dura 23 h y sigue acotando bien.
            from asuna.core.reminders.service import ReminderService

            zona_dst = ReminderService.__new__(ReminderService)
            zona_dst._zone = ZoneInfo("America/New_York")
            cambio = datetime(2026, 3, 8, 15, 0, tzinfo=timezone.utc)  # 8 mar 2026: inicia DST
            ini2, fin2 = ReminderService._limites_de_hoy(zona_dst, cambio)
            assert ini2 <= cambio < fin2 and (fin2 - ini2) == timedelta(hours=23)
        finally:
            await h.db.close()
