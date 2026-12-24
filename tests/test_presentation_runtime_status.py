"""C9.2 — Puerto runtime tipado, StatusDTO extendido y BUDGET_CHANGED real.

- La fachada TRANSPORTA vigilancia/backend del puerto; jamás los infiere.
- Fuente muda o rota → «desconocido» (fail-closed), nunca optimista.
- Composición CERRADA de avisos + StatusCompleteness (parcial explícito).
- Repr/str de StatusDTO/BudgetDTO sin cifras de gasto.
- `send_message` emite BUDGET_CHANGED exactamente una vez si llm_called=True.
"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest

from asuna.core.conversation import ConversationReply
from asuna.core.reminders.models import DeliveryOutcome
from asuna.core.scope_guard import ScopeCategory
from asuna.interfaces.presentation.dtos import BudgetDTO, StatusDTO
from asuna.interfaces.presentation.events import EventKind
from asuna.interfaces.presentation.facade import PresentationFacade
from asuna.interfaces.presentation.runtime import (
    AvisosBackend,
    AvisosEstado,
    StatusCompleteness,
    VigilanciaEstado,
)
from asuna.llm.budget import BudgetExceededError, BudgetSnapshot, BudgetStatus
from asuna.llm.models import UsageMetadata

NOW = datetime(2026, 7, 22, 18, 0, 0, tzinfo=timezone.utc)


class Clock:
    def __init__(self, moment: datetime) -> None:
        self.moment = moment

    def __call__(self) -> datetime:
        return self.moment


class FakeBudget:
    def __init__(self, status: BudgetStatus = BudgetStatus.ALLOWED) -> None:
        self.status = status
        self.raises: Exception | None = None

    def take_warning(self) -> bool:
        return False

    async def snapshot(self, now):  # noqa: ANN001
        if self.raises is not None:
            raise self.raises
        return BudgetSnapshot(
            day="2026-07-22", month="2026-07",
            daily_spent_mxn=Decimal("4.20"),
            monthly_spent_mxn=Decimal("58.70"),
            daily_limit_mxn=Decimal("30.00"),
            monthly_limit_mxn=Decimal("300.00"),
            status=self.status,
        )


class FakeRuntime:
    """Fuente tipada EXPLÍCITA (jamás inferida)."""

    def __init__(
        self,
        vigilancia: VigilanciaEstado = VigilanciaEstado.ACTIVA,
        backend: AvisosBackend = AvisosBackend.CONFIGURADO,
    ) -> None:
        self._vigilancia = vigilancia
        self._backend = backend
        self.raises: Exception | None = None

    def vigilancia_estado(self) -> VigilanciaEstado:
        if self.raises is not None:
            raise self.raises
        return self._vigilancia

    def avisos_backend(self) -> AvisosBackend:
        if self.raises is not None:
            raise self.raises
        return self._backend


class FakeReminderService:
    def __init__(
        self, outcome: DeliveryOutcome = DeliveryOutcome.SIN_EVENTOS
    ) -> None:
        self.outcome = outcome
        self.raises: Exception | None = None

    async def delivery_outcome(self) -> DeliveryOutcome:
        if self.raises is not None:
            raise self.raises
        return self.outcome

    async def pending_ref(self, session_id: str):  # noqa: ANN001, ANN201
        return None


def facade_for(
    *,
    runtime=None,  # noqa: ANN001
    reminder=None,  # noqa: ANN001
    budget: FakeBudget | None = None,
    conversation=None,  # noqa: ANN001
) -> PresentationFacade:
    return PresentationFacade(
        provider_name="openai", conversation=conversation, session=None,
        budget=budget if budget is not None else FakeBudget(),
        reminder_service=reminder, timezone_name="America/Mexico_City",
        clock=Clock(NOW), runtime_source=runtime,
    )


class TestRuntimeTransport:
    async def test_fuente_muda_desconocidos_completo(self) -> None:
        status = await facade_for(runtime=None).get_status()
        assert status.vigilancia is VigilanciaEstado.DESCONOCIDA
        assert status.avisos is AvisosEstado.DESCONOCIDOS
        assert status.completitud is StatusCompleteness.COMPLETO

    async def test_vigilancia_transportada(self) -> None:
        for valor in VigilanciaEstado:
            f = facade_for(
                runtime=FakeRuntime(vigilancia=valor),
                reminder=FakeReminderService(),
            )
            assert (await f.get_status()).vigilancia is valor

    async def test_fuente_rota_fail_closed(self, caplog) -> None:  # noqa: ANN001
        rt = FakeRuntime()
        rt.raises = RuntimeError("TRAMPA-runtime-privada")
        status = await facade_for(
            runtime=rt, reminder=FakeReminderService()
        ).get_status()
        assert status.vigilancia is VigilanciaEstado.DESCONOCIDA
        assert status.avisos is AvisosEstado.DESCONOCIDOS
        assert "TRAMPA-runtime-privada" not in caplog.text


class TestAvisosComposition:
    async def test_backend_desconocido_completo(self) -> None:
        f = facade_for(
            runtime=FakeRuntime(backend=AvisosBackend.DESCONOCIDO),
            reminder=FakeReminderService(DeliveryOutcome.NO_ACEPTADO),
        )
        status = await f.get_status()
        # Sin backend demostrado, la evidencia NO se consulta ni se afirma.
        assert status.avisos is AvisosEstado.DESCONOCIDOS
        assert status.completitud is StatusCompleteness.COMPLETO

    async def test_configurado_sin_eventos_preparados(self) -> None:
        f = facade_for(
            runtime=FakeRuntime(),
            reminder=FakeReminderService(DeliveryOutcome.SIN_EVENTOS),
        )
        status = await f.get_status()
        assert status.avisos is AvisosEstado.PREPARADOS
        assert status.completitud is StatusCompleteness.COMPLETO

    async def test_configurado_aceptado_preparados(self) -> None:
        f = facade_for(
            runtime=FakeRuntime(),
            reminder=FakeReminderService(DeliveryOutcome.ACEPTADO),
        )
        assert (await f.get_status()).avisos is AvisosEstado.PREPARADOS

    async def test_configurado_no_aceptado(self) -> None:
        f = facade_for(
            runtime=FakeRuntime(),
            reminder=FakeReminderService(DeliveryOutcome.NO_ACEPTADO),
        )
        status = await f.get_status()
        assert status.avisos is AvisosEstado.ULTIMO_INTENTO_NO_ACEPTADO
        assert status.completitud is StatusCompleteness.COMPLETO

    async def test_consulta_fallida_parcial(self, caplog) -> None:  # noqa: ANN001
        svc = FakeReminderService()
        svc.raises = RuntimeError("TRAMPA-sql-privada")
        f = facade_for(runtime=FakeRuntime(), reminder=svc)
        status = await f.get_status()
        assert status.avisos is AvisosEstado.DESCONOCIDOS
        assert status.completitud is StatusCompleteness.PARCIAL
        assert "TRAMPA-sql-privada" not in caplog.text

    async def test_servicio_ausente_con_backend_parcial(self) -> None:
        f = facade_for(runtime=FakeRuntime(), reminder=None)
        status = await f.get_status()
        assert status.avisos is AvisosEstado.DESCONOCIDOS
        assert status.completitud is StatusCompleteness.PARCIAL

    async def test_presupuesto_atomico_no_parcial(self) -> None:
        budget = FakeBudget()
        budget.raises = RuntimeError("presupuesto roto")
        f = facade_for(
            runtime=FakeRuntime(), reminder=FakeReminderService(),
            budget=budget,
        )
        with pytest.raises(RuntimeError):
            await f.get_status()  # falla ENTERO; jamás DTO parcial


class TestStatusDtoFields:
    async def test_zona_y_consultado(self) -> None:
        status = await facade_for(runtime=FakeRuntime(),
                                  reminder=FakeReminderService()).get_status()
        assert status.zona_horaria == "America/Mexico_City"
        assert status.consultado_iso == NOW.isoformat()
        assert status.runtime_local == "no_disponible"  # deprecado, intacto

    async def test_reprs_sin_cifras(self) -> None:
        status = await facade_for(runtime=FakeRuntime(),
                                  reminder=FakeReminderService()).get_status()
        for texto in (repr(status), str(status),
                      repr(status.presupuesto), str(status.presupuesto)):
            assert "4.20" not in texto
            assert "58.70" not in texto
            assert "30.00" not in texto
            assert "300.00" not in texto
        assert "permitido" in repr(status.presupuesto)
        assert "vigilancia" in repr(status)

    def test_defaults_compatibles(self) -> None:
        # Consumidores previos construyen StatusDTO sin los campos nuevos.
        dto = StatusDTO(
            proveedor={"proveedor": "nube", "disponibilidad": "desconocida"},
            presupuesto=BudgetDTO(
                estado="permitido", dia="d", mes="m",
                gastado_dia_mxn="0", limite_dia_mxn="1",
                gastado_mes_mxn="0", limite_mes_mxn="1",
            ),
            cifrado_protegido=False, runtime_local="no_disponible",
        )
        assert dto.vigilancia is VigilanciaEstado.DESCONOCIDA
        assert dto.avisos is AvisosEstado.DESCONOCIDOS
        assert dto.completitud is StatusCompleteness.COMPLETO


def _reply(llm_called: bool) -> ConversationReply:
    # Usar el contrato real conserva sus campos opcionales (p. ej. gesto) sin
    # fabricar un doble que se desactualice al ampliarlo. Aserciones intactas.
    return ConversationReply(
        session_id="s1", text="ok", provider="openai", complete=True, persisted=True,
        usage=UsageMetadata(), latency_ms=0,
        scope_category=ScopeCategory.ALLOWED_PERSONAL, llm_called=llm_called,
    )


class _FakeConversation:
    def __init__(self, llm_called: bool = True,
                 raises: Exception | None = None) -> None:
        self._llm_called = llm_called
        self._raises = raises

    async def handle(self, session_id, text, now):  # noqa: ANN001, ANN201
        if self._raises is not None:
            raise self._raises
        return _reply(self._llm_called)


class TestBudgetChangedReal:
    async def _emissions(self, conversation) -> int:  # noqa: ANN001
        f = facade_for(
            runtime=FakeRuntime(), reminder=FakeReminderService(),
            conversation=conversation,
        )
        count = 0

        def on_budget(_payload) -> None:  # noqa: ANN001
            nonlocal count
            count += 1

        f.events.subscribe(EventKind.BUDGET_CHANGED, on_budget)
        await f.send_message("s1", "hola")
        return count

    async def test_llm_called_emite_una_vez(self) -> None:
        assert await self._emissions(_FakeConversation(llm_called=True)) == 1

    async def test_intercepcion_nucleo_no_emite(self) -> None:
        assert await self._emissions(_FakeConversation(llm_called=False)) == 0

    async def test_bloqueo_previo_no_emite(self) -> None:
        conv = _FakeConversation(raises=BudgetExceededError("bloqueado"))
        assert await self._emissions(conv) == 0


class TestBudgetChangedRespuestaInvalida:
    """Microcommit 3 de auditoría C9 (E): una respuesta inválida que YA
    consumió y contabilizó tokens emite BUDGET_CHANGED exactamente una vez."""

    async def _emissions_for(self, exc: Exception) -> int:
        class _Conv:
            async def handle(self, session_id, text, now):  # noqa: ANN001, ANN201
                raise exc

        f = facade_for(
            runtime=FakeRuntime(), reminder=FakeReminderService(),
            conversation=_Conv(),
        )
        count = 0

        def on_budget(_payload) -> None:  # noqa: ANN001
            nonlocal count
            count += 1

        f.events.subscribe(EventKind.BUDGET_CHANGED, on_budget)
        reply = await f.send_message("s1", "hola")
        # Respuesta segura existente conservada.
        assert reply.texto == (
            "No pude completar el intercambio; inténtalo de nuevo."
        )
        # Disponibilidad histórica: no_disponible.
        assert (await f.get_status()).proveedor.disponibilidad == (
            "no_disponible"
        )
        return count

    async def test_con_usage_contabilizado_emite_una_vez(self) -> None:
        from asuna.llm.models import UsageMetadata
        from asuna.llm.providers.base import LLMInvalidResponseError

        exc = LLMInvalidResponseError(
            "estructura inesperada", usage=UsageMetadata(), model="m"
        )
        assert await self._emissions_for(exc) == 1

    async def test_sin_usage_no_emite(self) -> None:
        from asuna.llm.providers.base import LLMInvalidResponseError

        exc = LLMInvalidResponseError("estructura inesperada")
        assert await self._emissions_for(exc) == 0

    async def test_provider_error_generico_no_emite(self) -> None:
        from asuna.llm.providers.base import LLMProviderError

        assert await self._emissions_for(LLMProviderError("x")) == 0
