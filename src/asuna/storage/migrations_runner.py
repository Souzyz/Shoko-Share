"""Runner mínimo de migraciones SQL numeradas.

Descubre archivos `NNNN_nombre.sql` en el directorio de migraciones, los
aplica en orden estricto y registra cada uno en `schema_migrations`. Cada
migración corre dentro de su propia transacción: ante cualquier error se
hace ROLLBACK completo y la migración NO queda registrada como aplicada.
Ejecutar el runner de nuevo es idempotente.

La separación en sentencias usa `sqlite3.complete_statement()` de la
biblioteca estándar: se acumulan líneas hasta que forman una sentencia
completa. Eso soporta punto y coma dentro de literales de cadena, en
comentarios de línea (`--`), de bloque (`/* */`) e inline. Única restricción
de formato para nuestros archivos: cada sentencia termina con punto y coma
al final de su línea (dos sentencias en la misma línea no se separan).
No se usa `executescript` porque hace COMMIT implícito y rompería la
atomicidad por migración.
"""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from asuna.storage.db import Database, transaction

PACKAGED_MIGRATIONS_DIR: Path = Path(__file__).resolve().parent / "migrations"

_MIGRATION_NAME_RE = re.compile(r"^(\d{4})_[a-z0-9_]+\.sql$")


class MigrationError(RuntimeError):
    """Error de descubrimiento o aplicación de migraciones."""


@dataclass(frozen=True)
class Migration:
    number: int
    name: str
    path: Path


def discover_migrations(migrations_dir: Path) -> list[Migration]:
    """Lista las migraciones del directorio, validando nombres y numeración."""
    if not migrations_dir.is_dir():
        raise MigrationError(
            f"No existe el directorio de migraciones: {migrations_dir}"
        )
    migrations: list[Migration] = []
    for path in sorted(migrations_dir.iterdir()):
        if path.name.startswith(".") or path.is_dir():
            continue
        match = _MIGRATION_NAME_RE.match(path.name)
        if match is None:
            raise MigrationError(
                f"Nombre de migración inválido: {path.name!r}; "
                "se esperaba el formato NNNN_nombre.sql en minúsculas"
            )
        migrations.append(
            Migration(number=int(match.group(1)), name=path.name, path=path)
        )
    numbers = [m.number for m in migrations]
    duplicates = {n for n in numbers if numbers.count(n) > 1}
    if duplicates:
        raise MigrationError(
            f"Números de migración duplicados: {sorted(duplicates)}"
        )
    return sorted(migrations, key=lambda m: m.number)


def _has_code(fragment: str) -> bool:
    """Indica si el fragmento contiene algo más que espacios y comentarios."""
    i, n = 0, len(fragment)
    while i < n:
        char = fragment[i]
        if char in " \t\r\n":
            i += 1
        elif fragment.startswith("--", i):
            newline = fragment.find("\n", i)
            i = n if newline == -1 else newline + 1
        elif fragment.startswith("/*", i):
            end = fragment.find("*/", i + 2)
            if end == -1:
                return False
            i = end + 2
        else:
            return True
    return False


def _split_statements(sql_text: str) -> list[str]:
    """Separa un archivo de migración en sentencias individuales.

    Acumula líneas hasta que `sqlite3.complete_statement()` reconoce una
    sentencia completa; los fragmentos que solo contienen comentarios se
    descartan. Código sobrante sin punto y coma final es un error.
    """
    statements: list[str] = []
    buffer_lines: list[str] = []
    for line in sql_text.splitlines():
        buffer_lines.append(line)
        candidate = "\n".join(buffer_lines) + "\n"
        if sqlite3.complete_statement(candidate):
            if _has_code(candidate):
                statements.append(candidate.strip())
            buffer_lines = []
    remainder = "\n".join(buffer_lines)
    if _has_code(remainder):
        raise MigrationError(
            "La migración termina con una sentencia incompleta "
            "(falta el punto y coma final)"
        )
    return statements


def _ensure_schema_migrations(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations ("
        " name TEXT PRIMARY KEY,"
        " applied_at TEXT NOT NULL"
        ")"
    )


async def apply_migrations(
    db: Database, migrations_dir: Path | None = None
) -> list[str]:
    """Aplica las migraciones pendientes y devuelve los nombres aplicados."""
    directory = migrations_dir if migrations_dir is not None else PACKAGED_MIGRATIONS_DIR
    migrations = discover_migrations(directory)

    def work(conn: sqlite3.Connection) -> list[str]:
        _ensure_schema_migrations(conn)
        applied_rows = conn.execute("SELECT name FROM schema_migrations").fetchall()
        already_applied = {row["name"] for row in applied_rows}

        applied_now: list[str] = []
        for migration in migrations:
            if migration.name in already_applied:
                continue
            statements = _split_statements(
                migration.path.read_text(encoding="utf-8")
            )
            if not statements:
                raise MigrationError(
                    f"La migración {migration.name} no contiene sentencias"
                )
            try:
                with transaction(conn):
                    for statement in statements:
                        conn.execute(statement)
                    conn.execute(
                        "INSERT INTO schema_migrations (name, applied_at)"
                        " VALUES (?, ?)",
                        (
                            migration.name,
                            datetime.now(timezone.utc).isoformat(),
                        ),
                    )
            except sqlite3.Error as error:
                raise MigrationError(
                    f"Fallo al aplicar {migration.name}; se revirtió por completo: "
                    f"{error}"
                ) from error
            applied_now.append(migration.name)
        return applied_now

    return await db.run(work)
