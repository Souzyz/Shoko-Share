"""M2-D3 a · migración `0018` y ledger de confirmación tipado.

Funcionalidad NUEVA (aceptación): la reconstrucción de
`memory_confirm_ledger` y las lecturas filtradas por tipo no existen en el
padre. La migración se verifica con el **runner real** sobre una base
`0001`–`0017` con datos ficticios: filas y tipos conservados, índices y
restricciones, integridad, idempotencia y un fallo intermedio que revierte
sin registrar `0018`.
"""

from __future__ import annotations

import shutil
import sqlite3
from datetime import timedelta
from pathlib import Path

import pytest

from test_memoria_m2c_aceptacion import BASE, Arnes

from asuna.storage.db import Database, transaction
from asuna.storage.migrations_runner import (
    PACKAGED_MIGRATIONS_DIR,
    MigrationError,
    apply_migrations,
    discover_migrations,
)
from asuna.storage.repos.memory_confirm_ledger import (
    LINK_KINDS,
    MEMORY_KINDS,
    MemoryConfirmLedgerRepo,
    delete_confirm_ledger_on_conn,
    delete_link_confirm_ledger_on_conn,
    purge_expired_confirm_ledger_on_conn,
    upsert_confirm_ledger_on_conn,
)
from asuna.storage.timefmt import to_utc_iso
from migraciones_esperadas import MIGRACIONES_PUBLICADAS

MIGRACION = PACKAGED_MIGRATIONS_DIR / "0018_confirm_ledger_enlaces.sql"
TTL = timedelta(minutes=10)
TODOS = MEMORY_KINDS + LINK_KINDS


def _hasta(destino: Path, ultima: int) -> Path:
    destino.mkdir()
    for p in sorted(PACKAGED_MIGRATIONS_DIR.glob("*.sql")):
        if int(p.name[:4]) <= ultima:
            shutil.copy(p, destino / p.name)
    return destino


async def _esquema(db: Database) -> dict[tuple[str, str], str | None]:
    filas = await db.fetch_all("SELECT type, name, sql FROM sqlite_master")
    return {(f["type"], f["name"]): f["sql"] for f in filas}


async def _contenido(db: Database, tablas: list[str]) -> dict[str, list]:
    datos: dict[str, list] = {}
    for tabla in tablas:
        columnas = [c["name"] for c in await db.fetch_all(f"PRAGMA table_info({tabla})")]
        tipos = ", ".join(f"typeof({c})" for c in columnas)
        filas = await db.fetch_all(f"SELECT *, {tipos} FROM {tabla} ORDER BY rowid")  # noqa: S608
        datos[tabla] = [tuple(f) for f in filas]
    return datos


async def _fila_vieja(db: Database, sesion: str, kind: str = "memory_saved") -> None:
    """Fila con la FORMA de 0009 (sin columnas de enlace)."""
    await db.execute(
        "INSERT INTO memory_confirm_ledger (owner_id, session_id, proposal_id,"
        " action_kind, action_id, occurred_at, expires_at)"
        " VALUES ('max', ?, ?, ?, ?, ?, ?)",
        (sesion, f"p-{sesion}", kind, f"a-{sesion}",
         to_utc_iso(BASE), to_utc_iso(BASE + TTL)))


# ---------------------------------------------------------------------------
# Migración 0018 con el runner real
# ---------------------------------------------------------------------------


class TestMigracion0018:
    async def test_reconstruye_conservando_filas_tipos_indices_e_integridad(
        self, tmp_path: Path
    ) -> None:
        previas = _hasta(tmp_path / "hasta_0017", 17)
        h = Arnes(tmp_path)
        try:
            assert (await apply_migrations(h.db, migrations_dir=previas))[-1].startswith("0017")
            await h.recuerdo("clases de guitarra los martes")
            await _fila_vieja(h.db, "s1", "memory_saved")
            await _fila_vieja(h.db, "s2", "memory_corrected")
            esquema_antes = await _esquema(h.db)
            tablas = sorted(
                n for (t, n) in esquema_antes if t == "table" and not n.startswith("sqlite_"))
            datos_antes = await _contenido(h.db, tablas)
            assert len(datos_antes["memory_confirm_ledger"]) == 2

            # Solo hasta 0018: así el diff mide esa migración y ninguna posterior.
            hasta_0018 = _hasta(tmp_path / "hasta_0018", 18)
            assert await apply_migrations(h.db, migrations_dir=hasta_0018) == [
                "0018_confirm_ledger_enlaces.sql"]

            esquema_despues = await _esquema(h.db)
            # Solo cambia el ledger; ninguna otra tabla ni índice se toca.
            distintos = {k for k, v in esquema_antes.items() if esquema_despues.get(k) != v}
            assert distintos == {("table", "memory_confirm_ledger")}
            assert set(esquema_despues) == set(esquema_antes)  # ni sobra ni falta ninguno
            sql = esquema_despues[("table", "memory_confirm_ledger")]
            assert "link_operation" in sql and "typeof(link_version) = 'integer'" in sql
            assert esquema_despues[("index", "idx_memory_confirm_ledger_expiry")] is not None

            # Las filas del ledger conservan valores Y typeof(); el resto, igual.
            datos_despues = await _contenido(h.db, tablas)
            for fila_antes, fila_despues in zip(
                datos_antes["memory_confirm_ledger"], datos_despues["memory_confirm_ledger"],
                strict=True,
            ):
                # Orden nuevo: owner..action_id (0-4), link_* (5-6),
                # occurred/expires (7-8) y después los typeof() en ese orden.
                assert fila_despues[:5] == fila_antes[:5]
                assert fila_despues[5:7] == (None, None)
                assert fila_despues[7:9] == fila_antes[5:7]
                assert fila_despues[9:14] == fila_antes[7:12]
                assert fila_despues[14:16] == ("null", "null")
                assert fila_despues[16:18] == fila_antes[12:14]
            registro_antes = datos_antes.pop("schema_migrations")
            registro_despues = datos_despues.pop("schema_migrations")
            assert registro_despues[:len(registro_antes)] == registro_antes
            assert [f[0] for f in registro_despues[len(registro_antes):]] == [
                "0018_confirm_ledger_enlaces.sql"]
            datos_antes.pop("memory_confirm_ledger")
            datos_despues.pop("memory_confirm_ledger")
            assert datos_despues == datos_antes

            assert (await h.db.fetch_one("PRAGMA integrity_check"))[0] == "ok"
            assert await h.db.fetch_all("PRAGMA foreign_key_check") == []
            assert await apply_migrations(h.db, migrations_dir=hasta_0018) == []  # idempotente
            # Las posteriores (0019 en adelante) se aplican después, en orden.
            assert await apply_migrations(h.db) == MIGRACIONES_PUBLICADAS[18:]
            assert (await h.db.fetch_one("PRAGMA integrity_check"))[0] == "ok"
            assert await h.db.fetch_all("PRAGMA foreign_key_check") == []
        finally:
            await h.db.close()

    async def test_un_fallo_revierte_sin_registrar_ni_tocar_datos(self, tmp_path: Path) -> None:
        rota = _hasta(tmp_path / "rota", 17)
        (rota / MIGRACION.name).write_text(
            MIGRACION.read_text(encoding="utf-8") + "\nSELECT * FROM tabla_que_no_existe;\n",
            encoding="utf-8")
        h = Arnes(tmp_path)
        try:
            await apply_migrations(h.db, migrations_dir=_hasta(tmp_path / "base", 17))
            a = await h.recuerdo("clases de guitarra los martes")
            await _fila_vieja(h.db, "s1")
            antes = [tuple(f) for f in await h.db.fetch_all(
                "SELECT * FROM memory_confirm_ledger")]
            with pytest.raises(MigrationError, match="0018"):
                await apply_migrations(h.db, migrations_dir=rota)
            assert await h.db.fetch_one(
                "SELECT 1 FROM schema_migrations WHERE name LIKE '0018_%'") is None
            assert await h.db.fetch_one(
                "SELECT 1 FROM sqlite_master WHERE name = 'memory_confirm_ledger_nueva'") is None
            # La tabla vieja sigue en pie, con su fila y sin columnas nuevas.
            columnas = [c["name"] for c in await h.db.fetch_all(
                "PRAGMA table_info(memory_confirm_ledger)")]
            assert "link_operation" not in columnas
            assert [tuple(f) for f in await h.db.fetch_all(
                "SELECT * FROM memory_confirm_ledger")] == antes
            assert await h.db.fetch_one("SELECT id FROM memories WHERE id = ?", (a,)) is not None
            hasta_0018 = _hasta(tmp_path / "hasta_0018", 18)
            assert await apply_migrations(h.db, migrations_dir=hasta_0018) == [
                "0018_confirm_ledger_enlaces.sql"]
        finally:
            await h.db.close()

    def test_la_migracion_reconstruye_una_sola_tabla(self) -> None:
        cuerpo = "\n".join(
            linea for linea in MIGRACION.read_text(encoding="utf-8").splitlines()
            if not linea.strip().startswith("--")
        ).upper()
        assert cuerpo.count("CREATE TABLE") == 1 and cuerpo.count("DROP TABLE") == 1
        assert "MEMORY_CONFIRM_LEDGER_NUEVA" in cuerpo and cuerpo.count("RENAME TO") == 1
        # No toca ninguna otra tabla.
        for ajena in ("MEMORIES", "MEMORY_LINKS", "PROPOSAL_RESERVATIONS", "REMINDERS"):
            assert ajena not in cuerpo, ajena
        nombres = [m.name for m in discover_migrations(PACKAGED_MIGRATIONS_DIR)]
        # Posición fija (índice = número - 1): 0018 sigue siendo 0018 y 0017 no se renumera.
        assert nombres[17] == "0018_confirm_ledger_enlaces.sql"
        assert nombres[16] == "0017_memory_link_clarifications.sql"


# ---------------------------------------------------------------------------
# Restricciones: la versión tiene que ser un entero de verdad
# ---------------------------------------------------------------------------


class TestRestricciones:
    async def _insertar(self, h: Arnes, kind: str, operacion, version) -> None:  # noqa: ANN001
        await h.db.execute(
            "INSERT INTO memory_confirm_ledger (owner_id, session_id, proposal_id,"
            " action_kind, action_id, link_operation, link_version, occurred_at, expires_at)"
            " VALUES ('max', 's1', 'p', ?, 'a', ?, ?, ?, ?)",
            (kind, operacion, version, to_utc_iso(BASE), to_utc_iso(BASE + TTL)))

    @pytest.mark.parametrize("version", [1, 2, 99])
    async def test_un_entero_positivo_vale(self, version: int, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            await self._insertar(h, "link_saved", "created", version)

    @pytest.mark.parametrize("version", [0, -1, 1.5, "abc", b"\x01"])
    async def test_lo_que_no_es_entero_positivo_se_rechaza(
        self, version: object, tmp_path: Path
    ) -> None:
        async with Arnes(tmp_path) as h:
            with pytest.raises(sqlite3.IntegrityError):
                await self._insertar(h, "link_saved", "created", version)

    async def test_un_texto_numerico_se_almacena_como_entero(self, tmp_path: Path) -> None:
        """La afinidad INTEGER de SQLite convierte '1' en 1 ANTES de evaluar el
        CHECK: lo que queda guardado ES un entero, así que la fila es
        legítima. No es una coerción que fabrique una versión a partir de algo
        que no lo es: 'abc', 1.5 y los blobs siguen rechazados."""
        async with Arnes(tmp_path) as h:
            await self._insertar(h, "link_saved", "created", "1")
            fila = await h.db.fetch_one(
                "SELECT link_version, typeof(link_version) FROM memory_confirm_ledger")
            assert tuple(fila) == (1, "integer")

    async def test_un_enlace_sin_operacion_o_sin_version_se_rechaza(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            with pytest.raises(sqlite3.IntegrityError):
                await self._insertar(h, "link_saved", None, 1)
            with pytest.raises(sqlite3.IntegrityError):
                await self._insertar(h, "link_saved", "created", None)

    @pytest.mark.parametrize("kind", ["memory_saved", "memory_corrected"])
    async def test_un_recuerdo_con_columnas_de_enlace_se_rechaza(
        self, kind: str, tmp_path: Path
    ) -> None:
        async with Arnes(tmp_path) as h:
            with pytest.raises(sqlite3.IntegrityError):
                await self._insertar(h, kind, "created", 1)
            with pytest.raises(sqlite3.IntegrityError):
                await self._insertar(h, kind, None, 1)
            await self._insertar(h, kind, None, None)  # la forma correcta sí

    async def test_una_operacion_desconocida_se_rechaza(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            with pytest.raises(sqlite3.IntegrityError):
                await self._insertar(h, "link_saved", "inventada", 1)


# ---------------------------------------------------------------------------
# Repositorio: escritura, lectura filtrada y borrados
# ---------------------------------------------------------------------------


async def _escribir(h: Arnes, sesion: str, kind: str, **kw) -> None:  # noqa: ANN003
    def work(conn: sqlite3.Connection) -> None:
        with transaction(conn):
            upsert_confirm_ledger_on_conn(
                conn, "max", sesion, kw.get("proposal", "p-1"), kind,
                kw.get("action", "a-1"), kw.get("ahora", BASE), kw.get("vence", BASE + TTL),
                link_operation=kw.get("operacion"), link_version=kw.get("version"))
    await h.db.run(work)


class TestRepositorio:
    async def test_lectura_filtrada_por_tipo(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            repo = MemoryConfirmLedgerRepo(h.db)
            await _escribir(h, "s1", "link_saved", operacion="created", version=1)
            assert await repo.get_active("max", "s1", BASE, kinds=MEMORY_KINDS) is None
            fila = await repo.get_active("max", "s1", BASE, kinds=LINK_KINDS)
            assert fila is not None and fila.link_operation == "created" and fila.link_version == 1
            await _escribir(h, "s1", "memory_saved")
            assert await repo.get_active("max", "s1", BASE, kinds=LINK_KINDS) is None
            assert await repo.get_active("max", "s1", BASE, kinds=MEMORY_KINDS) is not None

    async def test_sin_tipos_no_devuelve_nada(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            await _escribir(h, "s1", "memory_saved")
            assert await MemoryConfirmLedgerRepo(h.db).get_active(
                "max", "s1", BASE, kinds=()) is None

    async def test_el_upsert_limpia_las_columnas_de_enlace(self, tmp_path: Path) -> None:
        """Alternar enlace → recuerdo en la misma sesión no puede dejar
        `link_operation` ni `link_version` antiguos en la fila nueva."""
        async with Arnes(tmp_path) as h:
            await _escribir(h, "s1", "link_saved", operacion="reconfirmed", version=3)
            await _escribir(h, "s1", "memory_saved", proposal="p-2", action="a-2")
            fila = await h.db.fetch_one(
                "SELECT action_kind, link_operation, link_version FROM memory_confirm_ledger")
            assert tuple(fila) == ("memory_saved", None, None)
            # Y al revés.
            await _escribir(h, "s1", "link_saved", operacion="created", version=1)
            fila = await h.db.fetch_one(
                "SELECT action_kind, link_operation, link_version FROM memory_confirm_ledger")
            assert tuple(fila) == ("link_saved", "created", 1)

    async def test_otro_propietario_u_otra_sesion_no_leen(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            repo = MemoryConfirmLedgerRepo(h.db)
            await _escribir(h, "s1", "memory_saved")
            assert await repo.get_active("otra", "s1", BASE, kinds=MEMORY_KINDS) is None
            assert await repo.get_active("max", "s2", BASE, kinds=MEMORY_KINDS) is None

    async def test_vencida_no_se_lee_y_la_purga_la_barre(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            repo = MemoryConfirmLedgerRepo(h.db)
            await _escribir(h, "s1", "memory_saved")
            tarde = BASE + timedelta(minutes=11)
            assert await repo.get_active("max", "s1", tarde, kinds=MEMORY_KINDS) is None
            assert await h.db.fetch_one("SELECT 1 FROM memory_confirm_ledger") is not None

            def purgar(conn: sqlite3.Connection) -> int:
                with transaction(conn):
                    return purge_expired_confirm_ledger_on_conn(conn, "max", tarde)
            assert await h.db.run(purgar) == 1
            assert await h.db.fetch_one("SELECT 1 FROM memory_confirm_ledger") is None

    async def test_la_purga_respeta_al_otro_propietario_y_lo_vigente(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            await _escribir(h, "s1", "memory_saved")                       # vence en BASE+10
            await _escribir(h, "s2", "memory_saved", vence=BASE + timedelta(hours=1))

            def purgar(conn: sqlite3.Connection) -> int:
                with transaction(conn):
                    return purge_expired_confirm_ledger_on_conn(
                        conn, "max", BASE + timedelta(minutes=11))
            assert await h.db.run(purgar) == 1
            filas = await h.db.fetch_all("SELECT session_id FROM memory_confirm_ledger")
            assert [f[0] for f in filas] == ["s2"]

    async def test_borrar_por_enlace_solo_toca_esos_enlaces(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            await _escribir(h, "s1", "link_saved", action="L1", operacion="created", version=1)
            await _escribir(h, "s2", "link_saved", action="L2", operacion="created", version=1)
            await _escribir(h, "s3", "memory_saved", action="L1")  # mismo id, otro tipo

            def borrar(conn: sqlite3.Connection) -> int:
                with transaction(conn):
                    return delete_link_confirm_ledger_on_conn(conn, "max", ("L1",))
            assert await h.db.run(borrar) == 1
            filas = await h.db.fetch_all(
                "SELECT session_id FROM memory_confirm_ledger ORDER BY session_id")
            assert [f[0] for f in filas] == ["s2", "s3"]

    async def test_borrar_por_sesion(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            await _escribir(h, "s1", "memory_saved")

            def borrar(conn: sqlite3.Connection) -> None:
                with transaction(conn):
                    delete_confirm_ledger_on_conn(conn, "max", "s1")
            await h.db.run(borrar)
            assert await h.db.fetch_one("SELECT 1 FROM memory_confirm_ledger") is None


class TestFilaIncoherente:
    """El lector no confía en el esquema: una fila imposible se descarta sin
    coerciones que fabriquen una versión válida y sin exponer sus datos."""

    async def _inyectar(self, h: Arnes, sql: str) -> None:
        """Inserta saltándose los CHECK: se reconstruye la tabla sin ellos."""
        await h.db.execute("ALTER TABLE memory_confirm_ledger RENAME TO ledger_con_checks")
        await h.db.execute(
            "CREATE TABLE memory_confirm_ledger (owner_id TEXT, session_id TEXT,"
            " proposal_id TEXT, action_kind TEXT, action_id TEXT, link_operation TEXT,"
            " link_version, occurred_at TEXT, expires_at TEXT)")
        await h.db.execute(sql, (to_utc_iso(BASE), to_utc_iso(BASE + TTL)))

    @pytest.mark.parametrize("valores", [
        "'link_saved', 'a', NULL, NULL",       # enlace sin columnas
        "'link_saved', 'created', NULL",       # sin versión
        "'link_saved', NULL, 1",               # sin operación
        "'link_saved', 'created', 0",          # versión no positiva
        "'link_saved', 'created', 1.5",        # versión fraccionaria
        "'link_saved', 'created', 'dos'",      # versión de texto
        "'link_saved', 'inventada', 1",        # operación desconocida
        "'memory_saved', 'created', 1",        # recuerdo con columnas de enlace
    ])
    async def test_no_se_devuelve(self, valores: str, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            partes = valores.split(", ", 1)
            kind, resto = partes[0], partes[1]
            if resto.startswith("'a', "):
                resto = resto[len("'a', "):]
            await self._inyectar(
                h,
                "INSERT INTO memory_confirm_ledger VALUES ('max', 's1', 'p', "
                f"{kind}, 'a', {resto}, ?, ?)")
            repo = MemoryConfirmLedgerRepo(h.db)
            assert await repo.get_active("max", "s1", BASE, kinds=TODOS) is None
