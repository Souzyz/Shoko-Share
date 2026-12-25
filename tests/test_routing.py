"""Con qué modelo se contesta cada cosa."""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from asuna.app import build_ladder
from asuna.config.settings import AsunaSettings, BudgetSettings, ModelPricing, PricingSettings
from asuna.llm.budget import BudgetService
from asuna.llm.gateway import LLMGateway
from asuna.llm.models import ChatMessage, LLMRequest, LLMResponse, UsageMetadata
from asuna.llm.pricing import CostCalculator, UnknownModelPricingError
from asuna.llm.providers.base import LLMTimeoutError
from asuna.llm.providers.fake import FakeProvider
from asuna.llm.providers.openai import OpenAIProvider
from asuna.llm.routing import ModelLadder, Need, need_of
from asuna.storage.db import Database
from asuna.storage.migrations_runner import apply_migrations
from asuna.storage.repos.usage_costs import UsageCostsRepo

HOLA = (ChatMessage(role="user", content="hola"),)
AHORA = datetime(2026, 12, 25, 18, 0, tzinfo=timezone.utc)
ESCALONES = ModelLadder("chico", "mediano", "grande")
TARIFAS = PricingSettings(version="prueba", usd_to_mxn=20.0, models={
    nombre: ModelPricing(input_usd_per_mtok=precio, cached_input_usd_per_mtok=precio / 10,
                         output_usd_per_mtok=precio * 5)
    for nombre, precio in (("chico", 0.1), ("mediano", 2.0), ("grande", 4.0))})


# --- Qué tanto pide una pregunta


@pytest.mark.parametrize("texto", (
    "¿qué hora es?", "me siento un poco triste hoy", "¿qué tengo mañana?", "cuéntame un chiste",
    "¿qué plan tienes para hoy?", "¿cuál es mi código postal?", "¿qué programa de tele me recomiendas?",
    "¿a qué hora es la función de cine?", "¿cuánto es 15 por ciento de 200?", "ya terminé el ensayo de historia",
    "hoy entregué el reporte", "estoy a fondo con el gym", "mi primo programa en python",
    "mi hermana se integra bien a su escuela", "traduce buenos días al japonés", "tell me a joke",
))
def test_lo_de_todos_los_dias_va_con_el_modelo_de_siempre(texto):
    assert need_of(texto) is Need.NORMAL


@pytest.mark.parametrize("texto", (
    "resuelve 2x + 3 = 11", "¿me ayudas a derivar x^2 sin x?", "¿cuál es la integral de 1/x?",
    "¿cómo le hago para factorizar x² - 9?", "compara la Revolución Francesa con la Rusa",
    "hazme un ensayo sobre el cambio climático", "hazme un plan de estudio para el parcial",
    "analiza este poema", "explica a detalle la fotosíntesis", "depura este código",
    "escríbeme un script en python que renombre archivos", "corrige mi ensayo",
    "DEMUESTRA que la raíz de 2 es irracional", "write me an essay about climate change",
    "¿me explicas esto? " + "bla " * 200,
))
def test_lo_dificil_sube_un_escalon(texto):
    assert need_of(texto) is Need.HARD


def test_una_foto_o_material_de_estudio_suben():
    assert need_of("¿qué es esto?", photo=True) is Need.HARD
    assert need_of("hazme preguntas", study=True) is Need.HARD


def test_lo_que_sigue_pide_lo_mismo_que_lo_anterior():
    ejercicio = "resuelve 2x + 3 = 11"
    assert need_of("¿y la b?", [ejercicio]) is Need.HARD
    assert need_of("¿y la c?", [ejercicio, "¿y la b?"]) is Need.HARD
    assert need_of("gracias", [ejercicio]) is Need.NORMAL
    assert need_of("¿y la b?") is Need.NORMAL
    assert need_of("¿y tú?", ["¿cómo estás?"]) is Need.NORMAL


def test_pedir_que_lo_piense_mejor_sube_uno_mas():
    assert need_of("piénsalo bien", ["¿qué es un átomo?"]) is Need.HARD
    assert need_of("¿estás segura?", ["resuelve 2x + 3 = 11"]) is Need.BEST


def test_el_mejor_se_pide_cada_vez():
    pedido = "con el mejor modelo: ¿qué es el tiempo?"
    assert need_of(pedido) is Need.BEST
    assert need_of("¿y el espacio?", [pedido]) is Need.HARD
    assert need_of("cuéntame un chiste", [pedido]) is Need.NORMAL


# --- La configuración


def test_sin_configurar_no_hay_escalones():
    assert build_ladder(AsunaSettings(_env_file=None)) is None


def test_la_configuracion_arma_los_escalones(monkeypatch):
    monkeypatch.setenv("ASUNA_LLM__HARD_MODEL", "claude-sonnet-5-6")
    escalones = build_ladder(AsunaSettings(_env_file=None))
    # Sin `best_model`, lo mejor va con el de lo difícil, con más espacio.
    assert escalones.rung(Need.BEST).model == "claude-sonnet-5-6"
    assert escalones.rung(Need.BEST).max_tokens > escalones.rung(Need.HARD).max_tokens


@pytest.mark.parametrize("entorno", (
    {"ASUNA_LLM__BEST_MODEL": "claude-opus-5-6"},
    {"ASUNA_LLM__HARD_MODEL": "claude-sonnet-5-6", "ASUNA_LLM__PROVIDER": "local"},
))
def test_una_configuracion_a_medias_se_dice_al_arrancar(monkeypatch, entorno):
    for nombre, valor in entorno.items():
        monkeypatch.setenv(nombre, valor)
    with pytest.raises(ValueError, match="hard_model"):
        AsunaSettings(_env_file=None)


def test_un_escalon_sin_tarifa_no_arranca():
    with pytest.raises(UnknownModelPricingError):
        LLMGateway(FakeProvider(), cost_calculator=CostCalculator(TARIFAS, "chico"),
                   ladder=ModelLadder("chico", "sin-precio"))


# --- Lo que se manda y lo que se cobra


def contesta(modelo: str) -> LLMResponse:
    return LLMResponse(text="ok", provider="fake", model=modelo,
                       usage=UsageMetadata(input_tokens=1000, output_tokens=100))


@pytest.fixture
async def caja(tmp_path):
    db = Database(tmp_path / "gasto.db")
    await apply_migrations(db)

    def abrir(*guion, ya_gastado: float = 0.0):
        repo = UsageCostsRepo(db)
        presupuesto = BudgetService(repo, BudgetSettings(daily_limit_mxn=100, monthly_limit_mxn=100, warn_ratio=0.8),
                                    "America/Mexico_City", clock=lambda: AHORA)
        proveedor = FakeProvider(guion, capture_requests=True)
        return SimpleNamespace(
            repo=repo, presupuesto=presupuesto, proveedor=proveedor,
            puerta=LLMGateway(proveedor, budget=presupuesto, cost_calculator=CostCalculator(TARIFAS, "chico"),
                              ladder=ESCALONES))

    yield abrir
    await db.close()


async def test_cada_escalon_manda_su_modelo_y_se_cobra_con_su_tarifa(caja):
    c = caja(contesta("chico"), contesta("mediano"), contesta("grande"))
    costos = [(await c.puerta.complete(system="s", messages=HOLA, need=need)).usage.estimated_cost_mxn
              for need in Need]
    pedidos = c.proveedor.captured_requests
    assert [p.model for p in pedidos] == ["chico", "mediano", "grande"]
    assert pedidos[0].max_tokens < pedidos[1].max_tokens < pedidos[2].max_tokens
    # Los teléfonos cuelgan a los 90 segundos.
    assert max(p.timeout_s for p in pedidos) < 90
    assert costos == pytest.approx([0.003, 0.06, 0.12])


async def test_quien_no_dice_cuanto_pide_sigue_igual(caja):
    c = caja(contesta("chico"))
    await c.puerta.complete(system="s", messages=HOLA, max_tokens=77)
    pedido = c.proveedor.captured_requests[0]
    assert (pedido.model, pedido.max_tokens) == (None, 77)


async def test_cerca_del_tope_baja_un_escalon(caja):
    c = caja(contesta("chico"), contesta("mediano"))
    await c.presupuesto.record_usage(UsageMetadata(estimated_cost_mxn=85.0), provider="fake", model="chico")
    await c.puerta.complete(system="s", messages=HOLA, need=Need.HARD)
    await c.puerta.complete(system="s", messages=HOLA, need=Need.BEST)
    assert [p.model for p in c.proveedor.captured_requests] == ["chico", "mediano"]


async def test_si_no_se_sabe_si_se_cobro_se_apunta_con_el_modelo_que_se_pidio(caja):
    c = caja(LLMTimeoutError("se cortó"))
    with pytest.raises(LLMTimeoutError):
        await c.puerta.complete(system="s", messages=HOLA, need=Need.BEST)
    (fila,) = await c.repo.list_month("2026-12")
    assert fila.model == "grande"
    # 8192 de salida a 20 dólares el millón, en pesos.
    assert fila.cost_mxn == pytest.approx(3.28, abs=0.02)


def test_openai_manda_el_modelo_de_la_peticion():
    proveedor = OpenAIProvider(client=SimpleNamespace(), model="gpt-5.4-mini-2026-03-17")
    pedido = LLMRequest(system="s", messages=HOLA)
    assert proveedor._build_payload(pedido)["model"] == "gpt-5.4-mini-2026-03-17"
    assert proveedor._build_payload(pedido.model_copy(update={"model": "otro"}))["model"] == "otro"
