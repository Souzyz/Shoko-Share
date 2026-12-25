"""Rutas para apuntar, antes de usarlo, lo que cobra la voz de Fish Audio.

El farol habla y oye con su propio programa, así que ese gasto no pasa por
Shoko. Aquí lo apunta en el mismo tope que el modelo:
- Primero se apunta y después se usa. Si no cabe, contesta 503 con el aviso
  fijo que ya existe (`core/limit_notices`), y el farol no gasta.
- No se devuelve si el envío falla después: pudo cobrarse.
- Solo llegan medidas (bytes o segundos), nunca lo que se dijo.
"""

from __future__ import annotations

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from asuna.config.settings import PricingSettings
from asuna.interfaces.api.glasses import Door, GlassesError
from asuna.interfaces.presentation.facade import PresentationFacade
from asuna.llm.pricing import UnknownModelPricingError, hearing_cost_mxn, voice_cost_mxn

SPEAK_PATH = "/v1/gastos/voz"
HEAR_PATH = "/v1/gastos/oido"
PROVIDER = "fish-audio"


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)


class Speaking(_Strict):
    model: str = Field(min_length=1, max_length=60)
    # Fish cobra por bytes UTF-8 del texto, con todo y la etiqueta de tono.
    bytes: int = Field(ge=1, le=20_000)


class Hearing(_Strict):
    model: str = Field(min_length=1, max_length=60)
    # Fish redondea cada grabación al segundo de arriba.
    seconds: int = Field(ge=1, le=120)


def add_spending_routes(app: FastAPI, facade: PresentationFacade, pricing: PricingSettings) -> None:
    door: Door = app.state.door
    door.features.update(spending=True)

    async def charge(asked: type[_Strict], body: bytes) -> dict:
        try:
            what = asked.model_validate_json(body)
            if isinstance(what, Speaking):
                cost = voice_cost_mxn(pricing, what.model, what.bytes)
            else:
                cost = hearing_cost_mxn(pricing, what.model, what.seconds)
        except ValidationError:
            raise GlassesError(422, "peticion_invalida", "No entendí qué se va a gastar.") from None
        except UnknownModelPricingError:
            raise GlassesError(422, "sin_tarifa", "Ese modelo de voz no tiene precio en la configuración.") from None
        await facade.charge_voice(cost, PROVIDER, what.model)
        return {"status": "ok"}

    def serve(path: str, asked: type[_Strict]) -> None:
        async def route(request: Request) -> JSONResponse:
            return await door.answer(request, lambda body: charge(asked, body))

        app.add_api_route(path, route, methods=["POST"], response_class=JSONResponse)

    serve(SPEAK_PATH, Speaking)
    serve(HEAR_PATH, Hearing)
