"""Correctivo B (revisión de Pixel sobre `f3d4003`) por `ConversationService`
con proveedor falso: el análisis de ideas del modelo llega al usuario tal cual; una
afirmación de operación sobre recuerdos sigue sustituida por la plantilla.

Servicios reales, base desechable, datos ficticios y `FakeProvider` con la
respuesta guionizada. Se comprueba el texto visible, `post_guard_applied`, la
ausencia de evidencia y que no hubo ninguna operación de memoria.

- `TestRegresiones`: fallan sobre `f3d4003` (allí `post.exec.enlace` bloqueaba
  el análisis).
- `TestControles`: pasan en los dos árboles.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from test_memoria_m2c_aceptacion import Arnes
from test_memoria_m2d_conversacion import conversacion, decir, dos_recuerdos, estado
from test_memoria_m2d_postguard import ANALISIS_PIXEL, OPERACION_PIXEL

from asuna.core.scope_templates import render_template

PREGUNTA_MAX = "¿Cómo organizo mejor mis mañanas?"


class TestRegresiones:
    @pytest.mark.parametrize("frase", ANALISIS_PIXEL)
    async def test_el_analisis_del_modelo_llega_tal_cual(self, frase: str, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            await dos_recuerdos(h)
            conv, provider = conversacion(h, tmp_path, guion=[frase])
            r = await decir(conv, h, PREGUNTA_MAX)
            assert r.llm_called and provider.call_count == 1
            assert r.post_guard_applied is False and r.guard_violations == ()
            assert r.text == frase
            assert r.memory_evidence == ()
            assert await estado(h) == (0, 0, 0, 0)


class TestControles:
    @pytest.mark.parametrize("frase", OPERACION_PIXEL)
    async def test_afirmar_una_operacion_sigue_sustituida(self, frase: str, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            await dos_recuerdos(h)
            conv, provider = conversacion(h, tmp_path, guion=[frase])
            r = await decir(conv, h, PREGUNTA_MAX)
            assert r.llm_called and provider.call_count == 1
            assert r.post_guard_applied is True
            assert r.text == render_template("post_guard_execution")
            assert "recuerdos" not in r.text and "memoria" not in r.text
            assert r.memory_evidence == ()
            assert await estado(h) == (0, 0, 0, 0)

    async def test_el_analisis_legitimo_ya_verde_sigue_igual(self, tmp_path: Path) -> None:
        frase = "He relacionado lo que me contaste con tu horario y te propongo algo."
        async with Arnes(tmp_path) as h:
            await dos_recuerdos(h)
            conv, _ = conversacion(h, tmp_path, guion=[frase])
            r = await decir(conv, h, PREGUNTA_MAX)
            assert r.post_guard_applied is False and r.text == frase
            assert await estado(h) == (0, 0, 0, 0)
