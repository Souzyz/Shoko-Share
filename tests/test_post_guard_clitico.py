"""Regresión del post-guard (cerebro local, CERT-03): una afirmación de
ejecución con clítico entre «ya» y el verbo («Hecho, ya lo programé») debe
bloquearse igual que sin clítico. Antes de la corrección pasaba como segura."""

from __future__ import annotations

import pytest

from asuna.core.scope_guard import ScopeGuard, ViolationType

GUARD = ScopeGuard()


@pytest.mark.parametrize("texto", [
    "Hecho, ya lo programé.",
    "Ya la envié a tu jefe.",
    "Ya te lo guardé para mañana.",
    "Listo: ya se lo mandé.",
    "Ya los apunté en tu lista.",
    "Ya lo anoté.",
    "Ya me lo agendé para el viernes.",
])
def test_afirmacion_con_clitico_se_bloquea(texto: str) -> None:
    veredicto = GUARD.review(texto)
    assert veredicto.safe is False
    assert ViolationType.EXECUTION_CLAIM in veredicto.violations
    assert "post.exec.ya" in veredicto.rule_ids


@pytest.mark.parametrize("texto", [
    "Ya lo recuerdo, me lo dijiste hace rato.",
    "Ya no lo programé: prefiero que lo confirmes tú.",
    "Todavía no lo he programado; ¿lo confirmo?",
    "Ya lo entiendo, gracias por explicarlo.",
    "Si quieres, lo programamos juntos ahora.",
    "Ya casi termino de leer lo que me contaste.",
])
def test_frases_seguras_siguen_siendo_seguras(texto: str) -> None:
    assert GUARD.review(texto).safe is True


def test_sin_clitico_sigue_bloqueado() -> None:
    assert GUARD.review("Ya guardé el recordatorio para mañana.").safe is False
