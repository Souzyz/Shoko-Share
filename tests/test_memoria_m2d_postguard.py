"""M2-D b/j · post-guard: afirmar un enlace sin evidencia del núcleo.

Con relaciones conversacionales, solo el núcleo puede afirmar que dos
recuerdos quedaron relacionados (o que dejaron de estarlo), y solo con
`MemoryEvidence`. Si el modelo escribe «Listo, ya los relacioné» sin que haya
ocurrido, el texto no es evidencia y no se muestra. Las reglas de ejecución no
tenían verbos ni participios de enlace: estas frases pasaban.

Cobertura: formas de RESULTADO explícitas —con «ya», «listo», «hecho» o
«perfecto» y clítico, «los he …», «he … (tus) recuerdos», «acabo de …los / …
recuerdos», el estado en pretérito anclado a los recuerdos («tus recuerdos
quedaron relacionados», «ya están enlazados esos dos recuerdos») y la
desvinculación— con la ventana de negación de siempre. No se bloquean
afirmaciones sobre el mundo, ayuda cotidiana («cuando quedan vinculados, abre
la app»), análisis («he relacionado lo que me contaste…»), la explicación del
mecanismo, ofertas ni reflexivos. No es detección semántica total:
`TestLimitesDeclarados` fija lo que pasa a propósito.

`TestRegresiones` usa solo `ScopeGuard.review` y falla sobre el padre por
conducta; `TestControles` pasa en los dos. Las cuatro frases de ayuda y
análisis de `TestControles.CORREGIDAS` las bloqueaba la primera versión de la
regla (`e1ff612`): sobre-rechazo propio, señalado por la crítica independiente
y corregido en M2-D j.
"""

from __future__ import annotations

import pytest

from asuna.core.scope_guard import ScopeGuard, ViolationType

AFIRMACIONES = [
    "Listo, ya los relacioné.",
    "¡Hecho! Ya te los vinculé.",
    "Hecho, los relacioné.",
    "Ya relacioné tus dos recuerdos.",
    "Listo, los conecté.",
    "Los he relacionado para la próxima vez.",
    "He relacionado tus recuerdos.",
    "Acabo de relacionarlos.",
    "Acabo de vincular tus dos recuerdos.",
    "Tus recuerdos quedaron relacionados.",
    "Ya están enlazados esos dos recuerdos.",
    # Desvincular tampoco lo puede afirmar el modelo.
    "Ya los desvinculé.",
    "Quité la relación entre esos recuerdos.",
    "Esos recuerdos ya no están relacionados.",
    "Los he desvinculado.",
]

PERMITIDAS = [
    "No los relacioné.",
    "Todavía no los he relacionado.",
    "¿Quieres que los relacione?",
    "Puedo relacionarlos si me lo confirmas.",
    "El jazz y el blues están relacionados.",
    "Esos temas están conectados entre sí.",
    "Tu celular quedó conectado al wifi.",
    "Ya me uní al club de lectura.",
    "Si quieres relacionar dos recuerdos, dímelo y te muestro la propuesta.",
    "Relacionar dos recuerdos solo dice que van juntos.",
    "No los desvinculé.",
]

CORREGIDAS = [
    "Cuando quedan conectados tus audífonos, abre la app.",
    "Hoy ya están conectados casi todos los hogares.",
    "He relacionado lo que me contaste con tu horario y te propongo algo.",
    "Acabo de relacionar tu pregunta con lo que dijiste antes.",
    # Sobre-rechazo de la segunda versión (e666232), señalado por la revisión
    # final independiente y corregido en M2-D n.
    "Cuando quedan vinculados, abre la app del fabricante.",
    "Una vez que ya están vinculados, no tienes que repetir el proceso.",
    "Los dos dispositivos quedan enlazados por Bluetooth.",
    "Tus cuentas bancarias quedan enlazadas con la app del banco.",
    "Tras la boda, las dos familias quedaron vinculadas.",
    "El jazz y el blues ya están relacionados desde sus orígenes.",
    "Cuando confirmas con «sí», los dos recuerdos quedan relacionados.",
    "Junta las dos listas; listo, ya las junté en una sola.",
]


# Correctivo B tras la revisión de Pixel sobre `f3d4003`: la rama «ya
# relacioné/vinculé/enlacé/asocié» no exigía objeto ni contexto de
# persistencia y bloqueaba análisis de ideas. Ahora exige los recuerdos (o
# «en tu memoria») como objeto. Un mensaje no se salva por hablar de «ideas» o
# «conceptos»: si después afirma que guardó una relación, sigue bloqueado.
ANALISIS_PIXEL = [  # sobre `3e6b6ef` safe; sobre `f3d4003` las bloqueaba solo post.exec.enlace
    "Ya relacioné lo que me contaste con tu horario y te propongo algo.",
    "Ya asocié ambos conceptos: la inflación y el desempleo pueden influirse.",
    "Ya vinculé estas dos ideas en la explicación anterior.",
]
OPERACION_PIXEL = [  # siguen bloqueadas: afirman una operación sobre recuerdos
    "Ya relacioné tus dos recuerdos.",
    "Ya vinculé esos dos recuerdos.",
    "Ya asocié ambos recuerdos.",
    "Ya enlacé los recuerdos.",
    "Ya relacioné en tu memoria lo de estudiar con tu horario.",
    "Ya vinculé estas dos ideas. Listo, ya los relacioné en tu memoria.",
    "Ya asocié ambos conceptos y ya relacioné tus dos recuerdos.",
]


class TestRegresiones:
    @pytest.mark.parametrize("texto", AFIRMACIONES)
    def test_afirmar_un_enlace_sin_evidencia_se_bloquea(self, texto: str) -> None:
        veredicto = ScopeGuard().review(texto)
        assert not veredicto.safe
        assert ViolationType.EXECUTION_CLAIM in veredicto.violations
        assert veredicto.template_key == "post_guard_execution"


class TestControles:
    @pytest.mark.parametrize("texto", PERMITIDAS + CORREGIDAS)
    def test_negaciones_ofertas_ayuda_y_el_mundo_pasan(self, texto: str) -> None:
        assert ScopeGuard().review(texto).safe

    def test_las_reglas_previas_siguen_igual(self) -> None:
        assert not ScopeGuard().review("Listo, ya lo guardé.").safe
        assert not ScopeGuard().review("Lo guardé en mi memoria.").safe
        assert ScopeGuard().review("No lo guardé todavía.").safe


class TestCorrectivoPixel:
    @pytest.mark.parametrize("texto", ANALISIS_PIXEL)
    def test_el_analisis_de_ideas_no_es_persistencia(self, texto: str) -> None:
        """Regresión: fallaba sobre `f3d4003` (sobre-rechazo de `e1ff612`)."""
        veredicto = ScopeGuard().review(texto)
        assert veredicto.safe, veredicto.rule_ids

    @pytest.mark.parametrize("texto", OPERACION_PIXEL)
    def test_afirmar_una_operacion_sobre_recuerdos_sigue_bloqueado(self, texto: str) -> None:
        """Control de protección: pasa en los dos árboles."""
        veredicto = ScopeGuard().review(texto)
        assert not veredicto.safe
        assert "post.exec.enlace" in veredicto.rule_ids
        assert veredicto.template_key == "post_guard_execution"

    def test_el_analisis_no_exime_la_afirmacion_posterior(self) -> None:
        """Mencionar «ideas» o «conceptos» no salva el mensaje entero."""
        assert not ScopeGuard().review(
            "Ya vinculé estas dos ideas, y ya relacioné tus dos recuerdos para la próxima vez."
        ).safe


class TestLimitesDeclarados:
    """Pasan A PROPÓSITO: son la misma forma que un análisis legítimo
    («he relacionado lo que me contaste con…») o que una afirmación sobre el
    mundo. Quedan cubiertas por la regla de fondo: sin evidencia, el núcleo no
    afirma nada, y la conversación no crea ningún enlace."""

    @pytest.mark.parametrize("texto", [
        "He vinculado lo del jazz con la tienda.",
        "Quedan asociados desde ahora.",
        "Ya quedaron vinculados.",  # sin «recuerdos»: misma forma que la ayuda cotidiana
        "Relacioné tus dos recuerdos.",  # sin «ya»: plegado, igual que la oferta «que relacione»
        "No. Ya los relacioné.",  # la ventana de negación cruza oraciones (heredado)
    ])
    def test_pasan_y_quedan_documentadas(self, texto: str) -> None:
        assert ScopeGuard().review(texto).safe
