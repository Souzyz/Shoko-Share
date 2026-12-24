"""Freno de gastos: UN tope para el modelo y la voz, que corta solo, avisa
antes y explica por qué. Todo con cifras simuladas: cero red y cero pesos."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import httpx
import openai as openai_sdk
import pytest

from asuna.config.settings import AsunaSettings, BudgetSettings
from asuna.config.voice import VoiceSettings
from asuna.core import limit_notices
from asuna.core.conversation import ConversationReply
from asuna.interfaces.cli.spending import spending_lines
from asuna.interfaces.presentation.events import EventKind
from asuna.interfaces.presentation.facade import PresentationFacade
from asuna.llm.budget import (
    BudgetExceededError,
    BudgetService,
    BudgetStatus,
    BudgetUnavailableError,
)
from asuna.llm.gateway import LLMGateway
from asuna.llm.models import ChatMessage, LLMRequest, LLMResponse, UsageMetadata
from asuna.llm.pricing import CostCalculator
from asuna.llm.providers.base import (
    LLMConnectionError,
    LLMProvider,
    LLMProviderError,
    LLMRateLimitError,
    LLMSpendLimitError,
    LLMTimeoutError,
)
from asuna.llm.providers.openai import OpenAIProvider
from asuna.storage.db import Database
from asuna.storage.migrations_runner import apply_migrations
from asuna.storage.repos.usage_costs import UsageCostsRepo
from asuna.voice.fish import FishSpeech, VoiceError
from asuna.voice.usage import VoiceCharge

TZ = "America/Mexico_City"
NOW = datetime(2027, 1, 15, 18, 0, tzinfo=UTC)
HELLO = (ChatMessage(role="user", content="hola"),)
OPUS = "claude-opus-5-6"
PRICING = AsunaSettings(_env_file=None).pricing  # type: ignore[call-arg]


class Clock:
    def __init__(self, now: datetime = NOW) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


class Provider(LLMProvider):
    """Contesta con un uso fijo o con lo que diga `behave`."""

    name = "claude"
    supports_tools = False

    def __init__(self, usage: UsageMetadata | None = None, behave=None) -> None:
        self.usage = usage or UsageMetadata(input_tokens=4000, output_tokens=300)
        self.behave = behave
        self.calls = 0

    async def complete(self, request: LLMRequest) -> LLMResponse:
        return await self.complete_stream(request, lambda _: None)

    async def complete_stream(self, request: LLMRequest, on_text) -> LLMResponse:
        self.calls += 1
        if self.behave is not None:
            await self.behave(on_text)
        return LLMResponse(text="ok", provider=self.name, model=OPUS, usage=self.usage)


@pytest.fixture
async def repo(tmp_path: Path) -> AsyncIterator[UsageCostsRepo]:
    db = Database(tmp_path / "asuna.db")
    await apply_migrations(db)
    yield UsageCostsRepo(db)
    await db.close()


def service(repo: UsageCostsRepo, clock=None, **limits: float) -> BudgetService:
    return BudgetService(
        repo, BudgetSettings(**(limits or {"monthly_limit_mxn": 2000.0})), TZ,
        clock=clock or Clock())


def gateway(provider: LLMProvider, budget: BudgetService, **extra) -> LLMGateway:
    return LLMGateway(
        provider, budget=budget, cost_calculator=CostCalculator(PRICING, OPUS), **extra)


async def spend(budget: BudgetService, cost: float) -> None:
    await budget.record_usage(UsageMetadata(estimated_cost_mxn=cost), "claude", OPUS)


# --- Una sola cifra ---------------------------------------------------------------
def test_cambiar_el_mes_basta():
    assert BudgetSettings(monthly_limit_mxn=2000.0).daily_limit_mxn == 200.0
    assert BudgetSettings(monthly_limit_mxn=2000.0, daily_limit_mxn=90.0).daily_limit_mxn == 90.0


def test_el_tope_del_mes_se_pone_por_entorno(monkeypatch):
    monkeypatch.setenv("ASUNA_BUDGET__MONTHLY_LIMIT_MXN", "2000")
    budget = AsunaSettings(_env_file=None).budget  # type: ignore[call-arg]
    assert (budget.monthly_limit_mxn, budget.daily_limit_mxn) == (2000.0, 200.0)


# --- Tarifas ----------------------------------------------------------------------
def test_tarifa_de_claude_con_cache():
    usage = CostCalculator(PRICING, OPUS).cost_for(UsageMetadata(
        input_tokens=1_000_000, cached_input_tokens=600_000,
        cache_write_input_tokens=100_000, output_tokens=50_000), OPUS)
    # 300 mil a 4 USD, 600 mil a 0.20, 100 mil a 5 y 50 mil de salida a 20: 2.82 USD.
    assert usage.estimated_cost_mxn == pytest.approx(2.82 * 20)


def test_reporte_de_cache_imposible_se_cobra_con_la_tarifa_mas_cara():
    usage = CostCalculator(PRICING, OPUS).cost_for(UsageMetadata(
        input_tokens=1_000_000, cached_input_tokens=900_000,
        cache_write_input_tokens=200_000), OPUS)
    assert usage.estimated_cost_mxn == pytest.approx(5 * 20)


def test_las_voces_que_se_pueden_elegir_tienen_tarifa():
    models = VoiceSettings.model_fields["fish_model"].annotation.__args__
    assert set(models) <= set(PRICING.voice_usd_per_million_bytes)


# --- Un mes completo --------------------------------------------------------------
async def test_un_mes_simulado_nunca_pasa_del_tope(repo):
    """Uso exagerado con Opus y voz, todo enero: se detiene al llegar a los
    2,000 pesos, no pasa ni un peso de voz y el 1 de febrero vuelve sola."""
    clock = Clock(datetime(2027, 1, 1, 14, 0, tzinfo=UTC))
    budget = service(repo, clock)
    provider = Provider(UsageMetadata(input_tokens=20_000, output_tokens=1_000))
    brain = gateway(provider, budget)
    voice = VoiceCharge(budget.charge, PRICING, "s2.1-pro")
    refused: set[str] = set()
    warnings = 0
    while clock.now.month == 1:
        try:
            await brain.complete(system="p", messages=HELLO)
            warnings += budget.take_warning()
            await voice(1500)
        except BudgetExceededError as error:
            refused.add(error.period)
        except VoiceError as error:
            assert error.code == "spend_limit"
        clock.now += timedelta(minutes=10)

    clock.now = datetime(2027, 1, 31, 18, 0, tzinfo=UTC)
    end = await budget.snapshot()
    one_call = Decimal("2.0")  # 0.08 USD de entrada y 0.02 de salida
    assert end.status is BudgetStatus.BLOCKED
    assert Decimal("1990") < end.monthly_spent_mxn < 2000 + one_call
    assert refused == {"dia", "mes"}
    assert warnings == 1

    calls = provider.calls
    with pytest.raises(BudgetExceededError):
        await brain.complete(system="p", messages=HELLO)
    with pytest.raises(VoiceError, match="spend_limit"):
        await voice(100)
    assert provider.calls == calls

    clock.now = datetime(2027, 2, 1, 14, 0, tzinfo=UTC)
    await brain.complete(system="p", messages=HELLO)
    await voice(100)


# --- La voz entra en el mismo tope ------------------------------------------------
async def test_dos_frases_a_la_vez_no_gastan_el_ultimo_peso_dos_veces(repo):
    budget = service(repo, monthly_limit_mxn=100.0, daily_limit_mxn=100.0)
    await spend(budget, 99.0)
    results = await asyncio.gather(
        *(budget.charge(Decimal("0.6"), "fish-audio") for _ in range(5)),
        return_exceptions=True)
    assert sum(r is None for r in results) == 1
    assert all(isinstance(r, BudgetExceededError) for r in results if r is not None)
    assert (await budget.snapshot()).monthly_spent_mxn == Decimal("99.6")


async def test_la_voz_no_espera_a_que_el_modelo_termine(repo):
    budget = service(repo)
    async with budget.exclusive():
        await asyncio.wait_for(budget.charge(Decimal("0.1"), "fish-audio"), timeout=5)


async def test_sin_dinero_la_frase_no_sale_hacia_fish(repo):
    sent = []

    def handle(request):
        sent.append(request)
        return httpx.Response(200, headers={"content-type": "audio/pcm"}, content=b"\0" * 480)

    budget = service(repo, monthly_limit_mxn=1.0, daily_limit_mxn=1.0)
    speech = FishSpeech(
        VoiceSettings(fish_api_key="fake", fish_voice_id="voice"),
        transport=httpx.MockTransport(handle),
        charge=VoiceCharge(budget.charge, PRICING, "s2.1-pro"))
    text = "a" * 2000  # 2,000 bytes a 15 USD por millón: 0.60 MXN
    assert [chunk async for chunk in speech.stream(text)]
    with pytest.raises(VoiceError, match="spend_limit"):
        _ = [chunk async for chunk in speech.stream(text)]
    await speech.aclose()
    assert len(sent) == 1
    assert await budget.spent_by_provider() == {"fish-audio": Decimal("0.6")}


async def test_si_no_se_puede_apuntar_la_voz_no_gasta(repo, monkeypatch):
    async def broken(*_):
        raise OSError("disco lleno")

    budget = service(repo)
    monkeypatch.setattr(repo, "add_within", broken)
    with pytest.raises(BudgetUnavailableError):
        await budget.charge(Decimal("0.1"), "fish-audio")
    with pytest.raises(VoiceError, match="budget_unavailable"):
        await VoiceCharge(budget.charge, PRICING, "s1")(100)
    monkeypatch.undo()
    await budget.charge(Decimal("0.1"), "fish-audio")  # nada quedó bloqueado


# --- Llamadas cortadas a medias ----------------------------------------------------
async def _rows(repo: UsageCostsRepo):
    return await repo.list_month("2027-01")


async def test_una_llamada_que_no_contesto_a_tiempo_se_apunta(repo):
    async def hang(_):
        await asyncio.sleep(60)

    with pytest.raises(LLMTimeoutError):
        await gateway(Provider(behave=hang), service(repo)).complete(
            system="p", messages=HELLO, max_tokens=1000, timeout_s=0.05)
    (row,) = await _rows(repo)
    assert (row.model, row.output_tokens) == (OPUS, 1000)
    assert row.cost_mxn > 1000 * 20 / 1e6 * 20  # toda la salida permitida y la entrada


async def test_si_la_interrumpen_se_apunta_y_se_libera_el_turno(repo):
    writing = asyncio.Event()

    async def write_forever(on_text):
        on_text("Había una vez")
        writing.set()
        await asyncio.sleep(60)

    budget = service(repo)
    call = asyncio.create_task(gateway(Provider(behave=write_forever), budget).complete(
        system="p", messages=HELLO, on_text=lambda _: None))
    await writing.wait()
    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call
    assert len(await _rows(repo)) == 1
    await gateway(Provider(), budget).complete(system="p", messages=HELLO)


async def test_red_caida_solo_cuenta_si_ya_estaba_contestando(repo):
    async def never_left(_):
        raise LLMConnectionError("sin red")

    async def cut(on_text):
        on_text("Había una")
        raise LLMProviderError("se cayó")

    budget = service(repo)
    for behave, rows in ((never_left, 0), (cut, 1)):
        with pytest.raises(LLMProviderError):
            await gateway(Provider(behave=behave), budget).complete(
                system="p", messages=HELLO, on_text=lambda _: None)
        assert len(await _rows(repo)) == rows


# --- Avisar antes y explicar después -------------------------------------------------
async def test_avisa_una_vez_al_cruzar_y_no_repite_al_reiniciar(repo):
    budget = service(repo, monthly_limit_mxn=100.0, daily_limit_mxn=100.0)
    await budget.preflight()
    await spend(budget, 79.0)
    await budget.preflight()
    assert not budget.take_warning()
    await budget.charge(Decimal("1"), "fish-audio")
    assert budget.take_warning()
    await budget.preflight()
    assert not budget.take_warning()

    restarted = service(repo, monthly_limit_mxn=100.0, daily_limit_mxn=100.0)
    await restarted.preflight()
    assert not restarted.take_warning()


async def test_en_el_tope_se_explica_no_se_avisa_que_esta_cerca(repo):
    budget = service(repo, monthly_limit_mxn=100.0, daily_limit_mxn=100.0)
    await budget.preflight()
    await spend(budget, 100.0)
    with pytest.raises(BudgetExceededError):
        await budget.preflight()
    assert not budget.take_warning()


@pytest.mark.parametrize(("daily", "monthly", "notice"), [
    (10.0, 100.0, limit_notices.DAY_SPENT),
    (100.0, 10.0, limit_notices.MONTH_SPENT),
    (10.0, 10.0, limit_notices.MONTH_SPENT),
])
async def test_dice_cual_tope_se_alcanzo(repo, daily, monthly, notice):
    budget = service(repo, daily_limit_mxn=daily, monthly_limit_mxn=monthly)
    await spend(budget, 10.0)
    with pytest.raises(BudgetExceededError) as blocked:
        await budget.preflight()
    assert limit_notices.notice_for(blocked.value) == notice
    with pytest.raises(BudgetExceededError) as mute:
        await budget.charge(Decimal("0.1"), "fish-audio")
    assert limit_notices.notice_for(mute.value) == notice


@pytest.mark.parametrize("text", limit_notices.SPOKEN)
def test_los_avisos_se_pueden_grabar(text):
    # Voz: respuestas completas de dos o tres frases, sin cifras que cambien.
    assert len(text) >= 60 and text.count(". ") in (1, 2)
    assert not any(char.isdigit() for char in text)


class Conversation:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error

    async def handle(self, session_id, text, now):
        if self.error is not None:
            raise self.error
        return ConversationReply(
            session_id=session_id, text="Sure thing.", provider="openai", latency_ms=1,
            usage=UsageMetadata(), persisted=True)


def desktop(conversation: Conversation, budget: BudgetService) -> PresentationFacade:
    return PresentationFacade(
        provider_name="openai", conversation=conversation, session=None, budget=budget,
        clock=Clock())


@pytest.mark.parametrize(("error", "notice"), [
    (BudgetExceededError("x", period="dia"), limit_notices.DAY_SPENT),
    (BudgetExceededError("x"), limit_notices.MONTH_SPENT),
    (BudgetUnavailableError("x"), limit_notices.UNTRACKED),
    (LLMSpendLimitError("x"), limit_notices.ACCOUNT_SPENT),
])
async def test_en_el_escritorio_explica_por_que_no_contesta(repo, error, notice):
    reply = await desktop(Conversation(error), service(repo)).send_message("s1", "hola")
    assert (reply.texto, reply.persistida) == (notice, False)


async def test_en_el_escritorio_el_aviso_va_aparte_de_la_respuesta(repo):
    budget = service(repo, monthly_limit_mxn=100.0, daily_limit_mxn=100.0)
    await budget.preflight()
    facade = desktop(Conversation(), budget)
    changes = []
    facade.events.subscribe(EventKind.BUDGET_CHANGED, changes.append)
    await facade.charge_voice(Decimal("85"), "fish-audio", "s1")
    assert len(changes) == 1  # el gasto en pantalla se actualiza también con la voz
    first = await facade.send_message("s1", "hola")
    again = await facade.send_message("s1", "hola")
    assert (first.texto, first.aviso) == ("Sure thing.", limit_notices.INTERFACE_ALMOST)
    assert again.aviso is None


# --- La cuenta del proveedor también tiene tope ----------------------------------------
async def _openai_error(status: int, code: str | None) -> Exception:
    def refuse(_):
        return httpx.Response(status, json={"error": {"message": "x", "code": code, "type": code}})

    client = openai_sdk.AsyncOpenAI(
        api_key="sk-falsa", max_retries=0,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(refuse)))
    with pytest.raises(LLMProviderError) as failure:
        await OpenAIProvider(client, "gpt-5.4-mini").complete(
            LLMRequest(system="p", messages=HELLO))
    await client.close()
    return failure.value


async def test_sin_saldo_no_es_lo_mismo_que_ir_muy_rapido():
    empty = await _openai_error(429, "insufficient_quota")
    assert isinstance(empty, LLMSpendLimitError)
    assert limit_notices.notice_for(empty) == limit_notices.ACCOUNT_SPENT
    fast = await _openai_error(429, "rate_limit_exceeded")
    assert isinstance(fast, LLMRateLimitError)
    assert limit_notices.notice_for(fast) is None


async def test_no_poder_conectar_no_es_un_timeout_que_se_cobre():
    def unreachable(request):
        raise httpx.ConnectTimeout("x", request=request)

    client = openai_sdk.AsyncOpenAI(
        api_key="sk-falsa", max_retries=0,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(unreachable)))
    with pytest.raises(LLMConnectionError):
        await OpenAIProvider(client, "gpt-5.4-mini").complete(
            LLMRequest(system="p", messages=HELLO))
    await client.close()


# --- Ver en qué se va ---------------------------------------------------------------------
async def test_asuna_gastos(tmp_path):
    settings = AsunaSettings(  # type: ignore[call-arg]
        _env_file=None, paths={"data_dir": tmp_path}, budget={"monthly_limit_mxn": 2000.0})
    db = Database(settings.paths.db_file)
    await apply_migrations(db)
    budget = service(UsageCostsRepo(db))
    await spend(budget, 150.0)
    await budget.charge(Decimal("30"), "fish-audio", "s2.1-pro")
    await db.close()
    assert await spending_lines(settings, clock=Clock()) == [
        "Mes 2027-01: 180.00 de 2,000.00 MXN (9.00 de 100.00 USD)",
        "  claude: 150.00 MXN",
        "  voz (Fish Audio): 30.00 MXN",
        "Hoy 2027-01-15: 180.00 de 200.00 MXN (9.00 de 10.00 USD)",
        "Cerca del tope: al llegar, Shoko deja de gastar sola.",
        "Cuenta solo lo que gasta esta instalación. El tope de todas juntas se "
        "pone en la página de cada proveedor.",
    ]
