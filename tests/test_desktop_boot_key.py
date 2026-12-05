"""Prueba de la clave maestra ÚNICA e INMUTABLE por boot (microcommit de auditoría).

Cubre la carrera real que la prueba anterior no cubría: si el archivo de clave se
reemplaza DURANTE el app_builder (o en cualquier frontera del arranque), todos los
consumidores del mismo boot —AppContext/memoria/recordatorios, scheduler y
Redactor— siguen usando la clave resuelta UNA vez tras el mutex; el contenido
nuevo del archivo no se toma como clave del boot. Un reintento del Gate produce un
boot nuevo e independiente. El archivo no se relee tras fijar la clave.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet

from asuna.config.settings import AsunaSettings
from asuna.interfaces.desktop.lifecycle import DesktopLifecycle
from asuna.interfaces.desktop.single_instance import InMemoryGuard
from asuna.security.secrets import (
    InvalidMasterKeyError,
    MasterKey,
    resolve_master_key,
)


class FakeApp:
    def __init__(self) -> None:
        self.db = object()
        self.provider = SimpleNamespace(name="fake")
        self.conversation = object()
        self.session = object()
        self.budget = object()
        self.memory_service = None
        self.reminder_service = None
        self.settings = SimpleNamespace(
            identity=SimpleNamespace(owner_id="max"),
            timezone="America/Mexico_City",
        )

    async def close(self) -> None:
        return None


class FakeScheduler:
    async def run_forever(self, stop: asyncio.Event) -> None:
        await stop.wait()

    async def aclose(self) -> None:
        return None

    def avisos_backend(self):  # noqa: ANN201
        from asuna.interfaces.presentation.runtime import AvisosBackend

        return AvisosBackend.CONFIGURADO


def _guard() -> InMemoryGuard:
    return InMemoryGuard(set())


def _settings(tmp_path: Path, key_file: Path) -> AsunaSettings:
    return AsunaSettings(  # type: ignore[call-arg]
        _env_file=None,
        master_key_file=key_file,
        paths={"data_dir": tmp_path / "data"},
        notifications={"backend": "console"},
    )


def _recording_builders(recorded: dict, *, change_file=None, new_content=""):
    async def app_builder(settings, master_key):  # noqa: ANN001
        recorded["app"] = master_key.material()
        if change_file is not None:  # simula el reemplazo del archivo a mitad
            change_file.write_text(new_content, encoding="utf-8")
        return FakeApp()

    def scheduler_builder(app, settings, master_key):  # noqa: ANN001
        recorded["sched"] = master_key.material()
        return FakeScheduler()

    return app_builder, scheduler_builder


class TestRaceInsideBuilder:
    async def test_all_consumers_keep_boot_key_A(self, tmp_path: Path) -> None:
        key_a = Fernet.generate_key().decode("ascii")
        key_file = tmp_path / "master.key"
        key_file.write_text(key_a, encoding="utf-8")
        settings = _settings(tmp_path, key_file)
        recorded: dict = {}
        content_b = "CONTENIDO_B_SIN_FORMA_5521"
        app_builder, sched_builder = _recording_builders(
            recorded, change_file=key_file, new_content=content_b
        )
        life = DesktopLifecycle(
            settings, _guard(), app_builder=app_builder, scheduler_builder=sched_builder
        )
        result = await life.start()
        assert result.status == "ready"
        # AppContext y scheduler recibieron A (la clave fijada del boot).
        assert recorded["app"] == key_a.encode("ascii")
        assert recorded["sched"] == key_a.encode("ascii")
        # El Redactor conoce A y NO el contenido nuevo B del archivo.
        redactor = life.stage2_redactor()
        assert key_a not in redactor.redact(f"clave usada: {key_a}")
        assert content_b in redactor.redact(f"contenido nuevo: {content_b}")
        await life.shutdown()


class TestGateRetryIndependentBoot:
    async def test_retry_after_missing_uses_new_key_B(self, tmp_path: Path) -> None:
        key_file = tmp_path / "master.key"  # aún NO existe
        settings = _settings(tmp_path, key_file)
        recorded: dict = {}
        app_builder, sched_builder = _recording_builders(recorded)
        life = DesktopLifecycle(
            settings, _guard(), app_builder=app_builder, scheduler_builder=sched_builder
        )
        # Primer intento: sin clave ⇒ Gate cerrado, nada construido.
        first = await life.start()
        assert first.status == "gate"
        assert recorded == {}

        # Se coloca B y se reintenta: boot NUEVO con B en todos los consumidores.
        key_b = Fernet.generate_key().decode("ascii")
        key_file.write_text(key_b, encoding="utf-8")
        second = await life.start()
        assert second.status == "ready"
        assert recorded["app"] == key_b.encode("ascii")
        assert recorded["sched"] == key_b.encode("ascii")
        redactor = life.stage2_redactor()
        assert key_b not in redactor.redact(f"clave B: {key_b}")
        await life.shutdown()


class TestFileReadOncePerBoot:
    def test_key_file_read_exactly_once(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Boot REAL (build_app y scheduler por defecto) con la clave fijada:
        # load_master_key se llama EXACTAMENTE una vez (en resolve_master_key).
        import asuna.app as app_mod
        import asuna.interfaces.desktop.lifecycle as lifecycle_mod
        import asuna.security.secrets as secrets_mod

        key = Fernet.generate_key().decode("ascii")
        key_file = tmp_path / "master.key"
        key_file.write_text(key, encoding="utf-8")
        settings = _settings(tmp_path, key_file)

        calls = {"n": 0}
        real = secrets_mod.load_master_key

        def counting(s):  # noqa: ANN001
            calls["n"] += 1
            return real(s)

        for module in (secrets_mod, app_mod, lifecycle_mod):
            monkeypatch.setattr(module, "load_master_key", counting, raising=False)

        life = DesktopLifecycle(settings, _guard())  # build_app y scheduler REALES

        async def _boot_and_close() -> str:
            result = await life.start()
            await life.shutdown()
            return result.status

        status = asyncio.run(_boot_and_close())
        assert status == "ready"
        assert calls["n"] == 1  # una sola lectura por boot; nadie relee el archivo


class TestNoExposure:
    def test_master_key_repr_and_str_hide_value(self) -> None:
        key = Fernet.generate_key().decode("ascii")
        holder = MasterKey(key.encode("ascii"))
        assert key not in repr(holder)
        assert key not in str(holder)
        assert holder.material() == key.encode("ascii")  # sí lo entrega explícito

    async def test_lifecycle_repr_does_not_leak_key(self, tmp_path: Path) -> None:
        key = Fernet.generate_key().decode("ascii")
        key_file = tmp_path / "master.key"
        key_file.write_text(key, encoding="utf-8")
        settings = _settings(tmp_path, key_file)
        app_builder, sched_builder = _recording_builders({})
        life = DesktopLifecycle(
            settings, _guard(), app_builder=app_builder, scheduler_builder=sched_builder
        )
        await life.start()
        assert key not in repr(life)
        assert key not in repr(life.stage2_redactor())
        await life.shutdown()

    def test_invalid_key_error_does_not_contain_value(self, tmp_path: Path) -> None:
        malo = "clave-invalida-no-fernet-pero-secreta-1234"
        key_file = tmp_path / "master.key"
        key_file.write_text(malo, encoding="utf-8")
        settings = _settings(tmp_path, key_file)
        with pytest.raises(InvalidMasterKeyError) as exc:
            resolve_master_key(settings)
        assert malo not in str(exc.value)
