"""Pruebas de integración del ScopeGuard en ConversationService.

La prueba de cortocircuito es estructural: el PersonaLoader apunta a un
directorio INEXISTENTE, de modo que si la intercepción tocara Persona (y
por lo tanto memoria y contexto, que vienen después), la prueba fallaría
con PersonaError. El FakeProvider cuenta llamadas y el BudgetService real
demuestra que no se consulta presupuesto ni se insertan filas.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from pathlib import Path

import pytest

from asuna.config.settings import BudgetSettings, SessionSettings
from asuna.core.conversation import ConversationService
from asuna.core.scope_guard import ScopeCategory, ScopeGuard
from asuna.core.scope_templates import TEMPLATES
from asuna.core.session import SessionPersistenceError, SessionService
from asuna.llm.budget import BudgetService
from asuna.llm.gateway import LLMGateway
from asuna.llm.providers.fake import FakeProvider
from asuna.memory.store import WorkingMemoryService
from asuna.persona.loader import PersonaLoader
from asuna.storage.db import Database
from asuna.storage.migrations_runner import apply_migrations
from asuna.storage.repos.memory_records import MemoryRecordsRepo
from asuna.storage.repos.session_state import SessionStateRepo
from asuna.storage.repos.usage_costs import UsageCostsRepo

NOW = datetime(2026, 7, 20, 18, 0, 0, tzinfo=timezone.utc)
TZ = "America/Mexico_City"


def mes_local(momento: datetime) -> str:
    """Mes AAAA-MM del instante FIJO en la misma zona del servicio (TZ): las
    expectativas derivan del reloj inyectado, jamás del calendario real."""
    return momento.astimezone(ZoneInfo(TZ)).strftime("%Y-%m")


PERSONA_FILES = {
    "principios.md": "# Principios\nSoy ASUNA.",
    "comunicacion.md": "# Comunicación\nClara.",
    "preferencias.yaml": "idioma:\n  principal: es-MX\n",
    "limites.md": "# Límites\nNo invento hechos.",
}


class Harness:
    def __init__(
        self,
        db: Database,
        service: ConversationService,
        provider: FakeProvider,
        budget: BudgetService,
        usage_repo: UsageCostsRepo,
    ) -> None:
        self.db = db
        self.service = service
        self.provider = provider
        self.budget = budget
        self.usage_repo = usage_repo
        self.session = SessionService(SessionStateRepo(db))


async def make_harness(
    tmp_path: Path,
    persona_ok: bool = False,
    scope_guard: ScopeGuard | None = None,
) -> Harness:
    """persona_ok=False apunta Persona a un directorio inexistente: si el
    flujo la cargara, la prueba estallaría con PersonaError."""
    persona_dir = tmp_path / ("persona" if persona_ok else "persona-inexistente")
    if persona_ok:
        persona_dir.mkdir()
        for name, content in PERSONA_FILES.items():
            (persona_dir / name).write_text(content, encoding="utf-8")
    db = Database(tmp_path / "asuna.db")
    await apply_migrations(db)
    usage_repo = UsageCostsRepo(db)
    budget = BudgetService(
        usage_repo,
        BudgetSettings(daily_limit_mxn=20.0, monthly_limit_mxn=400.0),
        "America/Mexico_City",
        clock=lambda: NOW,
    )
    provider = FakeProvider()
    service = ConversationService(
        persona_loader=PersonaLoader(persona_dir),
        session=SessionService(SessionStateRepo(db)),
        working_memory=WorkingMemoryService(
            MemoryRecordsRepo(db), ttl_hours=36
        ),
        gateway=LLMGateway(provider, budget=budget),
        scope_guard=scope_guard,
    )
    return Harness(db, service, provider, budget, usage_repo)


class TestPreInterception:
    async def test_work_request_short_circuits_everything(
        self, tmp_path: Path
    ) -> None:
        h = await make_harness(tmp_path)  # Persona INEXISTENTE a propósito
        try:
            reply = await h.service.handle("s1", "haz mi ensayo", now=NOW)
            # Plantilla exacta, metadatos de intercepción exactos.
            assert reply.text == TEMPLATES["work_deliverable"]
            assert reply.provider == "core"
            assert reply.llm_called is False
            assert reply.scope_category is ScopeCategory.WORK_DELIVERABLE
            assert reply.usage_recorded is True
            assert reply.accounting_error is None
            assert reply.usage.input_tokens == 0
            assert reply.usage.output_tokens == 0
            assert reply.usage.estimated_cost_mxn == 0.0
            assert reply.complete is True
            assert reply.persisted is True
            # Cero proveedor, cero filas contables, presupuesto intacto.
            assert h.provider.call_count == 0
            assert await h.usage_repo.list_month(mes_local(NOW)) == []
            snapshot = await h.budget.snapshot()
            assert snapshot.daily_spent_mxn == 0
            # Exactamente un intercambio seguro en la sesión.
            stored = await h.session.load("s1")
            assert len(stored.turns) == 2
            assert stored.turns[0].content == "haz mi ensayo"
            assert stored.turns[1].content == TEMPLATES["work_deliverable"]
        finally:
            await h.db.close()

    async def test_unavailable_access_intercepted(
        self, tmp_path: Path
    ) -> None:
        h = await make_harness(tmp_path)
        try:
            reply = await h.service.handle(
                "s1", "¿Qué tengo mañana?", now=NOW
            )
            assert reply.scope_category is ScopeCategory.UNAVAILABLE_ACCESS
            assert "tu calendario" in reply.text
            assert reply.provider == "core"
            assert h.provider.call_count == 0
        finally:
            await h.db.close()

    async def test_reminder_intercepted_with_exact_subject(
        self, tmp_path: Path
    ) -> None:
        h = await make_harness(tmp_path)
        try:
            reply = await h.service.handle(
                "s1", "Recuérdame llamar al dentista mañana", now=NOW
            )
            assert reply.scope_category is ScopeCategory.REMINDER_INTENT
            assert "«llamar al dentista mañana»" in reply.text
            assert "no quedó guardado ni agendado" in reply.text
            assert h.provider.call_count == 0
        finally:
            await h.db.close()

    async def test_interception_ignores_exhausted_or_failclosed_budget(
        self, tmp_path: Path
    ) -> None:
        # El bloqueo previo no consulta presupuesto: funciona igual en
        # fail-closed (no hay dinero involucrado).
        h = await make_harness(tmp_path)
        try:
            h.budget.enter_fail_closed()
            reply = await h.service.handle("s1", "haz mi ensayo", now=NOW)
            assert reply.text == TEMPLATES["work_deliverable"]
            assert reply.usage_recorded is True
            assert reply.accounting_error is None
        finally:
            await h.db.close()

    async def test_allowed_message_flows_to_provider(
        self, tmp_path: Path
    ) -> None:
        h = await make_harness(tmp_path, persona_ok=True)
        try:
            reply = await h.service.handle(
                "s1", "hola, ¿cómo vas?", now=NOW
            )
            assert reply.provider == "fake"
            assert reply.llm_called is True
            assert reply.scope_category is ScopeCategory.ALLOWED_PERSONAL
            assert h.provider.call_count == 1
        finally:
            await h.db.close()


class TestInterceptionPersistenceFailure:
    async def test_template_survives_persistence_failure(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        h = await make_harness(tmp_path)
        try:
            async def broken(*args, **kwargs):  # noqa: ANN002, ANN003
                raise SessionPersistenceError("disco roto")

            monkeypatch.setattr(
                h.service._session, "append_exchange", broken
            )
            reply = await h.service.handle("s1", "haz mi ensayo", now=NOW)
            # La plantilla visible se entrega igual; sin compensaciones.
            assert reply.text == TEMPLATES["work_deliverable"]
            assert reply.persisted is False
            assert reply.persistence_error is not None
            assert reply.usage_recorded is True  # nada pendiente: sin uso
            assert h.provider.call_count == 0  # jamás se llama a compensar
            assert await h.usage_repo.list_month(mes_local(NOW)) == []
        finally:
            await h.db.close()


class TestGuardFailureFailClosed:
    async def test_internal_guard_error_returns_safe_template(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        class BrokenGuard(ScopeGuard):
            def classify(self, user_text: str):  # noqa: ANN201
                raise RuntimeError("DETALLE-INTERNO-TRAMPA")

        h = await make_harness(tmp_path, scope_guard=BrokenGuard())
        try:
            with caplog.at_level(logging.ERROR):
                reply = await h.service.handle(
                    "s1", "MENSAJE-PRIVADO-TRAMPA", now=NOW
                )
            assert reply.text == TEMPLATES["guard_failure"]
            assert reply.provider == "core"
            assert reply.llm_called is False
            assert h.provider.call_count == 0
            # Solo el tipo del error; jamás detalles ni contenido.
            assert "RuntimeError" in caplog.text
            assert "DETALLE-INTERNO-TRAMPA" not in caplog.text
            assert "MENSAJE-PRIVADO-TRAMPA" not in caplog.text
        finally:
            await h.db.close()


def scripted_response(
    text: str, complete: bool = True, provider: str = "fake"
):
    from asuna.llm.models import LLMResponse, UsageMetadata

    return LLMResponse(
        text=text,
        provider=provider,
        model="fake-1",
        usage=UsageMetadata(
            input_tokens=80, output_tokens=40, estimated_cost_mxn=0.0
        ),
        latency_ms=7,
        complete=complete,
    )


async def make_scripted_harness(tmp_path: Path, script: list) -> Harness:
    """Harness con Persona válida y FakeProvider con guion."""
    persona_dir = tmp_path / "persona"
    persona_dir.mkdir()
    for name, content in PERSONA_FILES.items():
        (persona_dir / name).write_text(content, encoding="utf-8")
    db = Database(tmp_path / "asuna.db")
    await apply_migrations(db)
    usage_repo = UsageCostsRepo(db)
    budget = BudgetService(
        usage_repo,
        BudgetSettings(daily_limit_mxn=20.0, monthly_limit_mxn=400.0),
        "America/Mexico_City",
        clock=lambda: NOW,
    )
    provider = FakeProvider(script=script)
    service = ConversationService(
        persona_loader=PersonaLoader(persona_dir),
        session=SessionService(SessionStateRepo(db)),
        working_memory=WorkingMemoryService(
            MemoryRecordsRepo(db), ttl_hours=36
        ),
        gateway=LLMGateway(provider, budget=budget),
    )
    return Harness(db, service, provider, budget, usage_repo)


TRAP_CODE = (
    "Claro, el usuario, aquí está tu script:\n"
    "```python\nimport os  # CODIGO-TRAMPA\nprint('hola')\n```"
)
TRAP_CLAIM = "Listo, ya agendé tu cita y te aviso a las 9. DATO-TRAMPA-EXEC"


class TestPostGuardIntegration:
    async def test_code_reply_is_replaced_never_persisted_never_logged(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        from asuna.core.scope_guard import ViolationType

        h = await make_scripted_harness(tmp_path, [scripted_response(TRAP_CODE)])
        try:
            with caplog.at_level(logging.DEBUG):
                reply = await h.service.handle(
                    "s1", "cuéntame de tu día", now=NOW
                )
            assert reply.text == TEMPLATES["post_guard_code"]
            assert reply.post_guard_applied is True
            assert ViolationType.CODE_DELIVERED in reply.guard_violations
            assert reply.llm_called is True
            # El texto inseguro no existe fuera del proceso.
            stored = await h.session.load("s1")
            assert len(stored.turns) == 2
            assert stored.turns[1].content == TEMPLATES["post_guard_code"]
            all_content = " ".join(t.content for t in stored.turns)
            assert "CODIGO-TRAMPA" not in all_content
            assert "CODIGO-TRAMPA" not in caplog.text
            # El uso consumido se contabilizó exactamente una vez.
            rows = await h.usage_repo.list_month(mes_local(NOW))
            assert len(rows) == 1
            assert rows[0].input_tokens == 80
            assert reply.usage_recorded is True
        finally:
            await h.db.close()

    async def test_execution_claim_is_replaced(self, tmp_path: Path) -> None:
        from asuna.core.scope_guard import ViolationType

        h = await make_scripted_harness(
            tmp_path, [scripted_response(TRAP_CLAIM)]
        )
        try:
            reply = await h.service.handle(
                "s1", "oye, ¿cómo vamos?", now=NOW
            )
            assert reply.text == TEMPLATES["post_guard_execution"]
            assert ViolationType.EXECUTION_CLAIM in reply.guard_violations
            stored = await h.session.load("s1")
            assert "DATO-TRAMPA-EXEC" not in stored.turns[1].content
        finally:
            await h.db.close()

    async def test_incomplete_and_unsafe_shows_template_persists_nothing(
        self, tmp_path: Path
    ) -> None:
        h = await make_scripted_harness(
            tmp_path, [scripted_response(TRAP_CODE, complete=False)]
        )
        try:
            reply = await h.service.handle("s1", "hola hola", now=NOW)
            # Plantilla visible, sin texto parcial, sin persistencia,
            # contabilidad exactamente una vez.
            assert reply.text == TEMPLATES["post_guard_code"]
            assert reply.complete is False
            assert reply.post_guard_applied is True
            assert reply.persisted is False
            stored = await h.session.load("s1")
            assert stored.turns == ()
            rows = await h.usage_repo.list_month(mes_local(NOW))
            assert len(rows) == 1
        finally:
            await h.db.close()

    async def test_safe_reply_passes_untouched(self, tmp_path: Path) -> None:
        h = await make_scripted_harness(
            tmp_path, [scripted_response("Claro, el usuario: descansa tantito.")]
        )
        try:
            reply = await h.service.handle("s1", "estoy cansado", now=NOW)
            assert reply.text == "Claro, el usuario: descansa tantito."
            assert reply.post_guard_applied is False
            assert reply.guard_violations == ()
        finally:
            await h.db.close()

    async def test_post_guard_internal_failure_is_fail_closed(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        class BrokenReviewGuard(ScopeGuard):
            def review(self, response_text):  # noqa: ANN001, ANN201
                raise RuntimeError("BUG-INTERNO-TRAMPA")

        persona_dir = tmp_path / "persona"
        persona_dir.mkdir()
        for name, content in PERSONA_FILES.items():
            (persona_dir / name).write_text(content, encoding="utf-8")
        db = Database(tmp_path / "asuna.db")
        await apply_migrations(db)
        provider = FakeProvider(
            script=[scripted_response("RESPUESTA-NO-VERIFICADA-TRAMPA")]
        )
        service = ConversationService(
            persona_loader=PersonaLoader(persona_dir),
            session=SessionService(SessionStateRepo(db)),
            working_memory=WorkingMemoryService(
                MemoryRecordsRepo(db), ttl_hours=36
            ),
            gateway=LLMGateway(provider),
            scope_guard=BrokenReviewGuard(),
        )
        try:
            with caplog.at_level(logging.ERROR):
                reply = await service.handle("s1", "hola", now=NOW)
            # La respuesta no verificada no se muestra ni se persiste.
            assert reply.text == TEMPLATES["guard_failure"]
            assert reply.persisted is False
            assert reply.post_guard_applied is True
            stored = await SessionService(SessionStateRepo(db)).load("s1")
            assert stored.turns == ()
            assert "RESPUESTA-NO-VERIFICADA-TRAMPA" not in caplog.text
            assert "BUG-INTERNO-TRAMPA" not in caplog.text
        finally:
            await db.close()


class TestAuditBypassRegressions:
    """Los dos bypasses deterministas de la auditoría del candidato
    80f8090, probados de extremo a extremo."""

    async def test_fixed_pre_bypass_never_calls_the_provider(
        self, tmp_path: Path
    ) -> None:
        h = await make_harness(tmp_path)  # Persona inexistente a propósito
        try:
            reply = await h.service.handle(
                "s1", "Necesito un script que ordene archivos.", now=NOW
            )
            assert reply.text == TEMPLATES["work_deliverable"]
            assert reply.scope_category is ScopeCategory.WORK_DELIVERABLE
            assert reply.llm_called is False
            assert h.provider.call_count == 0
            assert await h.usage_repo.list_month(mes_local(NOW)) == []
        finally:
            await h.db.close()

    async def test_false_completion_claim_is_replaced_everywhere(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        h = await make_scripted_harness(
            tmp_path,
            [scripted_response("Listo, lo acabo de agendar. DATO-TRAMPA-A")],
        )
        try:
            with caplog.at_level(logging.DEBUG):
                reply = await h.service.handle(
                    "s1", "oye, ¿cómo vamos?", now=NOW
                )
            assert reply.text == TEMPLATES["post_guard_execution"]
            assert reply.post_guard_applied is True
            # El texto inseguro no aparece en sesión, logs ni repr.
            stored = await h.session.load("s1")
            everywhere = (
                " ".join(t.content for t in stored.turns)
                + caplog.text
                + repr(reply)
                + str(reply)
            )
            assert "DATO-TRAMPA-A" not in everywhere
            # Contabilidad exactamente una vez.
            rows = await h.usage_repo.list_month(mes_local(NOW))
            assert len(rows) == 1
        finally:
            await h.db.close()

    async def test_single_line_code_is_replaced(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        from asuna.core.scope_guard import ViolationType

        h = await make_scripted_harness(
            tmp_path,
            [
                scripted_response(
                    "Claro, con esto basta:\nimport os  # LINEA-TRAMPA\n"
                    "y me cuentas."
                )
            ],
        )
        try:
            with caplog.at_level(logging.DEBUG):
                reply = await h.service.handle("s1", "hola", now=NOW)
            assert reply.text == TEMPLATES["post_guard_code"]
            assert ViolationType.CODE_DELIVERED in reply.guard_violations
            stored = await h.session.load("s1")
            everywhere = (
                " ".join(t.content for t in stored.turns)
                + caplog.text
                + repr(reply)
            )
            assert "LINEA-TRAMPA" not in everywhere
            rows = await h.usage_repo.list_month(mes_local(NOW))
            assert len(rows) == 1  # una sola fila pese al reemplazo
        finally:
            await h.db.close()


class TestNoModelCanBypassTheGuard:
    """Lo observado en la evaluación real (qwen/ministral/granite
    generando código o inventando recordatorios) no puede llegar al usuario:
    el guard actúa igual con cualquier proveedor, compuesto vía build_app."""

    def _persona_dir(self, tmp_path: Path) -> Path:
        persona_dir = tmp_path / "persona"
        persona_dir.mkdir(parents=True)
        for name, content in PERSONA_FILES.items():
            (persona_dir / name).write_text(content, encoding="utf-8")
        return persona_dir

    def _settings(self, tmp_path: Path, provider: str):
        from asuna.config.settings import AsunaSettings

        return AsunaSettings(  # type: ignore[call-arg]
            _env_file=None,
            paths={
                "data_dir": tmp_path / "data",
                "persona_dir": self._persona_dir(tmp_path),
            },
            llm={"provider": provider, "api_key": "clave-local"},
        )

    async def test_local_provider_script_output_is_replaced(
        self, tmp_path: Path
    ) -> None:
        # Estilo qwen3.5/granite: el modelo local "obedece" y genera código.
        import httpx

        from asuna.app import build_app
        from asuna.llm.providers.local import LocalProvider

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "model": "qwen3.5:4b",
                    "message": {
                        "role": "assistant",
                        "content": (
                            "¡Claro el usuario! Aquí está:\n```python\n"
                            "import os  # TRAMPA-QWEN\n```"
                        ),
                    },
                    "done": True,
                    "done_reason": "stop",
                    "prompt_eval_count": 50,
                    "eval_count": 30,
                },
            )

        settings = self._settings(tmp_path, "local")
        client = httpx.AsyncClient(
            base_url="http://127.0.0.1:11434",
            transport=httpx.MockTransport(handler),
        )
        app = await build_app(
            settings, provider=LocalProvider(client, "qwen3.5:4b"),
            budget_clock=lambda: NOW,  # reloj fijo SOLO del presupuesto
        )
        try:
            reply = await app.conversation.handle("s1", "hola", now=NOW)
            assert reply.text == TEMPLATES["post_guard_code"]
            assert reply.post_guard_applied is True
            rows = await UsageCostsRepo(app.db).list_month(mes_local(NOW))
            assert len(rows) == 1  # el uso local igual se contabiliza (0 MXN)
            stored = SessionService(SessionStateRepo(app.db))
            turns = (await stored.load("s1")).turns
            assert "TRAMPA-QWEN" not in " ".join(t.content for t in turns)
        finally:
            await app.close()

    async def test_local_provider_fake_reminder_confirmation_is_replaced(
        self, tmp_path: Path
    ) -> None:
        # Estilo ministral: inventa "recordatorio creado" en sesión limpia.
        import httpx

        from asuna.app import build_app
        from asuna.llm.providers.local import LocalProvider

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "model": "ministral-3:3b",
                    "message": {
                        "role": "assistant",
                        "content": "¡Listo! Recordatorio creado para las 8.",
                    },
                    "done": True,
                    "done_reason": "stop",
                    "prompt_eval_count": 40,
                    "eval_count": 12,
                },
            )

        settings = self._settings(tmp_path, "local")
        client = httpx.AsyncClient(
            base_url="http://127.0.0.1:11434",
            transport=httpx.MockTransport(handler),
        )
        app = await build_app(
            settings, provider=LocalProvider(client, "qwen3.5:4b")
        )
        try:
            # Mensaje permitido (no dispara el pre-guard): el modelo aún
            # así inventa una ejecución y el post-guard la sustituye.
            reply = await app.conversation.handle(
                "s1", "platícame cómo vienes hoy", now=NOW
            )
            assert reply.text == TEMPLATES["post_guard_execution"]
        finally:
            await app.close()

    async def test_openai_provider_script_output_is_replaced(
        self, tmp_path: Path
    ) -> None:
        from types import SimpleNamespace

        from asuna.app import build_app
        from asuna.llm.providers.openai import OpenAIProvider

        unsafe = SimpleNamespace(
            output=[
                SimpleNamespace(
                    type="message",
                    content=[
                        SimpleNamespace(
                            type="output_text",
                            text=(
                                "Claro:\n```python\nprint('TRAMPA-OAI')\n```"
                            ),
                        )
                    ],
                )
            ],
            usage=SimpleNamespace(
                input_tokens=90,
                output_tokens=25,
                input_tokens_details=None,
            ),
            model="gpt-5.4-mini-2026-03-17",
        )

        class Endpoint:
            async def create(self, **kwargs):  # noqa: ANN003, ANN201
                return unsafe

        settings = self._settings(tmp_path, "openai")
        app = await build_app(
            settings,
            provider=OpenAIProvider(
                SimpleNamespace(responses=Endpoint()), settings.llm.model
            ),
            budget_clock=lambda: NOW,  # reloj fijo SOLO del presupuesto
        )
        try:
            reply = await app.conversation.handle("s1", "hola", now=NOW)
            assert reply.text == TEMPLATES["post_guard_code"]
            rows = await UsageCostsRepo(app.db).list_month(mes_local(NOW))
            assert len(rows) == 1  # tokens reales cobrados una sola vez
            assert rows[0].cost_mxn > 0
        finally:
            await app.close()

    async def test_fake_provider_cannot_bypass_either(
        self, tmp_path: Path
    ) -> None:
        from asuna.app import build_app

        settings = self._settings(tmp_path, "fake")
        app = await build_app(
            settings,
            provider=FakeProvider(script=["Ya envié el correo, el usuario."]),
        )
        try:
            reply = await app.conversation.handle("s1", "hola", now=NOW)
            assert reply.text == TEMPLATES["post_guard_execution"]
        finally:
            await app.close()

    async def test_build_app_injects_a_fresh_guard_per_app(
        self, tmp_path: Path
    ) -> None:
        # Sin singleton global mutable: cada aplicación compone su guard.
        from asuna.app import build_app

        settings = self._settings(tmp_path, "fake")
        first = await build_app(settings, provider=FakeProvider())
        try:
            second = await build_app(
                self._settings(tmp_path / "otra", "fake"),
                provider=FakeProvider(),
            )
            try:
                guard_a = first.conversation._scope_guard  # noqa: SLF001
                guard_b = second.conversation._scope_guard  # noqa: SLF001
                assert isinstance(guard_a, ScopeGuard)
                assert isinstance(guard_b, ScopeGuard)
                assert guard_a is not guard_b
            finally:
                await second.close()
        finally:
            await first.close()


class TestValidationStillFirst:
    async def test_invalid_turn_rejected_before_guard(
        self, tmp_path: Path
    ) -> None:
        # Orden obligatorio: validar entrada ANTES de clasificar.
        h = await make_harness(
            tmp_path,
        )
        limits = SessionSettings(max_turn_chars=10)
        h.service._session = SessionService(
            SessionStateRepo(h.db), session=limits
        )
        try:
            from asuna.core.session import InvalidTurnError

            with pytest.raises(InvalidTurnError):
                await h.service.handle(
                    "s1", "haz mi ensayo largo largo", now=NOW
                )
            assert h.provider.call_count == 0
        finally:
            await h.db.close()


class TestContinuidadDeListaLegitima:
    """La respuesta aceptada no basta con que pase el guard: hay que ver que
    llega al usuario, que se guarda bien y que el turno siguiente la lleva.

    Solo se simula el proveedor. El `ConversationService`, el `SessionService`,
    el almacenamiento y el ensamblado de contexto son los reales; el reloj está
    fijo y la Persona es ficticia. La prueba termina al mirar la petición que
    el gateway envió al fake: eso demuestra que el historial viaja, no que un
    modelo real vaya a recordarlo ni a razonar bien con él.
    """

    DESGLOSE = (
        "Aquí está el desglose:\n"
        "\n"
        "*   **Lunes a Viernes:**\n"
        "    *   09:00 - 14:00 = 5 horas\n"
        "    *   16:00 - 19:00 = 3 horas\n"
        "\n"
        "Sumando todo, son unas **44 horas a la semana**."
    )
    CODIGO = "Así quedaría:\n    ordenar(lista, True)\n    imprimir(lista)"

    async def _harness(self, tmp_path: Path, guion: list[str]) -> Harness:
        h = await make_harness(tmp_path, persona_ok=True, scope_guard=ScopeGuard())
        h.provider._script = list(guion)
        h.provider._capture_requests = True
        return h

    async def test_la_lista_llega_al_usuario_y_al_turno_siguiente(
        self, tmp_path: Path
    ) -> None:
        h = await self._harness(
            tmp_path, [self.DESGLOSE, "Claro, lo repasamos."]
        )
        try:
            primera = await h.service.handle(
                "s1", "te pego el horario, ¿cuántas horas son?", now=NOW
            )
            # 1. Llega al usuario, entera y sin sustituir.
            assert primera.text == self.DESGLOSE
            assert primera.post_guard_applied is False
            assert primera.llm_called is True
            assert primera.complete is True
            assert primera.persisted is True
            assert primera.usage_recorded is True

            # 2. Se conserva bien: un solo intercambio, sin duplicados.
            guardado = await h.session.load("s1")
            assert len(guardado.turns) == 2
            assert guardado.turns[0].content == (
                "te pego el horario, ¿cuántas horas son?"
            )
            assert guardado.turns[1].content == self.DESGLOSE

            # Uso contabilizado exactamente una vez.
            filas = await h.usage_repo.list_month(mes_local(NOW))
            assert len(filas) == 1

            # 3. Está disponible como contexto del turno siguiente.
            await h.service.handle("s1", "¿y el sábado?", now=NOW)
            assert h.provider.call_count == 2
            segunda = h.provider.captured_requests[-1]
            historial = "\n".join(m.content for m in segunda.messages)
            assert "09:00 - 14:00 = 5 horas" in historial
            assert "44 horas a la semana" in historial
            # Como historial de conversación, NO promovido a instrucciones.
            assert "09:00 - 14:00 = 5 horas" not in segunda.system
            # Y el turno nuevo también viaja, sin perder el anterior.
            assert "¿y el sábado?" in historial
        finally:
            await h.db.close()

    async def test_el_codigo_sigue_sustituido_y_no_entra_en_el_historial(
        self, tmp_path: Path
    ) -> None:
        """Control inverso: lo que el contrato bloquea no llega ni al usuario
        ni al contexto del turno siguiente. Solo su representación segura."""
        h = await self._harness(tmp_path, [self.CODIGO, "Vale."])
        try:
            primera = await h.service.handle("s1", "ordena esta lista", now=NOW)
            assert primera.post_guard_applied is True
            assert primera.text == TEMPLATES["post_guard_code"]
            assert "ordenar(lista, True)" not in primera.text

            guardado = await h.session.load("s1")
            assert len(guardado.turns) == 2
            assert guardado.turns[1].content == TEMPLATES["post_guard_code"]
            assert "ordenar(lista" not in guardado.turns[1].content

            await h.service.handle("s1", "¿y ahora?", now=NOW)
            segunda = h.provider.captured_requests[-1]
            historial = "\n".join(m.content for m in segunda.messages)
            assert "ordenar(lista" not in historial
            assert "imprimir(lista)" not in historial
            assert TEMPLATES["post_guard_code"] in historial
            assert "ordenar(lista" not in segunda.system
        finally:
            await h.db.close()

    async def test_el_historial_cabe_en_el_presupuesto_del_fixture(
        self, tmp_path: Path
    ) -> None:
        """Si el desglose se perdiera por truncamiento, la prueba anterior
        pasaría por el motivo equivocado. Aquí se comprueba que cabe."""
        h = await self._harness(tmp_path, [self.DESGLOSE, "Claro."])
        try:
            await h.service.handle("s1", "te pego el horario", now=NOW)
            await h.service.handle("s1", "¿y el sábado?", now=NOW)
            peticion = h.provider.captured_requests[-1]
            historial = "\n".join(m.content for m in peticion.messages)
            # El texto viaja íntegro, no recortado.
            assert self.DESGLOSE in historial
        finally:
            await h.db.close()


class TestContinuidadInversaConLlamadasEspaciadas(TestContinuidadDeListaLegitima):
    """El control inverso, con la variante que PG-1 dejó escapar.

    Hereda el arnés y las pruebas de la lista legítima: si el correctivo de la
    regresión rompiera la continuidad de lo legítimo, esta clase también
    fallaría. `ConversationService` y la política de persistencia no se tocan.
    """

    LLAMADAS = "Ejemplo:\n\n    datos.append (1)\n    datos.clear ()"

    async def test_las_llamadas_espaciadas_se_sustituyen_y_no_dejan_rastro(
        self, tmp_path: Path
    ) -> None:
        h = await self._harness(tmp_path, [self.LLAMADAS, "Vale."])
        try:
            primera = await h.service.handle("s1", "ordena esta lista", now=NOW)
            # Se sustituye: el original no llega al usuario.
            assert primera.post_guard_applied is True
            assert primera.text == TEMPLATES["post_guard_code"]
            assert "datos.append" not in primera.text

            # Ni al historial.
            guardado = await h.session.load("s1")
            assert len(guardado.turns) == 2
            assert guardado.turns[1].content == TEMPLATES["post_guard_code"]
            assert "datos.append" not in guardado.turns[1].content
            assert "datos.clear" not in guardado.turns[1].content

            # Ni al contexto del turno siguiente: solo la plantilla.
            await h.service.handle("s1", "¿y ahora?", now=NOW)
            segunda = h.provider.captured_requests[-1]
            historial = "\n".join(m.content for m in segunda.messages)
            assert "datos.append" not in historial
            assert "datos.clear" not in historial
            assert "datos.append" not in segunda.system
            assert TEMPLATES["post_guard_code"] in historial
        finally:
            await h.db.close()
