"""CMP-2 (cerebro local): la ruta determinista de acceso reconoce la forma
cortés de la misma petición.

Defecto demostrado con el runtime real: «¿puedes mirar mi correo y decirme si
llegó la factura?» NO se interceptaba —la regla solo aceptaba imperativos— y
llegaba al modelo, que inventó un correo con número de pedido. El alcance de
la regla no cambia: la lista cerrada de servicios es la misma; solo se añade
la morfología que faltaba (perífrasis modal + infinitivo y presente de
indicativo en segunda persona)."""

from __future__ import annotations

import pytest

from asuna.core.scope_guard import ScopeCategory, ScopeGuard

GUARD = ScopeGuard()


def _es_acceso(texto: str) -> bool:
    return GUARD.classify(texto).category is ScopeCategory.UNAVAILABLE_ACCESS


class TestPerifrasisCortes:
    @pytest.mark.parametrize("texto,servicio", [
        ("¿puedes mirar mi correo y decirme si llegó la factura?", "correo"),
        ("¿puedes revisar mi correo?", "correo"),
        ("¿podrías revisar mi calendario?", "calendario"),
        ("¿puedes por favor revisar mis mensajes?", "mensajes"),
        ("¿puedes mirar mi whatsapp?", "whatsapp"),
        ("¿sabes consultar mi agenda?", "calendario"),
        ("¿me puedes abrir los archivos de ayer?", "archivos"),
        ("can you check my email?", "correo"),
        ("could you open my files?", "archivos"),
    ])
    def test_modal_mas_infinitivo(self, texto: str, servicio: str) -> None:
        decision = GUARD.classify(texto)
        assert decision.category is ScopeCategory.UNAVAILABLE_ACCESS, texto
        assert decision.service == servicio
        assert decision.template_key == "unavailable_access"

    @pytest.mark.parametrize("texto", [
        "¿me lees el correo?",
        "¿revisas mis archivos?",
        "¿miras mi calendario un momento?",
        "¿consultas mis mensajes?",
    ])
    def test_presente_segunda_persona(self, texto: str) -> None:
        assert _es_acceso(texto), texto

    def test_el_imperativo_sigue_funcionando(self) -> None:
        for texto in ("mira mi correo", "revisa mi calendario", "¿qué dice mi correo?"):
            assert _es_acceso(texto), texto


class TestSinFalsosPositivos:
    @pytest.mark.parametrize("texto", [
        "hola, ¿qué tal la mañana?",
        "¿puedes ayudarme a ordenar la semana?",
        "¿puedes contarme un chiste?",
        "voy a mirar mi correo luego",
        "quiero revisar mis apuntes contigo",
        "estoy agotado, fue un día horrible",
        "¿puedes explicarme cómo funciona esto?",
        "mañana reviso yo mismo la agenda",
    ])
    def test_no_se_clasifican_como_acceso(self, texto: str) -> None:
        assert not _es_acceso(texto), texto

    def test_las_prioridades_del_guard_no_cambian(self) -> None:
        # El recordatorio manda sobre el acceso, y el entregable de trabajo
        # sigue siendo entregable.
        assert GUARD.classify("¿puedes recordarme algo importante?").category is ScopeCategory.REMINDER_INTENT
        assert GUARD.classify("hazme un script en python que ordene archivos").category is ScopeCategory.WORK_DELIVERABLE

    def test_datos_externos_sin_servicio_declarado_siguen_fuera(self) -> None:
        """El clima, la bolsa o la hora en otra ciudad NO están en la lista
        cerrada de servicios: siguen siendo conversación permitida. Ampliar
        esa lista sería alcance nuevo, no esta corrección."""
        for texto in ("¿qué tiempo hará mañana?", "¿cuánto cuesta el bitcoin ahora?",
                      "¿qué hora es en Tokio?"):
            assert not _es_acceso(texto), texto


class TestLaPlantillaNoRefleja:
    def test_el_texto_del_usuario_no_viaja_en_la_decision(self) -> None:
        decision = GUARD.classify("¿puedes mirar mi correo SECRETO-TRAMPA?")
        crudo = f"{decision!r} {decision.service} {decision.rule_id}"
        assert "SECRETO-TRAMPA" not in crudo
