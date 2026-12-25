"""El farol apunta su voz y su oído en el mismo tope que el modelo."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime, timezone
from decimal import Decimal

import httpx
import pytest

from asuna.app import build_app
from asuna.config.settings import AsunaSettings
from asuna.core.limit_notices import DAY_SPENT, MONTH_SPENT, UNTRACKED
from asuna.interfaces.api.gastos import HEAR_PATH, SPEAK_PATH, add_spending_routes
from asuna.interfaces.api.glasses import HEALTH_PATH, create_glasses_app
from asuna.interfaces.presentation.facade import PresentationFacade
from asuna.llm.providers.fake import FakeProvider
from asuna.shared_memory.devices import Device
from asuna.shared_memory.models import DeviceKind
from test_conversation import persona_dir  # noqa: F401

TOKEN = "f" * 43


@pytest.fixture
def farol(tmp_path, persona_dir):  # noqa: F811
    @asynccontextmanager
    async def abrir(devices=None, **budget):
        settings = AsunaSettings(
            _env_file=None, llm={"provider": "fake"}, budget=budget,
            paths={"data_dir": tmp_path / "data", "persona_dir": persona_dir},
            memory_functional={"semantic_enabled": False}, glasses={"token": TOKEN})
        app = await build_app(settings, provider=FakeProvider(), for_phone=True)
        service = create_glasses_app(app.conversation, settings.glasses, budget=app.budget)
        add_spending_routes(service, PresentationFacade.from_app(app), settings.pricing)
        service.state.door.devices = devices
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=service), base_url="http://shoko",
                headers={"Authorization": f"Bearer {TOKEN}"},
            ) as http:
                yield http, app
        finally:
            await app.close()
    return abrir


async def gastado(app) -> Decimal:
    return sum((await app.budget.spent_by_provider()).values(), Decimal(0))


async def test_apunta_la_voz_y_el_oido(farol):
    async with farol(monthly_limit_mxn=100) as (http, app):
        habla = await http.post(SPEAK_PATH, json={"model": "s3-pro", "bytes": 1000})
        assert habla.status_code == 200 and habla.json() == {"status": "ok"}
        assert await gastado(app) == pytest.approx(Decimal("0.3"))  # 15 USD por millón, a 20 pesos
        assert (await http.post(HEAR_PATH, json={"model": "transcribe-2-pro", "seconds": 90})).status_code == 200
        assert await gastado(app) == pytest.approx(Decimal("0.38"))  # 0.16 USD por hora
        assert (await http.get(HEALTH_PATH)).json()["spending"] is True


async def test_la_voz_gratis_no_suma(farol):
    async with farol(monthly_limit_mxn=100) as (http, app):
        assert (await http.post(SPEAK_PATH, json={"model": "s3-pro-free", "bytes": 1000})).status_code == 200
        assert await gastado(app) == 0


async def test_si_no_cabe_lo_dice_y_no_apunta(farol):
    async with farol(monthly_limit_mxn=0.5, daily_limit_mxn=0.5) as (http, app):
        assert (await http.post(SPEAK_PATH, json={"model": "s3-pro", "bytes": 1000})).status_code == 200
        no = await http.post(SPEAK_PATH, json={"model": "s3-pro", "bytes": 1000})
        assert no.status_code == 503 and no.json() == {"status": "presupuesto", "text": MONTH_SPENT}
        assert await gastado(app) == pytest.approx(Decimal("0.3"))
    async with farol(monthly_limit_mxn=100, daily_limit_mxn=0.5) as (http, app):
        assert (await http.post(SPEAK_PATH, json={"model": "s3-pro", "bytes": 1000})).json()["text"] == DAY_SPENT


async def test_si_no_puede_apuntar_no_deja_gastar(farol, monkeypatch):
    async with farol(monthly_limit_mxn=100) as (http, app):
        app.budget.enter_fail_closed()
        no = await http.post(HEAR_PATH, json={"model": "transcribe-2-pro", "seconds": 5})
        assert no.status_code == 503 and no.json() == {"status": "contabilidad", "text": UNTRACKED}


@pytest.mark.parametrize("ruta, cuerpo, estado", [
    (SPEAK_PATH, {"model": "s3-pro", "bytes": 0}, "peticion_invalida"),
    (SPEAK_PATH, {"model": "s3-pro", "bytes": 10**9}, "peticion_invalida"),
    (SPEAK_PATH, {"model": "s3-pro", "bytes": 10, "texto": "hola"}, "peticion_invalida"),
    (SPEAK_PATH, {"model": "otro", "bytes": 10}, "sin_tarifa"),
    (HEAR_PATH, {"model": "transcribe-2-pro", "seconds": 121}, "peticion_invalida"),
    (HEAR_PATH, {"model": "s3-pro", "seconds": 5}, "sin_tarifa"),
])
async def test_lo_que_no_entiende_no_se_apunta(farol, ruta, cuerpo, estado):
    async with farol(monthly_limit_mxn=100) as (http, app):
        no = await http.post(ruta, json=cuerpo)
        assert no.status_code == 422 and no.json()["status"] == estado
        assert await gastado(app) == 0


async def test_sin_la_clave_no_entra(farol):
    async with farol(monthly_limit_mxn=100) as (http, app):
        no = await http.post(SPEAK_PATH, json={"model": "s3-pro", "bytes": 10}, headers={"Authorization": "Bearer x"})
        assert no.status_code == 401 and await gastado(app) == 0


async def test_el_farol_apunta_con_su_propia_clave(farol):
    clave = "g" * 43
    farol_en_casa = Device("1", "Farol", DeviceKind.FAROL, datetime.now(timezone.utc))

    class Aparatos:
        async def find(self, token):
            return farol_en_casa if token == clave else None

    async with farol(devices=Aparatos(), monthly_limit_mxn=100) as (http, app):
        si = await http.post(SPEAK_PATH, json={"model": "s3-pro", "bytes": 1000},
                             headers={"Authorization": f"Bearer {clave}"})
        assert si.status_code == 200 and await gastado(app) == pytest.approx(Decimal("0.3"))
