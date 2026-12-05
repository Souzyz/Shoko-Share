"""Repositorio tipado de `oauth_tokens`.

Este repositorio recibe y devuelve exclusivamente `bytes` de material ya
cifrado (ciphertext Fernet). No cifra, no descifra y no acepta tokens en
texto plano: pasar `str` es un error de tipo, no una conversión. El cifrado
vive en `security/`; el LLM jamás ve estos datos.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field

from asuna.storage.db import Database
from asuna.storage.timefmt import from_utc_iso, to_utc_iso


class OAuthTokenRow(BaseModel):
    model_config = ConfigDict(frozen=True)

    provider: str
    # strict=True: pydantic no acepta str por coerción; solo bytes reales.
    ciphertext: bytes = Field(strict=True)
    scopes: list[str]
    updated_at: datetime


def _row_to_model(row: sqlite3.Row) -> OAuthTokenRow:
    return OAuthTokenRow(
        provider=row["provider"],
        ciphertext=row["ciphertext"],
        scopes=row["scopes"].split(" ") if row["scopes"] else [],
        updated_at=from_utc_iso(row["updated_at"]),
    )


class OAuthTokensRepo:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def upsert(self, token: OAuthTokenRow) -> None:
        if not isinstance(token.ciphertext, bytes):
            raise TypeError(
                "oauth_tokens solo almacena ciphertext en bytes; "
                "jamás tokens en texto plano"
            )
        await self._db.execute(
            "INSERT INTO oauth_tokens (provider, ciphertext, scopes, updated_at)"
            " VALUES (?, ?, ?, ?)"
            " ON CONFLICT (provider) DO UPDATE SET"
            "  ciphertext = excluded.ciphertext,"
            "  scopes = excluded.scopes,"
            "  updated_at = excluded.updated_at",
            (
                token.provider,
                token.ciphertext,
                " ".join(token.scopes),
                to_utc_iso(token.updated_at),
            ),
        )

    async def get(self, provider: str) -> OAuthTokenRow | None:
        row = await self._db.fetch_one(
            "SELECT * FROM oauth_tokens WHERE provider = ?", (provider,)
        )
        return _row_to_model(row) if row is not None else None

    async def delete(self, provider: str) -> bool:
        count = await self._db.execute(
            "DELETE FROM oauth_tokens WHERE provider = ?", (provider,)
        )
        return count == 1
