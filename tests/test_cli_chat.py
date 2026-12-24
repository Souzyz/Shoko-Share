"""Pruebas de la CLI de chat con servicios reales y proveedor falso."""

from __future__ import annotations

import os
import stat
from pathlib import Path
from types import SimpleNamespace

import httpx
import openai as openai_sdk
import pytest

from asuna.app import build_app
from asuna.config.settings import AsunaSettings
from asuna.core.session import SessionService
from asuna.interfaces.cli.main import (
    SESSION_FILE_NAME,
    ChatCli,
    load_or_create_session_id,
    new_session_id,
)
from asuna.llm.models import UsageMetadata
from asuna.llm.providers.fake import FakeProvider
from asuna.llm.providers.local import LocalProvider
from asuna.llm.providers.openai import OpenAIProvider
from asuna.storage.repos.session_state import SessionStateRepo

PERSONA_FILES = {
    "principios.md": "# Principios\nSoy ASUNA.",
    "comunicacion.md": "# Comunicación\nClara.",
    "preferencias.yaml": "idioma:\n  principal: es-MX\n",
    "limites.md": "# Límites\nNo invento hechos.",
}


@pytest.fixture
def persona_dir(tmp_path: Path) -> Path:
    directory = tmp_path / "persona"
    directory.mkdir()
    for name, content in PERSONA_FILES.items():
        (directory / name).write_text(content, encoding="utf-8")
    return directory


def make_settings(
    tmp_path: Path, persona_dir: Path, **overrides: object
) -> AsunaSettings:
    values: dict[str, object] = {
        "_env_file": None,
        "paths": {"data_dir": tmp_path / "data", "persona_dir": persona_dir},
        "llm": {"provider": "fake"},
    }
    values.update(overrides)
    return AsunaSettings(**values)  # type: ignore[arg-type]


class TestSessionFile:
    def test_created_atomically_and_private(self, tmp_path: Path) -> None:
        data_dir = tmp_path / "data"
        session_id = load_or_create_session_id(data_dir)
        path = data_dir / SESSION_FILE_NAME
        assert path.is_file()
        assert path.read_text(encoding="utf-8").strip() == session_id
        # Sin temporales residuales (escritura atómica).
        assert [p.name for p in data_dir.iterdir()] == [SESSION_FILE_NAME]
        if os.name == "posix":
            mode = stat.S_IMODE(path.stat().st_mode)
            assert mode & 0o077 == 0
        # Releer conserva el mismo id.
        assert load_or_create_session_id(data_dir) == session_id

    def test_new_session_replaces_pointer_only(self, tmp_path: Path) -> None:
        data_dir = tmp_path / "data"
        first = load_or_create_session_id(data_dir)
        second = new_session_id(data_dir)
        assert first != second
        assert load_or_create_session_id(data_dir) == second


class TestCommands:
    async def test_exit_new_and_status(
        self, tmp_path: Path, persona_dir: Path
    ) -> None:
        settings = make_settings(
            tmp_path,
            persona_dir,
            llm={"provider": "fake", "api_key": "sk-TRAMPA-status-1234"},
        )
        app = await build_app(settings)
        try:
            cli = ChatCli(app, load_or_create_session_id(settings.paths.data_dir))

            lines, keep_going = await cli.handle_line("/exit")
            assert keep_going is False

            old_id = cli.session_id
            lines, keep_going = await cli.handle_line("/new")
            assert keep_going is True
            assert cli.session_id != old_id
            assert cli.session_id in lines[0]

            lines, _ = await cli.handle_line("/status")
            status_text = "\n".join(lines)
            assert "fake" in status_text
            assert settings.llm.model in status_text
            assert cli.session_id in status_text
            assert "MXN" in status_text
            assert "sk-TRAMPA-status-1234" not in status_text
        finally:
            await app.close()

    async def test_new_does_not_delete_previous_sessions(
        self, tmp_path: Path, persona_dir: Path
    ) -> None:
        settings = make_settings(tmp_path, persona_dir)
        app = await build_app(settings)
        try:
            cli = ChatCli(app, load_or_create_session_id(settings.paths.data_dir))
            first_id = cli.session_id
            await cli.handle_line("hola primera sesión")
            await cli.handle_line("/new")
            await cli.handle_line("hola segunda sesión")

            loader = SessionService(SessionStateRepo(app.db))
            old_snapshot = await loader.load(first_id)
            new_snapshot = await loader.load(cli.session_id)
            assert len(old_snapshot.turns) == 2  # intacta
            assert len(new_snapshot.turns) == 2
        finally:
            await app.close()

    async def test_normal_message_prints_only_the_reply(
        self, tmp_path: Path, persona_dir: Path
    ) -> None:
        settings = make_settings(tmp_path, persona_dir)
        provider = FakeProvider(script=["respuesta única de asuna"])
        app = await build_app(settings, provider=provider)
        try:
            cli = ChatCli(app, "cli-prueba")
            lines, _ = await cli.handle_line("hola")
            assert lines == ["respuesta única de asuna"]
        finally:
            await app.close()

    async def test_blank_input_is_ignored(
        self, tmp_path: Path, persona_dir: Path
    ) -> None:
        settings = make_settings(tmp_path, persona_dir)
        app = await build_app(settings)
        try:
            cli = ChatCli(app, "cli-prueba")
            assert await cli.handle_line("   ") == ([], True)
        finally:
            await app.close()


class TestHonestMessages:
    async def test_budget_exhausted(
        self, tmp_path: Path, persona_dir: Path
    ) -> None:
        settings = make_settings(
            tmp_path,
            persona_dir,
            budget={"daily_limit_mxn": 0.01, "monthly_limit_mxn": 100.0},
        )
        app = await build_app(settings)
        try:
            await app.budget.record_usage(
                UsageMetadata(estimated_cost_mxn=0.01), "fake"
            )
            cli = ChatCli(app, "cli-prueba")
            lines, _ = await cli.handle_line("hola")
            assert "Presupuesto agotado" in lines[0]
            assert "hasta mañana" in lines[0]
        finally:
            await app.close()

    async def test_authentication_error(
        self, tmp_path: Path, persona_dir: Path
    ) -> None:
        request = httpx.Request("POST", "https://api.openai.com/v1/responses")
        error = openai_sdk.AuthenticationError(
            "bad key", response=httpx.Response(401, request=request), body=None
        )

        class FailingEndpoint:
            async def create(self, **kwargs):
                raise error

        client = SimpleNamespace(responses=FailingEndpoint())
        settings = make_settings(
            tmp_path,
            persona_dir,
            llm={"provider": "openai", "api_key": "clave-local"},
        )
        app = await build_app(
            settings, provider=OpenAIProvider(client, settings.llm.model)
        )
        try:
            cli = ChatCli(app, "cli-prueba")
            lines, _ = await cli.handle_line("hola")
            assert "ASUNA_LLM__API_KEY" in lines[0]
        finally:
            await app.close()

    async def test_offline_connection_error(
        self, tmp_path: Path, persona_dir: Path
    ) -> None:
        error = openai_sdk.APIConnectionError(
            request=httpx.Request("POST", "https://api.openai.com")
        )

        class FailingEndpoint:
            async def create(self, **kwargs):
                raise error

        client = SimpleNamespace(responses=FailingEndpoint())
        settings = make_settings(
            tmp_path,
            persona_dir,
            llm={"provider": "openai", "api_key": "clave-local"},
        )
        app = await build_app(
            settings, provider=OpenAIProvider(client, settings.llm.model)
        )
        try:
            cli = ChatCli(app, "cli-prueba")
            lines, _ = await cli.handle_line("hola")
            assert "offline" in lines[0]
        finally:
            await app.close()

    async def test_unpersisted_reply_warns(
        self, tmp_path: Path, persona_dir: Path
    ) -> None:
        settings = make_settings(
            tmp_path,
            persona_dir,
            session={"max_turn_chars": 60},
        )
        long_reply = "respuesta laaaarga " * 10
        app = await build_app(settings, provider=FakeProvider(script=[long_reply]))
        try:
            cli = ChatCli(app, "cli-prueba")
            lines, _ = await cli.handle_line("hola")
            assert lines[0] == long_reply
            assert any("NO quedó guardada" in line for line in lines[1:])
        finally:
            await app.close()

    async def test_incomplete_reply_warns_honestly(
        self, tmp_path: Path, persona_dir: Path
    ) -> None:
        incomplete = SimpleNamespace(
            output=[
                SimpleNamespace(
                    type="message",
                    content=[
                        SimpleNamespace(type="output_text", text="parcial…")
                    ],
                )
            ],
            usage=SimpleNamespace(
                input_tokens=10, output_tokens=5, input_tokens_details=None
            ),
            model="gpt-5.4-mini-2026-03-17",
            status="incomplete",
        )

        class Endpoint:
            async def create(self, **kwargs):
                return incomplete

        settings = make_settings(
            tmp_path,
            persona_dir,
            llm={"provider": "openai", "api_key": "clave-local"},
        )
        app = await build_app(
            settings,
            provider=OpenAIProvider(
                SimpleNamespace(responses=Endpoint()), settings.llm.model
            ),
        )
        try:
            cli = ChatCli(app, "cli-prueba")
            lines, _ = await cli.handle_line("hola")
            assert lines[0] == "parcial…"
            assert any("INCOMPLETA" in line for line in lines[1:])
        finally:
            await app.close()

    async def test_invalid_message(
        self, tmp_path: Path, persona_dir: Path
    ) -> None:
        settings = make_settings(tmp_path, persona_dir)
        app = await build_app(settings)
        try:
            cli = ChatCli(app, "cli-prueba")
            lines, _ = await cli.handle_line("x" * 9000)
            assert "Mensaje no válido" in lines[0]
        finally:
            await app.close()


class TestLocalProviderMessages:
    def _local_provider(self, settings: AsunaSettings, handler) -> LocalProvider:
        client = httpx.AsyncClient(
            base_url=settings.local.base_url,
            transport=httpx.MockTransport(handler),
        )
        return LocalProvider(client, settings.local.model)

    async def test_status_shows_the_local_model(
        self, tmp_path: Path, persona_dir: Path
    ) -> None:
        settings = make_settings(
            tmp_path, persona_dir, llm={"provider": "local"}
        )
        provider = self._local_provider(
            settings, lambda request: httpx.Response(500)
        )
        app = await build_app(settings, provider=provider)
        try:
            cli = ChatCli(app, "cli-prueba")
            lines, _ = await cli.handle_line("/status")
            status_text = "\n".join(lines)
            assert "local" in status_text
            assert settings.local.model in status_text  # qwen3.5:4b
            assert settings.llm.model not in status_text  # no el de la nube
        finally:
            await app.close()

    async def test_runtime_down_message_is_honest(
        self, tmp_path: Path, persona_dir: Path
    ) -> None:
        def refuse(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("connection refused", request=request)

        settings = make_settings(
            tmp_path, persona_dir, llm={"provider": "local"}
        )
        app = await build_app(
            settings, provider=self._local_provider(settings, refuse)
        )
        try:
            cli = ChatCli(app, "cli-prueba")
            lines, _ = await cli.handle_line("hola")
            # Con proveedor local el problema no es el internet: el aviso
            # apunta al runtime, no al modo offline.
            assert "runtime local" in lines[0]
            assert "internet" not in lines[0]
        finally:
            await app.close()
