"""M2-D2 c · almacenamiento de la aclaración: migración 0017 aditiva, carga
sellada y repositorio.

Funcionalidad NUEVA (aceptación): la tabla, el sobre y el repositorio no
existen en el padre; que falten allí no demuestra ningún defecto anterior.
Las pruebas de CONSERVACIÓN (`TestMigracionAditiva`) sí se ejecutan contra una
base construida solo con 0001-0016: fijan que 0017 no toca nada de lo previo.

Dos niveles, probados por separado:
- dentro de una transacción del repositorio todas las comprobaciones van antes
  de mutar: un resultado distinto de 'ok' no deja efectos;
- la cancelación (`delete_by_ref`) solo borra la fila exacta que se leyó y su
  reserva: una operación que perdió la carrera no toca el estado ganador.
"""

from __future__ import annotations

import asyncio
import shutil
import sqlite3
import uuid
from datetime import timedelta
from pathlib import Path

import pytest

from test_memoria_m2c_aceptacion import BASE, KEY, Arnes
from test_memory_privacy import _find_plaintext

from asuna.core.memory.link_payload import ClarificationPayloadVerifier
from asuna.core.memory.links import LINKABLE_SENSITIVITIES
from asuna.core.memory.models import (
    ClarificationCandidate,
    ClarificationSide,
    LinkIntegrityError,
    MemoryLinkClarificationEnvelope,
    Sensitivity,
)
from asuna.security.crypto import FieldCrypto
from asuna.storage.backup import backup_database, restore_database
from asuna.storage.db import Database, transaction
from asuna.storage.migrations_runner import (
    PACKAGED_MIGRATIONS_DIR,
    MigrationError,
    apply_migrations,
    discover_migrations,
)
from asuna.storage.repos.memory_link_clarifications import (
    ClarificationRow,
    MemoryLinkClarificationsRepo,
    consume_clarification_on_conn,
    insert_clarification_on_conn,
    purge_expired_clarifications_on_conn,
)
from asuna.storage.repos.proposal_reservations import ProposalReservationsRepo
from asuna.storage.timefmt import to_utc_iso

MIGRACION = PACKAGED_MIGRATIONS_DIR / "0017_memory_link_clarifications.sql"
PERMITIDAS = tuple(s.value for s in LINKABLE_SENSITIVITIES)
TTL = timedelta(minutes=10)
TRAMPA = "TRAMPAACLARACIONM2D2"


def sobre(cid: str, sesion: str, a: list[tuple[str, int]], b: list[tuple[str, int]], *,
          owner: str = "max") -> MemoryLinkClarificationEnvelope:
    def lado(cands: list[tuple[str, int]], *, primero: bool) -> ClarificationSide:
        fijo = len(cands) == 1
        return ClarificationSide(
            candidates=tuple(ClarificationCandidate(id=i, v=v) for i, v in cands),
            chosen=0 if fijo else None, shown=(not fijo) and primero)
    pendiente_a = len(a) > 1
    return MemoryLinkClarificationEnvelope(
        clarification_id=cid, owner_id=owner, session_id=sesion,
        sides=(lado(a, primero=True), lado(b, primero=not pendiente_a)))


async def sembrar(h: Arnes, sesion: str, env: MemoryLinkClarificationEnvelope, *,
                  ahora=BASE, ttl: timedelta = TTL) -> ClarificationRow:
    """Aclaración con su reserva, en la misma transacción (como la creará el
    servicio)."""
    carga = ClarificationPayloadVerifier(h.crypto).seal(env)
    fila = ClarificationRow(
        id=env.clarification_id, owner_id=env.owner_id, session_id=sesion,
        payload_ciphertext=carga, created_at=ahora, updated_at=ahora,
        expires_at=ahora + ttl, row_version=0)
    assert await ProposalReservationsRepo(h.db).reserve(
        env.owner_id, sesion, "memory", fila.id, ahora, fila.expires_at,
        insert_fn=lambda conn: insert_clarification_on_conn(conn, fila))
    return fila


async def fila_y_reserva(h: Arnes, sesion: str = "s1") -> tuple:
    fila = await h.db.fetch_one(
        "SELECT id, row_version, payload_ciphertext, expires_at FROM memory_link_clarifications"
        " WHERE session_id = ?", (sesion,))
    reserva = await h.db.fetch_one(
        "SELECT proposal_ref, expires_at, domain FROM proposal_reservations WHERE session_id = ?",
        (sesion,))
    return (None if fila is None else tuple(fila)), (None if reserva is None else tuple(reserva))


async def tres(h: Arnes) -> tuple[str, str, str]:
    return (await h.recuerdo("clases de guitarra los martes"),
            await h.recuerdo("clases de ingles los jueves"),
            await h.recuerdo("mi horario de trabajo es de nueve a seis"))


# ---------------------------------------------------------------------------
# Migración: solo aditiva, conserva lo previo
# ---------------------------------------------------------------------------


def _hasta(destino: Path, ultima: int) -> Path:
    """Copia de las migraciones hasta `ultima` inclusive. Estas pruebas miden
    SOLO 0017: aplicar el directorio completo arrastraría las posteriores."""
    destino.mkdir()
    for p in sorted(PACKAGED_MIGRATIONS_DIR.glob("*.sql")):
        if int(p.name[:4]) <= ultima:
            shutil.copy(p, destino / p.name)
    return destino


def _hasta_0016(destino: Path) -> Path:
    return _hasta(destino, 16)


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


class TestMigracionAditiva:
    def test_solo_crea_una_tabla(self) -> None:
        import re

        sentencias = "\n".join(
            linea for linea in MIGRACION.read_text(encoding="utf-8").splitlines()
            if not linea.strip().startswith("--")
        ).upper()
        assert sentencias.count("CREATE TABLE") == 1
        for prohibido in ("DROP", "ALTER", "DELETE", "UPDATE", "INSERT", "CREATE INDEX", "TRIGGER"):
            assert re.search(rf"\b{prohibido}\b", sentencias) is None, prohibido
        nombres = [m.name for m in discover_migrations(PACKAGED_MIGRATIONS_DIR)]
        assert nombres[16:18] == ["0017_memory_link_clarifications.sql",
                                  "0018_confirm_ledger_enlaces.sql"]

    async def test_conserva_esquema_y_datos_de_una_base_anterior(self, tmp_path: Path) -> None:
        previas = _hasta_0016(tmp_path / "hasta_0016")
        h = Arnes(tmp_path)
        try:
            assert (await apply_migrations(h.db, migrations_dir=previas))[-1].startswith("0016")
            a, b, c = await tres(h)
            # En una base 0016 el ledger no admite columnas de enlace, así
            # que el enlace ACTIVO se siembra sin confirmar (esta prueba
            # solo necesita datos en `memory_links`).
            activo = await h.enlaces.propose("s-activo", a, c)
            await h.db.execute(
                "UPDATE memory_links SET status = 'active', session_id = NULL,"
                " expires_at = NULL, row_version = 1 WHERE id = ?", (activo.link_id,))
            await h.db.execute(
                "DELETE FROM proposal_reservations WHERE session_id = 's-activo'")
            await h.enlaces.propose("s-enlace", b, c)
            refs = await h.memorias.resolve("clases", allowed=tuple(Sensitivity))
            assert await h.memorias.create_selection("s-sel", "show", refs, stage="awaiting_choice")
            await ProposalReservationsRepo(h.db).reserve(
                "max", "s-rec", "reminder", "rec-1", BASE, BASE + TTL, insert_fn=lambda conn: None)
            from asuna.core.memory.models import MemoryCandidate, MemoryClass, ProvenanceKind
            await h.memorias.propose("s-mem", MemoryCandidate(
                content="me gusta el cafe de olla", memory_class=MemoryClass.PREFERENCE,
                provenance_kind=ProvenanceKind.EXPLICIT_REQUEST))
            # Fila del ledger con la FORMA de 0009: en esta base 0018 aún no
            # existe, así que se inserta directamente en lugar de confirmar.
            await h.db.execute(
                "INSERT INTO memory_confirm_ledger (owner_id, session_id, proposal_id,"
                " action_kind, action_id, occurred_at, expires_at)"
                " VALUES ('max', 's-mem', 'p-1', 'memory_saved', 'a-1', ?, ?)",
                (to_utc_iso(BASE), to_utc_iso(BASE + TTL)))
            esquema_antes = await _esquema(h.db)
            tablas = sorted(n for (t, n) in esquema_antes if t == "table" and not n.startswith("sqlite_"))
            datos_antes = await _contenido(h.db, tablas)
            assert datos_antes["memory_confirm_ledger"] and datos_antes["memory_selections"]

            hasta_0017 = _hasta(tmp_path / "hasta_0017", 17)
            assert await apply_migrations(h.db, migrations_dir=hasta_0017) == [
                "0017_memory_link_clarifications.sql"]

            esquema_despues = await _esquema(h.db)
            for clave, sql in esquema_antes.items():
                assert esquema_despues[clave] == sql, clave  # byte a byte, incluidos los CHECK
            nuevas = set(esquema_despues) - set(esquema_antes)
            assert nuevas == {
                ("table", "memory_link_clarifications"),
                ("index", "sqlite_autoindex_memory_link_clarifications_1"),
                ("index", "sqlite_autoindex_memory_link_clarifications_2"),
            }
            datos_despues = await _contenido(h.db, tablas)
            # schema_migrations gana SOLO la fila de 0017; las previas, intactas.
            registro_antes = datos_antes.pop("schema_migrations")
            registro_despues = datos_despues.pop("schema_migrations")
            assert registro_despues[:len(registro_antes)] == registro_antes
            assert [f[0] for f in registro_despues[len(registro_antes):]] == [
                "0017_memory_link_clarifications.sql"]
            assert datos_despues == datos_antes  # filas y typeof() de todas las demás
            assert (await h.db.fetch_one("PRAGMA integrity_check"))[0] == "ok"
            assert await h.db.fetch_all("PRAGMA foreign_key_check") == []
            assert await apply_migrations(h.db, migrations_dir=hasta_0017) == []  # idempotente
        finally:
            await h.db.close()

    async def test_un_fallo_revierte_sin_registrar_ni_tocar_datos(self, tmp_path: Path) -> None:
        previas = _hasta_0016(tmp_path / "rota")
        (previas / MIGRACION.name).write_text(
            MIGRACION.read_text(encoding="utf-8") + "\nSELECT * FROM tabla_que_no_existe;\n",
            encoding="utf-8")
        h = Arnes(tmp_path)
        try:
            await apply_migrations(h.db, migrations_dir=_hasta_0016(tmp_path / "base"))
            a = await h.recuerdo("clases de guitarra los martes")
            with pytest.raises(MigrationError, match="0017"):
                await apply_migrations(h.db, migrations_dir=previas)
            assert await h.db.fetch_one(
                "SELECT 1 FROM schema_migrations WHERE name LIKE '0017_%'") is None
            assert await h.db.fetch_one(
                "SELECT 1 FROM sqlite_master WHERE name = 'memory_link_clarifications'") is None
            assert await h.db.fetch_one("SELECT id FROM memories WHERE id = ?", (a,)) is not None
            assert await apply_migrations(h.db, migrations_dir=_hasta(tmp_path / "ok", 17)) == [
                "0017_memory_link_clarifications.sql"]
        finally:
            await h.db.close()


# ---------------------------------------------------------------------------
# Sobre sellado y verificador
# ---------------------------------------------------------------------------


class TestSobre:
    def test_ida_y_vuelta(self) -> None:
        v = ClarificationPayloadVerifier(FieldCrypto(KEY))
        env = sobre("c1", "s1", [("a" * 32, 1), ("b" * 32, 2)], [("c" * 32, 3)])
        abierto = v.open("max", clarification_id="c1", session_id="s1", payload_ciphertext=v.seal(env))
        assert abierto == env and abierto.pendiente == 0

    @pytest.mark.parametrize("campo, valor", [
        ("clarification_id", "otra"), ("session_id", "otra-sesion"), ("owner", "ana"),
    ])
    def test_ligado_a_id_propietario_y_sesion(self, campo: str, valor: str) -> None:
        v = ClarificationPayloadVerifier(FieldCrypto(KEY))
        carga = v.seal(sobre("c1", "s1", [("a" * 32, 1), ("b" * 32, 2)], [("c" * 32, 3)]))
        args = {"clarification_id": "c1", "session_id": "s1"}
        owner = "max"
        if campo == "owner":
            owner = valor
        else:
            args[campo] = valor
        with pytest.raises(LinkIntegrityError):
            v.open(owner, payload_ciphertext=carga, **args)

    @pytest.mark.parametrize("carga", [b"no-es-fernet", "texto", None])
    def test_carga_que_no_abre(self, carga: object) -> None:
        with pytest.raises(LinkIntegrityError):
            ClarificationPayloadVerifier(FieldCrypto(KEY)).open(
                "max", clarification_id="c1", session_id="s1", payload_ciphertext=carga)

    def test_malformada_sin_valores_en_el_error(self) -> None:
        crypto = FieldCrypto(KEY)
        secreto = "f" * 32
        roto = crypto.encrypt(
            b'{"clarification_id":"c1","owner_id":"max","session_id":"s1","sides":'
            b'[{"candidates":[{"id":"' + secreto.encode() + b'","v":1}]}]}')
        with pytest.raises(LinkIntegrityError) as info:
            ClarificationPayloadVerifier(crypto).open(
                "max", clarification_id="c1", session_id="s1", payload_ciphertext=roto)
        error = info.value
        assert secreto not in str(error) and secreto not in repr(error)
        assert error.__cause__ is None and error.__suppress_context__

    @pytest.mark.parametrize("lados", [
        # sin lado pendiente
        ([("a" * 32, 1)], [("c" * 32, 3)]),
    ])
    def test_sin_lado_pendiente_no_es_valida(self, lados: tuple) -> None:
        with pytest.raises(ValueError):
            sobre("c1", "s1", *lados)

    def test_invariantes_de_los_lados(self) -> None:
        c = ClarificationCandidate
        with pytest.raises(ValueError):  # repetidos
            ClarificationSide(candidates=(c(id="a", v=1), c(id="a", v=1)), shown=True)
        with pytest.raises(ValueError):  # elección fuera de rango
            ClarificationSide(candidates=(c(id="a", v=1), c(id="b", v=1)), chosen=2, shown=True)
        with pytest.raises(ValueError):  # un solo candidato sin elegir
            ClarificationSide(candidates=(c(id="a", v=1),))
        with pytest.raises(ValueError):  # elegir de una lista no mostrada
            ClarificationSide(candidates=(c(id="a", v=1), c(id="b", v=1)), chosen=0)
        with pytest.raises(ValueError):  # más de 5
            ClarificationSide(candidates=tuple(c(id=str(i), v=1) for i in range(6)), shown=True)
        a = ClarificationSide(candidates=(c(id="a", v=1), c(id="b", v=1)), shown=False)
        b = ClarificationSide(candidates=(c(id="c", v=1), c(id="d", v=1)), shown=True)
        with pytest.raises(ValueError):  # el pendiente (A) no está a la vista
            MemoryLinkClarificationEnvelope(clarification_id="c1", owner_id="max",
                                            session_id="s1", sides=(a, b))

    def test_repr_sin_ids(self) -> None:
        env = sobre("c1", "s1", [("a" * 32, 1), ("b" * 32, 2)], [("c" * 32, 3)])
        for objeto in (env, env.sides[0], env.sides[0].candidates[0]):
            assert "a" * 32 not in repr(objeto) and "c" * 32 not in str(objeto)


# ---------------------------------------------------------------------------
# Repositorio: comprobar antes de mutar; cancelar solo lo leído
# ---------------------------------------------------------------------------


class TestElegir:
    async def _dos_lados(self, h: Arnes) -> tuple[ClarificationRow, MemoryLinkClarificationEnvelope, tuple]:
        a, b, c = await tres(h)
        env = sobre(uuid.uuid4().hex, "s1", [(a, 1), (b, 1)], [(c, 1)])
        return await sembrar(h, "s1", env), env, (a, b, c)

    async def _elegir(self, h: Arnes, fila: ClarificationRow, requeridos: tuple, **kw):
        repo = MemoryLinkClarificationsRepo(h.db)
        return await repo.choose(
            "max", "s1", fila.id, kw.get("version", 0), kw.get("carga", fila.payload_ciphertext),
            b"carga-nueva", kw.get("ahora", BASE), required=requeridos,
            allowed_sensitivities=PERMITIDAS)

    async def test_ok_sube_la_version_y_no_renueva(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            fila, _, (a, b, _) = await self._dos_lados(h)
            assert await self._elegir(h, fila, ((a, 1), (b, 1))) == "ok"
            (_, version, carga, vence), _ = await fila_y_reserva(h)
            assert (version, carga, vence) == (1, b"carga-nueva", to_utc_iso(fila.expires_at))

    @pytest.mark.parametrize("cambio, esperado", [
        ({"version": 7}, "changed"), ({"carga": b"otra"}, "changed"),
        ({"ahora": BASE + timedelta(minutes=11)}, "gone"),
    ])
    async def test_fila_distinta_no_muta(self, cambio: dict, esperado: str, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            fila, _, (a, b, _) = await self._dos_lados(h)
            antes = await fila_y_reserva(h)
            assert await self._elegir(h, fila, ((a, 1), (b, 1)), **cambio) == esperado
            assert await fila_y_reserva(h) == antes

    async def test_la_lista_entera_debe_seguir_vigente(self, tmp_path: Path) -> None:
        """Un candidato NO elegido que cambió también invalida la elección:
        la lista que el usuario vio ya no es la vigente."""
        async with Arnes(tmp_path) as h:
            fila, _, (a, b, _) = await self._dos_lados(h)
            await h.corregir(b, "clases de ingles los viernes")
            antes = await fila_y_reserva(h)
            assert await self._elegir(h, fila, ((a, 1), (b, 1))) == "candidate_changed"
            assert await fila_y_reserva(h) == antes

    async def test_olvidado_o_no_autorizado_es_indistinguible(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            fila, _, (a, b, _) = await self._dos_lados(h)
            await h.db.execute("UPDATE memories SET sensitivity = 'private' WHERE id = ?", (b,))
            assert await self._elegir(h, fila, ((a, 1), (b, 1))) == "candidate_unavailable"
            await h.memorias.forget_by_id(a)
            assert await self._elegir(h, fila, ((a, 1), (b, 1))) == "candidate_unavailable"


class TestComprobarSinMutar:
    """`check_choice`: las mismas precondiciones que `choose`, sin escribir.
    La usa la elección que COMPLETA la aclaración, que no persiste nada."""

    async def _comprobar(self, h: Arnes, fila: ClarificationRow, requeridos: tuple, **kw):  # noqa: ANN202
        repo = MemoryLinkClarificationsRepo(h.db)
        return await repo.check_choice(
            "max", "s1", fila.id, kw.get("version", 0), kw.get("carga", fila.payload_ciphertext),
            kw.get("ahora", BASE), required=requeridos, allowed_sensitivities=PERMITIDAS)

    async def _sembrar(self, h: Arnes) -> tuple[ClarificationRow, tuple]:
        a, b, c = await tres(h)
        env = sobre(uuid.uuid4().hex, "s1", [(a, 1), (b, 1)], [(c, 1)])
        return await sembrar(h, "s1", env), (a, b, c)

    @pytest.mark.parametrize("cambio, esperado", [
        ({}, "ok"),
        ({"version": 7}, "changed"),
        ({"carga": b"otra"}, "changed"),
        ({"ahora": BASE + timedelta(minutes=11)}, "gone"),
    ])
    async def test_la_fila_leida_manda(self, cambio: dict, esperado: str, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            fila, (a, b, _) = await self._sembrar(h)
            antes = await fila_y_reserva(h)
            assert await self._comprobar(h, fila, ((a, 1), (b, 1)), **cambio) == esperado
            assert await fila_y_reserva(h) == antes  # nunca muta, ni en 'ok'

    async def test_un_candidato_no_elegido_cambiado_o_ausente(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            fila, (a, b, _) = await self._sembrar(h)
            await h.corregir(b, "clases de ingles los viernes")
            assert await self._comprobar(h, fila, ((a, 1), (b, 1))) == "candidate_changed"
            await h.memorias.forget_by_id(b)
            # No disponible manda sobre un cambio de versión, como en `choose`.
            assert await self._comprobar(h, fila, ((a, 1), (b, 1))) == "candidate_unavailable"


class TestCancelarSoloLoLeido:
    async def test_borra_y_libera_con_la_version_leida(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a, b, c = await tres(h)
            fila = await sembrar(h, "s1", sobre("c1", "s1", [(a, 1), (b, 1)], [(c, 1)]))
            repo = MemoryLinkClarificationsRepo(h.db)
            assert await repo.delete_by_ref("max", "s1", fila.id, 3) is False
            assert (await fila_y_reserva(h))[0] is not None
            assert await repo.delete_by_ref("max", "s1", fila.id, 0) is True
            assert await fila_y_reserva(h) == (None, None)

    async def test_una_cancelacion_tardia_no_borra_la_nueva(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a, b, c = await tres(h)
            vieja = await sembrar(h, "s1", sobre("c1", "s1", [(a, 1), (b, 1)], [(c, 1)]))
            repo = MemoryLinkClarificationsRepo(h.db)
            assert await repo.delete_by_ref("max", "s1", vieja.id, 0)
            nueva = await sembrar(h, "s1", sobre("c2", "s1", [(a, 1), (b, 1)], [(c, 1)]))
            antes = await fila_y_reserva(h)
            assert await repo.delete_by_ref("max", "s1", vieja.id, 0) is False
            assert await fila_y_reserva(h) == antes and antes[1][0] == nueva.id


class TestConsumir:
    async def _consumir(self, h: Arnes, fila: ClarificationRow, requeridos: tuple, **kw) -> str:
        def work(conn: sqlite3.Connection) -> str:
            with transaction(conn, immediate=True):
                return consume_clarification_on_conn(
                    conn, "max", "s1", fila.id, kw.get("version", 0),
                    kw.get("carga", fila.payload_ciphertext), kw.get("ahora", BASE),
                    required=requeridos, allowed_sensitivities=PERMITIDAS,
                    new_ref="enlace-1", new_expires_at=kw.get("ahora", BASE) + TTL + timedelta(minutes=8))
        return await h.db.run(work)

    async def test_ok_borra_y_re_liga_extendiendo_el_vencimiento(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a, b, c = await tres(h)
            fila = await sembrar(h, "s1", sobre("c1", "s1", [(a, 1), (b, 1)], [(c, 1)]))
            assert await self._consumir(h, fila, ((a, 1), (b, 1))) == "ok"
            filaa, reserva = await fila_y_reserva(h)
            assert filaa is None
            assert reserva == ("enlace-1", to_utc_iso(BASE + TTL + timedelta(minutes=8)), "memory")

    @pytest.mark.parametrize("cambio, esperado", [
        ({"version": 1}, "changed"), ({"carga": b"otra"}, "changed"),
        ({"ahora": BASE + timedelta(minutes=10)}, "gone"),
    ])
    async def test_nada_distinto_de_ok_muta(self, cambio: dict, esperado: str, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a, b, c = await tres(h)
            fila = await sembrar(h, "s1", sobre("c1", "s1", [(a, 1), (b, 1)], [(c, 1)]))
            antes = await fila_y_reserva(h)
            assert await self._consumir(h, fila, ((a, 1), (b, 1)), **cambio) == esperado
            assert await fila_y_reserva(h) == antes

    async def test_candidato_cambiado_no_muta(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a, b, c = await tres(h)
            fila = await sembrar(h, "s1", sobre("c1", "s1", [(a, 1), (b, 1)], [(c, 1)]))
            await h.corregir(a, "clases de guitarra los miercoles")
            antes = await fila_y_reserva(h)
            assert await self._consumir(h, fila, ((a, 1), (b, 1))) == "candidate_changed"
            assert await fila_y_reserva(h) == antes

    async def test_reserva_ajena_no_se_toca(self, tmp_path: Path) -> None:
        """La reserva de la sesión ya no es la de esta aclaración (otro token):
        'reservation_conflict' y la reserva ajena queda intacta."""
        async with Arnes(tmp_path) as h:
            a, b, c = await tres(h)
            fila = await sembrar(h, "s1", sobre("c1", "s1", [(a, 1), (b, 1)], [(c, 1)]))
            await h.db.execute(
                "UPDATE proposal_reservations SET proposal_ref = 'recordatorio-ajeno', domain = 'reminder'")
            antes = await fila_y_reserva(h)
            assert await self._consumir(h, fila, ((a, 1), (b, 1))) == "reservation_conflict"
            assert await fila_y_reserva(h) == antes


class TestPurgaOportunista:
    async def test_solo_vencidas_del_propietario_y_por_token(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a, b, c = await tres(h)
            await sembrar(h, "vieja", sobre("c-vieja", "vieja", [(a, 1), (b, 1)], [(c, 1)]), ttl=timedelta(minutes=1))
            await sembrar(h, "viva", sobre("c-viva", "viva", [(a, 1), (b, 1)], [(c, 1)]), ttl=timedelta(minutes=30))
            ajena = await h.recuerdo("guitarra de ana", owner="ana")
            ajena2 = await h.recuerdo("violin de ana", owner="ana")
            await sembrar(h, "ana-s", sobre("c-ana", "ana-s", [(ajena, 1), (ajena2, 1)], [(ajena, 1)], owner="ana"),
                          ttl=timedelta(minutes=1))

            def work(conn: sqlite3.Connection) -> int:
                with transaction(conn, immediate=True):
                    return purge_expired_clarifications_on_conn(conn, "max", BASE + timedelta(minutes=5))
            assert await h.db.run(work) == 1
            ids = {r["id"] for r in await h.db.fetch_all("SELECT id FROM memory_link_clarifications")}
            assert ids == {"c-viva", "c-ana"}
            refs = {r["proposal_ref"] for r in await h.db.fetch_all("SELECT proposal_ref FROM proposal_reservations")}
            assert refs == {"c-viva", "c-ana"}


class TestDosConexiones:
    async def test_elegir_y_cancelar_a_la_vez_gana_uno(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a, b, c = await tres(h)
            fila = await sembrar(h, "s1", sobre("c1", "s1", [(a, 1), (b, 1)], [(c, 1)]))
        db_a, db_b = Database(tmp_path / "asuna.db"), Database(tmp_path / "asuna.db")
        try:
            elegir = MemoryLinkClarificationsRepo(db_a).choose(
                "max", "s1", fila.id, 0, fila.payload_ciphertext, b"nueva", BASE,
                required=((a, 1), (b, 1)), allowed_sensitivities=PERMITIDAS)
            cancelar = MemoryLinkClarificationsRepo(db_b).delete_by_ref("max", "s1", fila.id, 0)
            r_elegir, r_cancelar = await asyncio.gather(elegir, cancelar)
            assert (r_elegir == "ok") != (r_cancelar is True)  # exactamente uno
            restante = await db_a.fetch_all("SELECT row_version FROM memory_link_clarifications")
            reservas = await db_a.fetch_all("SELECT proposal_ref FROM proposal_reservations")
            if r_elegir == "ok":
                assert [r[0] for r in restante] == [1] and [r[0] for r in reservas] == ["c1"]
            else:
                assert restante == [] and reservas == []
        finally:
            await db_a.close()
            await db_b.close()


# ---------------------------------------------------------------------------
# Privacidad y respaldo
# ---------------------------------------------------------------------------


class TestPrivacidadYRespaldo:
    async def test_ids_y_contenido_solo_dentro_de_la_carga(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a = await h.recuerdo(f"clases de guitarra {TRAMPA}")
            b = await h.recuerdo(f"clases de ingles {TRAMPA}")
            c = await h.recuerdo("mi horario de trabajo")
            await sembrar(h, "s1", sobre("c1", "s1", [(a, 1), (b, 1)], [(c, 1)]))
            for aguja in (TRAMPA, a, b, c):
                hits = [t for t in await _find_plaintext(h.db, aguja)
                        if t[0] in ("memory_link_clarifications", "proposal_reservations")]
                assert hits == [], aguja

    async def test_respaldo_y_restauracion_conservan_la_aclaracion(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a, b, c = await tres(h)
            fila = await sembrar(h, "s1", sobre("c1", "s1", [(a, 1), (b, 1)], [(c, 1)]))
        copia = tmp_path / "respaldo" / "asuna.backup.db"
        backup_database(tmp_path / "asuna.db", copia)
        restaurada = tmp_path / "restaurada" / "asuna.db"
        restore_database(copia, restaurada)
        db = Database(restaurada)
        try:
            f = await db.fetch_one("SELECT * FROM memory_link_clarifications")
            assert bytes(f["payload_ciphertext"]) == fila.payload_ciphertext
            env = ClarificationPayloadVerifier(FieldCrypto(KEY)).open(
                "max", clarification_id=f["id"], session_id=f["session_id"],
                payload_ciphertext=bytes(f["payload_ciphertext"]))
            assert [x.id for x in env.sides[0].candidates] == [a, b]
            reserva = await db.fetch_one("SELECT proposal_ref FROM proposal_reservations")
            assert reserva["proposal_ref"] == "c1"
        finally:
            await db.close()
