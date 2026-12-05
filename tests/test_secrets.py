"""Pruebas de la carga de la clave maestra."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

from asuna.config.settings import AsunaSettings
from asuna.security import secrets as secrets_module
from asuna.security.secrets import (
    InvalidMasterKeyError,
    MasterKey,
    MissingMasterKeyError,
    _permissions_too_open,
    _running_on_posix,
    generate_master_key,
    load_master_key,
    resolve_master_key,
)


def make_settings(**kwargs: object) -> AsunaSettings:
    kwargs.setdefault("_env_file", None)
    return AsunaSettings(**kwargs)  # type: ignore[arg-type]


VALID_KEY = generate_master_key()


class TestMasterKeyImmutability:
    def test_reassign_material_raises(self) -> None:
        key = MasterKey(b"AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA")
        with pytest.raises(AttributeError):
            key._material = b"BBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB"  # type: ignore[misc]
        assert key.material() == b"AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"

    def test_delete_material_raises(self) -> None:
        key = MasterKey(b"secreto-bytes")
        with pytest.raises(AttributeError):
            del key._material  # type: ignore[misc]
        assert key.material() == b"secreto-bytes"

    def test_cannot_add_new_attribute(self) -> None:
        key = MasterKey(b"secreto-bytes")
        with pytest.raises(AttributeError):
            key.otro = 1  # type: ignore[attr-defined]

    def test_material_preserves_exact_bytes(self) -> None:
        raw = VALID_KEY.encode("ascii")
        assert MasterKey(raw).material() == raw

    def test_bytearray_input_is_copied_defensively(self) -> None:
        source = bytearray(b"clave-mutable-original")
        key = MasterKey(source)
        # Mutar el bytearray original no altera el material almacenado.
        source[0] = ord("X")
        assert key.material() == b"clave-mutable-original"
        assert isinstance(key.material(), bytes)

    def test_memoryview_input_is_copied_defensively(self) -> None:
        buffer = bytearray(b"clave-en-memoryview")
        key = MasterKey(memoryview(buffer))
        buffer[0] = ord("X")
        assert key.material() == b"clave-en-memoryview"
        assert isinstance(key.material(), bytes)

    def test_non_bytes_material_rejected_without_leaking(self) -> None:
        with pytest.raises(TypeError) as exc:
            MasterKey("cadena-secreta-no-bytes")  # type: ignore[arg-type]
        assert "cadena-secreta-no-bytes" not in str(exc.value)

    def test_repr_and_str_hide_value(self) -> None:
        raw = VALID_KEY.encode("ascii")
        key = MasterKey(raw)
        assert VALID_KEY not in repr(key)
        assert VALID_KEY not in str(key)

    def test_resolve_master_key_produces_validated_instance(
        self, tmp_path: Path
    ) -> None:
        key_file = tmp_path / "master.key"
        key_file.write_text(VALID_KEY, encoding="utf-8")
        holder = resolve_master_key(make_settings(master_key_file=key_file))
        assert isinstance(holder, MasterKey)
        assert holder.material() == VALID_KEY.encode("ascii")
        # La instancia resultante también es inmutable.
        with pytest.raises(AttributeError):
            holder._material = b"otro"  # type: ignore[misc]


class TestGenerate:
    def test_returns_valid_fernet_key_without_writing(self, tmp_path: Path) -> None:
        before = set(tmp_path.iterdir())
        key = generate_master_key()
        Fernet(key.encode("ascii"))  # no lanza: es una clave válida
        assert len(key) == 44
        assert set(tmp_path.iterdir()) == before

    def test_each_key_is_different(self) -> None:
        assert generate_master_key() != generate_master_key()


class TestPrecedence:
    def test_env_var_wins(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        other_key = generate_master_key()
        key_file = tmp_path / "clave.key"
        key_file.write_text(other_key, encoding="utf-8")
        monkeypatch.setenv("ASUNA_MASTER_KEY", VALID_KEY)
        monkeypatch.setenv("ASUNA_MASTER_KEY_FILE", str(key_file))
        assert load_master_key(make_settings()) == VALID_KEY.encode("ascii")

    def test_invalid_env_var_fails_without_file_fallback(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        key_file = tmp_path / "clave.key"
        key_file.write_text(VALID_KEY, encoding="utf-8")
        monkeypatch.setenv("ASUNA_MASTER_KEY", "VALOR-TRAMPA-INVALIDO")
        monkeypatch.setenv("ASUNA_MASTER_KEY_FILE", str(key_file))
        with pytest.raises(InvalidMasterKeyError, match="ASUNA_MASTER_KEY"):
            load_master_key(make_settings())

    def test_blank_env_var_falls_through_to_file(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Caso .env copiado de .env.example sin completar: en blanco = ausente.
        key_file = tmp_path / "clave.key"
        key_file.write_text(VALID_KEY + "\n", encoding="utf-8")
        monkeypatch.setenv("ASUNA_MASTER_KEY", "")
        monkeypatch.setenv("ASUNA_MASTER_KEY_FILE", str(key_file))
        assert load_master_key(make_settings()) == VALID_KEY.encode("ascii")

    def test_file_alone_works_and_tolerates_trailing_newline(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        key_file = tmp_path / "clave.key"
        key_file.write_text(VALID_KEY + "\n", encoding="utf-8")
        monkeypatch.setenv("ASUNA_MASTER_KEY_FILE", str(key_file))
        assert load_master_key(make_settings()) == VALID_KEY.encode("ascii")


class TestFailures:
    def test_no_key_anywhere_is_a_typed_clear_error(self) -> None:
        with pytest.raises(MissingMasterKeyError) as excinfo:
            load_master_key(make_settings())
        message = str(excinfo.value)
        assert "ASUNA_MASTER_KEY" in message
        assert "asuna key generate" in message

    def test_missing_file_reports_path(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        missing = tmp_path / "no_existe.key"
        monkeypatch.setenv("ASUNA_MASTER_KEY_FILE", str(missing))
        with pytest.raises(MissingMasterKeyError, match="no_existe.key"):
            load_master_key(make_settings())

    def test_invalid_file_content_fails(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        key_file = tmp_path / "clave.key"
        key_file.write_text("BASURA-TRAMPA-NO-BASE64", encoding="utf-8")
        monkeypatch.setenv("ASUNA_MASTER_KEY_FILE", str(key_file))
        with pytest.raises(InvalidMasterKeyError, match="clave.key"):
            load_master_key(make_settings())

    def test_wrong_length_key_fails(self, monkeypatch: pytest.MonkeyPatch) -> None:
        short = "Y29ydGE="  # base64 válido pero no son 32 bytes
        monkeypatch.setenv("ASUNA_MASTER_KEY", short)
        with pytest.raises(InvalidMasterKeyError, match="32 bytes"):
            load_master_key(make_settings())

    def test_error_messages_never_contain_key_material(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        trap = "TRAMPA-SECRETA-QUE-NO-DEBE-SALIR"
        monkeypatch.setenv("ASUNA_MASTER_KEY", trap)
        with pytest.raises(InvalidMasterKeyError) as excinfo:
            load_master_key(make_settings())
        assert trap not in str(excinfo.value)

    def test_never_generates_nor_writes_a_key(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        missing = tmp_path / "clave.key"
        monkeypatch.setenv("ASUNA_MASTER_KEY_FILE", str(missing))
        with pytest.raises(MissingMasterKeyError):
            load_master_key(make_settings())
        # Ni el archivo configurado ni ningún otro fue creado.
        assert not missing.exists()
        assert list(tmp_path.iterdir()) == []


class TestFilePermissions:
    def test_mode_checks(self) -> None:
        assert _permissions_too_open(0o600) is False
        assert _permissions_too_open(0o400) is False
        assert _permissions_too_open(0o644) is True
        assert _permissions_too_open(0o640) is True
        assert _permissions_too_open(0o666) is True

    def test_posix_detection_matches_current_platform(self) -> None:
        # Se prueba la función sustituible, sin parchear os.name global.
        assert _running_on_posix() is (os.name == "posix")

    def test_open_permissions_warn_on_posix(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        key_file = tmp_path / "clave.key"
        key_file.write_text(VALID_KEY, encoding="utf-8")
        monkeypatch.setenv("ASUNA_MASTER_KEY_FILE", str(key_file))
        monkeypatch.setattr(secrets_module, "_running_on_posix", lambda: True)
        with caplog.at_level("WARNING"):
            key = load_master_key(make_settings())
        assert key == VALID_KEY.encode("ascii")  # advierte, no falla
        assert "chmod 600" in caplog.text
        assert VALID_KEY not in caplog.text

    def test_no_permission_check_outside_posix(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        key_file = tmp_path / "clave.key"
        key_file.write_text(VALID_KEY, encoding="utf-8")
        monkeypatch.setenv("ASUNA_MASTER_KEY_FILE", str(key_file))
        monkeypatch.setattr(secrets_module, "_running_on_posix", lambda: False)
        with caplog.at_level("WARNING"):
            load_master_key(make_settings())
        assert "chmod" not in caplog.text
