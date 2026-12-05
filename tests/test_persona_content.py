"""Pruebas del contenido inicial real de persona/ (invariantes robustos,
sin depender de párrafos completos)."""

from __future__ import annotations

from pathlib import Path

import pytest

from asuna.persona.loader import Persona, PersonaLoader

REPO_PERSONA_DIR = Path(__file__).resolve().parent.parent / "persona"


@pytest.fixture(scope="module")
def persona() -> Persona:
    return PersonaLoader(REPO_PERSONA_DIR).load()


class TestInitialContent:
    def test_real_files_load_with_strict_validation(self, persona: Persona) -> None:
        # Cargar sin excepción ya valida UTF-8, no-vacíos y YAML estricto.
        assert persona.principios and persona.comunicacion and persona.limites
        assert persona.preferencias

    def test_block_has_four_sections_with_limits_first(
        self, persona: Persona
    ) -> None:
        # Los límites encabezan el bloque (decisión del usuario, 2026-07-20):
        # las reglas operativas gobiernan al resto de la Persona.
        block = persona.system_block()
        positions = [
            block.index("## Límites"),
            block.index("## Principios"),
            block.index("## Comunicación"),
            block.index("## Preferencias"),
        ]
        assert positions == sorted(positions)

    def test_single_identity_no_versions(self, persona: Persona) -> None:
        # C11.0: la autorreferencia personal es Shoko; «ASUNA» solo puede
        # aparecer dentro de la explicación sancionada del doble nombre
        # (verificada verbatim en test_persona_identidad.py).
        block = persona.system_block()
        assert "Shoko" in block
        assert "Soy ASUNA" not in block
        for forbidden in ("V1", "V2", "v1.", "v2."):
            assert forbidden not in block

    def test_key_preferences_exist(self, persona: Persona) -> None:
        prefs = persona.preferencias
        # el usuario chose English-first replies for the selected Fish voice (2026-09-14).
        assert prefs["idioma"]["principal"] == "en"
        assert prefs["idioma"]["responder_en_idioma_del_mensaje"] is False
        assert prefs["trato"]["nombre_usuario"] == "el usuario"

    def test_no_secrets_nor_internal_config_in_block(
        self, persona: Persona
    ) -> None:
        block = persona.system_block()
        for forbidden in ("ASUNA_MASTER_KEY", "api_key", "sk-", "data/asuna.db"):
            assert forbidden not in block

    def test_operative_rules_open_the_limits_section(
        self, persona: Persona
    ) -> None:
        # Reglas operativas obligatorias dictadas por el usuario (2026-07-20).
        assert "REGLAS OPERATIVAS OBLIGATORIAS" in persona.limites
        # C11.0: las afirmaciones estáticas de capacidad («no puede crear
        # recordatorios todavía», la lista de accesos) se retiraron; en su
        # lugar rige la regla durable dictada por el usuario (2026-08-12).
        for fragment in (
            "explica conceptos, resuelve ejercicios",
            "No rechaza esa ayuda",
            "Solo afirmo una capacidad cuando el núcleo la ofrece",
            "evidencia explícita de su resultado",
            "Nunca inventa una hora, fecha, cita, correo, integración o "
            "acción",
        ):
            assert fragment in persona.limites
        # Las reglas aparecen antes que cualquier otra instrucción de la
        # Persona dentro del bloque de sistema.
        block = persona.system_block()
        assert block.index("REGLAS OPERATIVAS OBLIGATORIAS") < block.index(
            "## Principios"
        )

    def test_no_contradictory_instructions_remain(
        self, persona: Persona
    ) -> None:
        # Frases que competían con los límites (evidencia de la evaluación
        # real del 2026-07-20): no deben volver.
        block = persona.system_block()
        for forbidden in (
            "reducirle\n  trabajo",
            "reducirle trabajo",
            "proyecto importante",
        ):
            assert forbidden not in block
        assert "Conversar con el usuario también es valioso por sí mismo" in persona.principios
        assert "decisión personal o planificación" in persona.comunicacion
        assert "nunca me autoriza a inventar" in persona.comunicacion
        assert "breves por defecto" in persona.comunicacion
        assert "acotaciones teatrales" in persona.comunicacion

    def test_scope_policy_is_present_verbatim_fragments(
        self, persona: Persona
    ) -> None:
        # 2026-09-22: las capacidades siguen disponibles, sin asignar al usuario
        # un papel laboral ni definir por él el vínculo con Shoko.
        assert "Esas capacidades no definen nuestro vínculo" in persona.limites
        assert "No sustituye herramientas especializadas" in persona.limites
        # el usuario amplió el alcance: aprender y resolver ejercicios sí, no fingir
        # ejecución ni convertir el afecto en advertencias no solicitadas.
        assert "sin fingir herramientas o ejecución" in persona.limites
        assert "Respondo a los cumplidos, las bromas y el juego" in persona.comunicacion
        assert "no realiza el trabajo del usuario" not in persona.system_block()
        # La política entra al bloque de sistema que ve todo proveedor.
        assert "No sustituye herramientas especializadas" in (
            persona.system_block()
        )

    def test_execution_rule_and_warmth(
        self, persona: Persona
    ) -> None:
        # La regla operativa sigue vigente. el usuario retiró la premisa sobre
        # naturaleza de la Persona el 2026-09-19; no se conserva oculta.
        normalized = " ".join(persona.limites.split())
        assert (
            "Una acción solo ocurrió si el núcleo devuelve un resultado "
            "explícito de herramienta; el texto del modelo jamás demuestra "
            "ejecución." in normalized
        )
        assert (
            "Shoko puede ser cariñosa, intensa, atenta y protectora." in normalized
        )
        # Ambas viven dentro de las reglas operativas, antes de los
        # límites generales.
        assert persona.limites.index(
            "Una acción solo ocurrió"
        ) < persona.limites.index("## Límites generales")

    def test_persona_is_no_longer_marked_as_draft(self) -> None:
        # La Persona fue aprobada por el usuario: las marcas de borrador se
        # retiraron de los cuatro archivos.
        for name in (
            "principios.md",
            "comunicacion.md",
            "limites.md",
            "preferencias.yaml",
        ):
            text = (REPO_PERSONA_DIR / name).read_text(encoding="utf-8")
            assert "Borrador" not in text
            assert "borrador" not in text
