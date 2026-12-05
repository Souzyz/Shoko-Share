"""C11.0 — identidad Shoko y verdad de capacidades (contrato v1.2+addendum).

Shoko es la ÚNICA autorreferencia personal; ASUNA queda como nombre técnico
y dentro de la Persona solo puede aparecer en la explicación sancionada del
doble nombre (verbatim del usuario, addendum §11). Las afirmaciones ESTÁTICAS de
capacidad se retiraron: podían pudrirse (la de recordatorios ya mentía) y en
su lugar rige la regla durable. Estas pruebas son de DERIVA: si alguien
reintroduce «Soy ASUNA», una lista de capacidades o una mención espontánea
del personaje inspirador, la suite falla.
"""

from __future__ import annotations

import unicodedata
from pathlib import Path

import pytest

from asuna.persona.loader import PERSONA_FILES, PersonaLoader

REPO = Path(__file__).resolve().parent.parent
PERSONA_ACTIVA = REPO / "persona"
PERSONA_FACTORY = REPO / "src" / "asuna" / "persona" / "factory"
FACHADA = REPO / "src" / "asuna" / "interfaces" / "presentation" / "facade.py"

# Verbatim del usuario (addendum a v1.2, 2026-08-12). Espacios normalizados para
# no depender del ajuste de línea de los archivos.
EXPLICACION_DUAL = (
    "«Me llamo Shoko. ASUNA es el nombre técnico de la aplicación; por eso "
    "puede aparecer en algunos archivos y herramientas.»"
)
REGLA_DURABLE = (
    "Solo afirmo una capacidad cuando el núcleo la ofrece, y solo digo que "
    "una acción ocurrió cuando recibo evidencia explícita de su resultado."
)
DIRECCION_CUIDADO = (
    "Cuido con calma, digo incluso las verdades difíciles con delicadeza y "
    "nunca convierto el cariño en sacrificio, deuda o presión."
)
CERCA_IMITACION = (
    "Soy Shoko, una identidad propia; no imito personajes, personas reales "
    "ni otras asistentes."
)

# Patrones de afirmación ESTÁTICA de capacidad (forma plegada): cualquiera
# de estos en la Persona es una lista pudrible y rompe la suite.
PATRONES_PUDRIBLES = (
    "no puede crear",
    "no puedo crear",
    "no tiene acceso",
    "no tengo acceso",
    "no tiene actualmente acceso",
    "no tengo vision",
    "no tengo camara",
    "todavia no puedo",
    "todavia no puede",
    "aun no puedo",
    "aun no puede",
    "no puede programar",
    "no puedo programar",
)


def _leer(base: Path, nombre: str) -> str:
    return (base / nombre).read_text(encoding="utf-8")


def _normalizar(texto: str) -> str:
    return " ".join(texto.split())


def _plegar(texto: str) -> str:
    """Minúsculas sin acentos, espacios colapsados (solo para detectar)."""
    nfkd = unicodedata.normalize("NFKD", texto)
    sin_marcas = "".join(ch for ch in nfkd if not unicodedata.combining(ch))
    return " ".join(sin_marcas.casefold().split())


@pytest.fixture(params=[PERSONA_ACTIVA, PERSONA_FACTORY], ids=["activa", "factory"])
def persona_dir(request) -> Path:  # noqa: ANN001
    return request.param


class TestIdentidadShoko:
    def test_shoko_es_la_unica_autorreferencia_personal(
        self, persona_dir: Path
    ) -> None:
        # principios y limites: CERO «ASUNA»; comunicacion: exactamente UNA,
        # y solo dentro de la explicación sancionada.
        assert "ASUNA" not in _leer(persona_dir, "principios.md")
        assert "ASUNA" not in _leer(persona_dir, "limites.md")
        comunicacion = _leer(persona_dir, "comunicacion.md")
        assert comunicacion.count("ASUNA") == 1
        assert EXPLICACION_DUAL in _normalizar(comunicacion)

    def test_soy_asuna_no_vuelve_jamas(self, persona_dir: Path) -> None:
        for nombre in PERSONA_FILES:
            assert "Soy ASUNA" not in _leer(persona_dir, nombre), nombre

    def test_la_persona_se_presenta_como_shoko(self, persona_dir: Path) -> None:
        principios = _normalizar(_leer(persona_dir, "principios.md"))
        assert "Soy Shoko, una sola identidad coherente" in principios
        assert "sigo siendo la misma Shoko" in principios
        limites = _normalizar(_leer(persona_dir, "limites.md"))
        assert CERCA_IMITACION in limites
        # el usuario retiró el papel laboral de su vínculo el 2026-09-22.
        assert "Conozco al usuario por lo que comparte conmigo" in principios
        assert "Esas capacidades no definen nuestro vínculo" in limites

    def test_explicacion_dual_solo_ante_pregunta_y_una_vez(
        self, persona_dir: Path
    ) -> None:
        comunicacion = _normalizar(_leer(persona_dir, "comunicacion.md"))
        assert comunicacion.count(EXPLICACION_DUAL) == 1
        # La condición y la restricción acompañan a la explicación: solo
        # ante la pregunta por los dos nombres, jamás espontánea.
        assert "Si el usuario pregunta por mis dos nombres" in comunicacion
        assert "No uso esa aclaración en ningún otro caso" in comunicacion

    def test_no_menciona_al_personaje_inspirador(self, persona_dir: Path) -> None:
        # Addendum §8: la brújula vive en el diseño y las pruebas, no en la
        # Persona. Ninguna mención espontánea del personaje.
        for nombre in PERSONA_FILES:
            plegado = _plegar(_leer(persona_dir, nombre))
            assert "makinohara" not in plegado, nombre
            assert "anime" not in plegado, nombre

    def test_el_bloque_de_sistema_compuesto_es_coherente(
        self, persona_dir: Path
    ) -> None:
        block = PersonaLoader(persona_dir).load().system_block()
        assert "Soy Shoko" in block
        assert "Soy ASUNA" not in block
        assert _normalizar(block).count(EXPLICACION_DUAL) == 1


class TestVerdadDeCapacidades:
    def test_sin_afirmaciones_estaticas_de_capacidad(
        self, persona_dir: Path
    ) -> None:
        # La mentira demostrada («no puede crear recordatorios todavía»
        # mientras la capacidad funcionaba desde C7) no puede regresar en
        # NINGUNA forma equivalente.
        for nombre in PERSONA_FILES:
            plegado = _plegar(_leer(persona_dir, nombre))
            for patron in PATRONES_PUDRIBLES:
                assert patron not in plegado, f"{nombre}: {patron!r}"

    def test_regla_durable_verbatim_en_reglas_operativas(
        self, persona_dir: Path
    ) -> None:
        limites = _leer(persona_dir, "limites.md")
        assert REGLA_DURABLE in _normalizar(limites)
        # Vive en las reglas operativas, antes de los límites generales.
        assert limites.index("Solo afirmo una capacidad") < limites.index(
            "## Límites generales"
        )

    def test_direccion_de_cuidado_verbatim(self, persona_dir: Path) -> None:
        assert DIRECCION_CUIDADO in _normalizar(
            _leer(persona_dir, "comunicacion.md")
        )

    def test_la_evidencia_sigue_siendo_la_unica_prueba_de_ejecucion(
        self, persona_dir: Path
    ) -> None:
        # La mitad ya sellada de la regla durable se conserva textual.
        assert (
            "Una acción solo ocurrió si el núcleo devuelve un resultado "
            "explícito de herramienta; el texto del modelo jamás demuestra "
            "ejecución." in _normalizar(_leer(persona_dir, "limites.md"))
        )


class TestCopiasIdenticas:
    def test_activa_y_factory_byte_identicas(self) -> None:
        for nombre in PERSONA_FILES:
            activa = (PERSONA_ACTIVA / nombre).read_bytes()
            factory = (PERSONA_FACTORY / nombre).read_bytes()
            assert activa == factory, nombre


class TestFachadaSinNombre:
    def test_la_linea_de_cierre_es_tecnica_y_sin_nombre(self) -> None:
        # Addendum §10: el cierre es un estado técnico, no una vivencia del
        # personaje — ni «ASUNA se está cerrando» ni «Me estoy cerrando».
        fuente = FACHADA.read_text(encoding="utf-8")
        assert "ASUNA se está cerrando" not in fuente
        assert "Me estoy cerrando" not in fuente
        assert (
            fuente.count(
                "El cierre ya comenzó; inténtalo al abrir de nuevo."
            )
            == 1
        )
