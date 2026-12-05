"""Pruebas del cifrado por campos, incluida la integración con oauth_tokens."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pytest

from asuna.security.crypto import (
    DecryptionError,
    FieldCrypto,
    InvalidCryptoKeyError,
)
from asuna.security.secrets import generate_master_key
from asuna.storage.db import Database
from asuna.storage.migrations_runner import apply_migrations
from asuna.storage.repos.oauth_tokens import OAuthTokenRow, OAuthTokensRepo

KEY = generate_master_key().encode("ascii")
NOW = datetime(2026, 7, 19, 12, 0, 0, tzinfo=timezone.utc)


class TestFieldCrypto:
    def test_roundtrip_is_exact_including_binary(self) -> None:
        crypto = FieldCrypto(KEY)
        plaintext = b"contenido \x00\xff\xfe con bytes crudos y acentos: \xc3\xa1"
        assert crypto.decrypt(crypto.encrypt(plaintext)) == plaintext

    def test_ciphertext_does_not_contain_plaintext(self) -> None:
        crypto = FieldCrypto(KEY)
        assert b"TRAMPA-visible" not in crypto.encrypt(b"TRAMPA-visible")

    def test_tampered_ciphertext_raises_domain_error(self) -> None:
        crypto = FieldCrypto(KEY)
        ciphertext = bytearray(crypto.encrypt(b"dato"))
        ciphertext[-1] ^= 0xFF
        with pytest.raises(DecryptionError, match="alterado"):
            crypto.decrypt(bytes(ciphertext))

    def test_wrong_key_raises_domain_error_without_content(self) -> None:
        ciphertext = FieldCrypto(KEY).encrypt(b"SECRETO-TRAMPA-XYZ")
        other = FieldCrypto(generate_master_key().encode("ascii"))
        with pytest.raises(DecryptionError) as excinfo:
            other.decrypt(ciphertext)
        assert "SECRETO-TRAMPA-XYZ" not in str(excinfo.value)

    def test_invalid_key_rejected_at_init_without_leaking(self) -> None:
        with pytest.raises(InvalidCryptoKeyError) as excinfo:
            FieldCrypto(b"CLAVE-TRAMPA-INVALIDA")
        assert "CLAVE-TRAMPA-INVALIDA" not in str(excinfo.value)

    def test_str_key_rejected(self) -> None:
        with pytest.raises(InvalidCryptoKeyError):
            FieldCrypto(generate_master_key())  # type: ignore[arg-type]

    def test_bytes_only_api(self) -> None:
        crypto = FieldCrypto(KEY)
        with pytest.raises(TypeError, match="bytes"):
            crypto.encrypt("texto")  # type: ignore[arg-type]
        with pytest.raises(TypeError, match="bytes"):
            crypto.decrypt("texto")  # type: ignore[arg-type]


class TestOAuthTokensIntegration:
    async def test_encrypted_token_roundtrip_and_no_plaintext_on_disk(
        self, tmp_path: Path
    ) -> None:
        marker = b"TRAMPA-REFRESH-TOKEN-9f8e7d"
        plaintext = b'{"refresh_token": "' + marker + b'", "scope": "cal"}'
        crypto = FieldCrypto(KEY)

        db_file = tmp_path / "asuna.db"
        database = Database(db_file)
        try:
            await apply_migrations(database)
            repo = OAuthTokensRepo(database)
            await repo.upsert(
                OAuthTokenRow(
                    provider="google",
                    ciphertext=crypto.encrypt(plaintext),
                    scopes=["calendar.readonly"],
                    updated_at=NOW,
                )
            )

            # Inspección directa del BLOB guardado.
            row = await database.fetch_one(
                "SELECT ciphertext FROM oauth_tokens WHERE provider = ?",
                ("google",),
            )
            assert row is not None
            assert marker not in row["ciphertext"]

            # Inspección cruda de los archivos de la base (incluido el WAL).
            def checkpoint(conn: sqlite3.Connection) -> None:
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

            await database.run(checkpoint)
            raw = db_file.read_bytes()
            wal = db_file.with_name(db_file.name + "-wal")
            if wal.exists():
                raw += wal.read_bytes()
            assert marker not in raw

            # Descifrar recupera el valor exacto.
            stored = await repo.get("google")
            assert stored is not None
            assert crypto.decrypt(stored.ciphertext) == plaintext
        finally:
            await database.close()
