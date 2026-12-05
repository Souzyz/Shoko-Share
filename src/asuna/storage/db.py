"""Capa única de acceso a SQLite (decisión C.2 registrada con el usuario).

Un solo proceso, una sola conexión, un solo hilo dedicado: la conexión se
crea, se usa y se cierra dentro del mismo hilo (`check_same_thread=True`),
y el código asíncrono llega a ella vía un ejecutor de un único trabajador.
Esto serializa todo el acceso y evita bloqueos raros de WAL en la Pi.

Ningún módulo fuera de `storage/` debe abrir conexiones SQLite ni escribir
SQL: los repositorios (commit posterior) serán la única puerta.

Todo SQL con valores usa parámetros (`?`); la interpolación de cadenas está
prohibida. La única excepción son los PRAGMA de apertura, que SQLite no
permite parametrizar: sus valores se validan como enteros antes de formatear.
"""

from __future__ import annotations

import asyncio
import sqlite3
import threading
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, TypeVar

from asuna.shutdown_trace import hito

T = TypeVar("T")

_DEFAULT_BUSY_TIMEOUT_MS = 5000


class DatabaseClosedError(RuntimeError):
    """Se intentó usar la base de datos después de cerrarla."""


class DatabasePathReservedError(RuntimeError):
    """La ruta está reservada por una restauración en curso: ninguna
    Database nueva puede abrirla hasta que la reserva se libere."""


class DatabasePathInUseError(RuntimeError):
    """No se puede reservar la ruta: hay conexiones abiertas, aperturas en
    progreso u otra reserva activa en este proceso."""


# Coordinación de rutas del proceso bajo UN MISMO lock (sin ventana TOCTOU
# entre comprobar y abrir): conexiones realmente abiertas, aperturas en
# progreso y reservas de restauración. Lock de hilos porque se toca desde
# los hilos dedicados de cada Database. El registro de apertura se activa
# al crear la conexión, se mantiene durante el cierre y se elimina solo
# DESPUÉS de cerrarla; si abrir o cerrar falla, queda del lado conservador
# (jamás marca libre una conexión posiblemente viva).
_paths_lock = threading.Lock()
_open_paths: dict[Path, int] = {}
_opening_paths: dict[Path, int] = {}
_reserved_paths: set[Path] = set()


def _decrement(counter: dict[Path, int], path: Path) -> None:
    count = counter.get(path, 0) - 1
    if count > 0:
        counter[path] = count
    else:
        counter.pop(path, None)


def is_database_open(path: Path) -> bool:
    """Comprobación thread-safe: ¿alguna Database de ESTE proceso mantiene
    abierta la ruta dada? (No detecta procesos externos.)"""
    resolved = path.resolve()
    with _paths_lock:
        return _open_paths.get(resolved, 0) > 0


@contextmanager
def restore_reservation(path: Path) -> Iterator[None]:
    """Reserva exclusiva de una ruta para restauración.

    Se adquiere solo si no hay conexiones abiertas, aperturas en progreso
    ni otra reserva sobre la ruta; mientras dura, toda Database nueva que
    intente abrirla recibe DatabasePathReservedError (otras rutas siguen
    funcionando). Se libera SIEMPRE al salir: éxito, error o cancelación."""
    resolved = path.resolve()
    with _paths_lock:
        if (
            _open_paths.get(resolved, 0) > 0
            or _opening_paths.get(resolved, 0) > 0
        ):
            raise DatabasePathInUseError(
                f"La ruta {path} tiene conexiones abiertas (o aperturas en "
                "progreso) en este proceso; ciérralas antes de restaurar."
            )
        if resolved in _reserved_paths:
            raise DatabasePathInUseError(
                f"La ruta {path} ya está reservada por otra restauración."
            )
        _reserved_paths.add(resolved)
    try:
        yield
    finally:
        with _paths_lock:
            _reserved_paths.discard(resolved)


@contextmanager
def transaction(
    conn: sqlite3.Connection, immediate: bool = False
) -> Iterator[None]:
    """Transacción explícita: COMMIT al salir bien, ROLLBACK completo ante error.

    Para usarse únicamente dentro de un callable pasado a `Database.run`,
    es decir, dentro del hilo dedicado.

    `immediate=True` emite `BEGIN IMMEDIATE`: toma el candado de escritura
    al abrir, de modo que un patrón comprobar-luego-insertar quede
    serializado también entre procesos distintos sobre el mismo archivo
    (otro escritor espera hasta el commit en vez de leer una foto obsoleta).
    """
    conn.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
    try:
        yield
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")


class Database:
    """Puerta única a la base SQLite de ASUNA."""

    def __init__(
        self,
        db_file: Path,
        busy_timeout_ms: int = _DEFAULT_BUSY_TIMEOUT_MS,
    ) -> None:
        self._db_file = db_file
        self._busy_timeout_ms = int(busy_timeout_ms)
        self._executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="asuna-db"
        )
        # Solo el hilo dedicado toca estos atributos.
        self._conn: sqlite3.Connection | None = None
        self._registered_path: Path | None = None
        self._closed = False

    @property
    def db_file(self) -> Path:
        return self._db_file

    @property
    def closed(self) -> bool:
        return self._closed

    def _connection(self) -> sqlite3.Connection:
        """Crea (una sola vez) y devuelve la conexión. Corre en el hilo dedicado.

        La apertura se coordina con las reservas de restauración bajo el
        mismo lock: primero se declara la apertura en progreso (o se rechaza
        si la ruta está reservada) y solo después se conecta, de modo que
        una restauración no pueda colarse entre la comprobación y la
        apertura."""
        if self._conn is None:
            self._db_file.parent.mkdir(parents=True, exist_ok=True)
            resolved = self._db_file.resolve()
            with _paths_lock:
                if resolved in _reserved_paths:
                    raise DatabasePathReservedError(
                        f"La ruta {self._db_file} está reservada por una "
                        "restauración en curso; inténtalo al terminar."
                    )
                _opening_paths[resolved] = _opening_paths.get(resolved, 0) + 1
            try:
                conn = sqlite3.connect(self._db_file, check_same_thread=True)
                try:
                    conn.row_factory = sqlite3.Row
                    # Autocommit: transacciones explícitas con BEGIN.
                    conn.isolation_level = None
                    conn.execute(
                        f"PRAGMA busy_timeout = {self._busy_timeout_ms:d}"
                    )
                    conn.execute("PRAGMA journal_mode = WAL")
                    conn.execute("PRAGMA foreign_keys = ON")
                except BaseException:
                    conn.close()
                    raise
            except BaseException:
                # Apertura fallida: sin conexión y sin registro sucio.
                with _paths_lock:
                    _decrement(_opening_paths, resolved)
                raise
            with _paths_lock:
                _decrement(_opening_paths, resolved)
                _open_paths[resolved] = _open_paths.get(resolved, 0) + 1
            self._conn = conn
            self._registered_path = resolved
        return self._conn

    async def run(self, fn: Callable[[sqlite3.Connection], T]) -> T:
        """Ejecuta `fn(conexión)` dentro del hilo dedicado y devuelve su resultado."""
        if self._closed:
            raise DatabaseClosedError("La base de datos ya está cerrada.")
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            self._executor, lambda: fn(self._connection())
        )

    async def fetch_all(
        self, sql: str, params: Sequence[Any] = ()
    ) -> list[sqlite3.Row]:
        return await self.run(lambda conn: conn.execute(sql, params).fetchall())

    async def fetch_one(
        self, sql: str, params: Sequence[Any] = ()
    ) -> sqlite3.Row | None:
        return await self.run(lambda conn: conn.execute(sql, params).fetchone())

    async def execute(self, sql: str, params: Sequence[Any] = ()) -> int:
        """Ejecuta una sentencia con parámetros y devuelve el rowcount."""
        return await self.run(lambda conn: conn.execute(sql, params).rowcount)

    async def close(self) -> None:
        """Cierra la conexión en su propio hilo y apaga el ejecutor. Idempotente.

        `run` rechaza operaciones desde el instante en que el cierre inicia
        (`self._closed`). El registro de rutas abiertas se libera únicamente
        DESPUÉS de cerrar la conexión de verdad; si el cierre falla o la
        espera se cancela, el registro queda del lado conservador."""
        if self._closed:
            return
        self._closed = True

        def _close_conn() -> None:
            if self._conn is not None:
                self._conn.close()
                self._conn = None
                if self._registered_path is not None:
                    with _paths_lock:
                        _decrement(_open_paths, self._registered_path)
                    self._registered_path = None

        loop = asyncio.get_running_loop()
        hito("db.executor.envio")
        await loop.run_in_executor(self._executor, _close_conn)
        hito("db.executor.retorno")
        self._executor.shutdown(wait=True)
        hito("db.executor.shutdown_fin")
