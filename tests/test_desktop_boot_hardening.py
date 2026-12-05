"""Pruebas del endurecimiento del arranque Desktop (microcommit 1 de auditoría).

Cubren: `on_locked` corre SOLO tras adquirir el mutex (una segunda instancia no
tiene efectos persistentes antes del candado) y el Redactor de etapa 2 usa la
clave maestra EXACTA capturada en el boot, inmune a un cambio del archivo de
clave posterior (y sin tratar el contenido nuevo como clave usada).
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet
from pydantic import SecretStr

from asuna.config.settings import AsunaSettings
from asuna.interfaces.desktop.lifecycle import DesktopLifecycle
from asuna.interfaces.desktop.single_instance import InMemoryGuard
from asuna.logging_bootstrap import bootstrap_stage2
from asuna.security.redaction import REDACTED, Redactor
from asuna.security.secrets import generate_master_key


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


async def _fake_builder(_settings) -> FakeApp:  # noqa: ANN001
    return FakeApp()


def _guard() -> InMemoryGuard:
    return InMemoryGuard(set())


class TestOnLockedOrdering:
    async def test_on_locked_runs_after_mutex_on_ready(self) -> None:
        settings = AsunaSettings(master_key=SecretStr(generate_master_key()))
        calls: list[str] = []
        life = DesktopLifecycle(
            settings,
            _guard(),
            app_builder=_fake_builder,
            scheduler_builder=lambda a, s: FakeScheduler(),
            on_locked=lambda: calls.append("locked"),
        )
        result = await life.start()
        assert result.status == "ready"
        assert calls == ["locked"]
        await life.shutdown()

    async def test_second_instance_has_zero_side_effects(self) -> None:
        registry: set[str] = set()
        InMemoryGuard(registry).acquire()  # el candado YA está tomado
        counters = {"locked": 0, "settings": 0, "app": 0}

        def factory() -> AsunaSettings:
            counters["settings"] += 1
            raise AssertionError("una segunda instancia no debe leer Settings")

        async def app_builder(_s):  # noqa: ANN001
            counters["app"] += 1
            raise AssertionError("una segunda instancia no debe abrir AppContext")

        second = DesktopLifecycle(
            factory,
            InMemoryGuard(registry),
            app_builder=app_builder,
            scheduler_builder=lambda a, s: FakeScheduler(),
            on_locked=lambda: counters.__setitem__("locked", counters["locked"] + 1),
        )
        result = await second.start()
        assert result.status == "already_running"
        # Ni hook, ni Settings, ni AppContext: cero efectos antes del mutex.
        assert counters == {"locked": 0, "settings": 0, "app": 0}


class TestStage2RedactorBootKey:
    async def test_uses_boot_key_immune_to_file_change(self, tmp_path: Path) -> None:
        key1 = Fernet.generate_key().decode("ascii")
        key_file = tmp_path / "master.key"
        key_file.write_text(key1, encoding="utf-8")
        settings = AsunaSettings(  # type: ignore[call-arg]
            _env_file=None,
            master_key_file=key_file,
            paths={"data_dir": tmp_path / "data"},
        )
        life = DesktopLifecycle(
            settings,
            _guard(),
            app_builder=_fake_builder,
            scheduler_builder=lambda a, s: FakeScheduler(),
        )
        result = await life.start()
        assert result.status == "ready"

        # El archivo cambia DESPUÉS del boot, a un contenido "sin forma".
        nuevo = "CONTENIDO_NUEVO_SIN_FORMA_9999"
        key_file.write_text(nuevo, encoding="utf-8")

        redactor = life.stage2_redactor()
        assert redactor is not None
        # La clave REALMENTE usada (key1) se sigue redactando.
        assert key1 not in redactor.redact(f"clave usada: {key1} fin")
        # El contenido NUEVO del archivo no se trata como clave utilizada.
        assert nuevo in redactor.redact(f"nuevo contenido: {nuevo} fin")
        await life.shutdown()

    def test_redactor_repr_never_exposes_secrets(self) -> None:
        redactor = Redactor()
        redactor.add_secret("SECRETO-QUE-NO-DEBE-VERSE-EN-REPR")
        assert "SECRETO-QUE-NO-DEBE-VERSE-EN-REPR" not in repr(redactor)


class TestStage2ExplicitRedactor:
    def test_explicit_redactor_is_not_re_resolved(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import asuna.logging_bootstrap as lb

        def _boom(_settings):  # noqa: ANN001
            raise AssertionError("no debe re-resolver la clave con redactor explícito")

        monkeypatch.setattr(lb, "build_redactor", _boom)
        redactor = Redactor()
        redactor.add_secret("SECRETO_EXPLICITO_SIN_FORMA")
        settings = AsunaSettings(  # type: ignore[call-arg]
            _env_file=None, paths={"data_dir": tmp_path / "data"}
        )
        logger = bootstrap_stage2(settings, redactor=redactor)
        logger.info("fuga: SECRETO_EXPLICITO_SIN_FORMA en depuracion")
        text = (tmp_path / "data" / "logs" / "asuna.log").read_text(encoding="utf-8")
        assert "SECRETO_EXPLICITO_SIN_FORMA" not in text
        assert REDACTED in text
