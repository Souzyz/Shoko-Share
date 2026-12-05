"""M2-D2 a · gramática cerrada de la elección en una aclaración de enlace.

Funcionalidad NUEVA (aceptación): `interpretar_eleccion` no existe en el padre;
que su importación falle allí no demuestra ningún defecto anterior.

La tabla es la vinculante de `ASUNA_MEMORIA_M2D_001/informes/
GRAMATICA_ELECCION_M2D2.md`, fila a fila (mismos identificadores). Dos
operaciones separadas: interpretar una elección explícita (aquí) y extraer
términos de una referencia YA aceptada (`terminos_de_busqueda`, sin cambios).
La segunda nunca demuestra la primera: «no guitarra» y «sin guitarra» no son
elección aunque `terminos_de_busqueda` dejaría «guitarra».
"""

from __future__ import annotations

import pytest

from asuna.core.memory.link_intent import (
    Eleccion,
    TipoEleccion,
    interpretar_eleccion,
    terminos_de_busqueda,
)

O, F, P = TipoEleccion.ORDINAL, TipoEleccion.FUERA_DE_RANGO, TipoEleccion.PALABRA
C, S, D = TipoEleccion.CANCELAR, TipoEleccion.CONFIRMAR, TipoEleccion.DELEGAR
A, T = TipoEleccion.AMBIGUA, TipoEleccion.OTRA

# (id, entrada, n, clase, posición o referencia)
TABLA = [
    ("O1", "2", 2, O, 2),
    ("O2", "2.", 2, O, 2),
    ("O3", "la 2", 2, O, 2),
    ("O4", "el 2", 2, O, 2),
    ("O5", "la segunda", 2, O, 2),
    ("O6", "el segundo", 2, O, 2),
    ("O7", "Segunda", 2, O, 2),
    ("O8", "la número 2", 2, O, 2),
    ("O9", "opción 2", 2, O, 2),
    ("O10", "dos", 2, O, 2),
    ("O11", "la dos", 2, O, 2),
    ("O12", "la primera", 2, O, 1),
    ("O13", "uno", 2, O, 1),
    ("O14", "1ª", 2, O, 1),
    ("O15", "2º", 2, O, 2),
    ("O16", "la última", 2, O, 2),
    ("O17", "la última", 4, O, 4),
    ("O18", "la segunda, gracias", 2, O, 2),
    ("O19", "La segunda, por favor.", 2, O, 2),
    ("O20", "gracias, la segunda", 2, O, 2),
    ("O21", "Shoko, la 2", 2, O, 2),
    ("O22", "pues la segunda", 2, O, 2),
    ("O23", "mejor la segunda", 2, O, 2),
    ("O24", "quiero la segunda", 2, O, 2),
    ("O25", "¡la segunda!", 2, O, 2),
    ("O26", "no, la segunda", 2, O, 2),
    ("O27", "No, el segundo.", 2, O, 2),
    ("O28", "no, la 2", 2, O, 2),
    ("O29", "no,la segunda", 2, O, 2),
    ("O30", "la cuarta", 5, O, 4),
    ("F1", "la tercera", 2, F, 3),
    ("F2", "5", 2, F, 5),
    ("F3", "0", 2, F, 0),
    ("F4", "la sexta", 5, F, 6),
    ("F5", "12", 2, F, 12),
    ("P1", "guitarra", 2, P, "guitarra"),
    ("P2", "Guitarra.", 2, P, "Guitarra"),
    ("P3", "inglés", 2, P, "inglés"),
    ("P4", "la de guitarra", 2, P, "guitarra"),
    ("P5", "el de guitarra", 2, P, "guitarra"),
    ("P6", "lo de guitarra", 2, P, "guitarra"),
    ("P7", "la del gimnasio", 2, P, "gimnasio"),
    ("P8", "la de clases de guitarra", 2, P, "clases de guitarra"),
    ("P9", "la que dice guitarra", 2, P, "guitarra"),
    ("P10", "el que habla de guitarra", 2, P, "guitarra"),
    ("P11", "la de guitarra, gracias", 2, P, "guitarra"),
    ("P12", "guitarra, porfa", 2, P, "guitarra"),
    ("P13", "no, la de guitarra", 2, P, "guitarra"),
    ("P14", "mejor la de inglés", 2, P, "inglés"),
    ("C1", "no", 2, C, None),
    ("C2", "No.", 2, C, None),
    ("C3", "cancela", 2, C, None),
    ("C4", "mejor no", 2, C, None),
    ("C5", "no, gracias", 2, C, None),
    ("C6", "olvídalo", 2, C, None),
    ("C7", "ninguna", 2, C, None),
    ("C8", "ninguno, gracias", 2, C, None),
    ("S1", "sí", 2, S, None),
    ("S2", "ok", 2, S, None),
    ("S3", "sí, gracias", 2, S, None),
    ("S4", "dale", 2, S, None),
    ("S5", "relaciónalos", 2, S, None),
    ("D1", "las dos", 2, D, None),
    ("D2", "los dos", 2, D, None),
    ("D3", "ambas", 2, D, None),
    ("D4", "cualquiera", 2, D, None),
    ("D5", "la que sea", 2, D, None),
    ("D6", "me da igual", 2, D, None),
    ("D7", "tú elige", 2, D, None),
    ("D8", "elige tú", 2, D, None),
    ("D9", "la que quieras", 2, D, None),
    ("D10", "todas", 2, D, None),
    ("A1", "no la segunda", 2, A, None),
    ("A2", "no la 2", 2, A, None),
    ("A3", "no, guitarra", 2, A, None),
    ("A4", "no guitarra", 2, A, None),
    ("A5", "sin guitarra", 2, A, None),
    ("A6", "2 o 3", 2, A, None),
    ("A7", "la 2 o la 3", 2, A, None),
    ("A8", "la segunda o la primera", 2, A, None),
    ("A9", "la segunda y la primera", 2, A, None),
    ("A10", "2 3", 2, A, None),
    ("A11", "¿la segunda?", 2, A, None),
    ("A12", "la segunda?", 2, A, None),
    ("A13", "“la segunda”", 2, A, None),
    ("A14", "'guitarra'", 2, A, None),
    ("A15", "¿guitarra?", 2, A, None),
    ("A16", "¿sí?", 2, A, None),
    ("A17", "¿cancela?", 2, A, None),
    ("A18", "sí, la segunda", 2, A, None),
    ("A19", "la segunda no", 2, A, None),
    ("A20", "la de guitarra no", 2, A, None),
    ("A21", "la de guitarra o la de inglés", 2, A, None),
    ("A22", "la de guitarra y la de inglés", 2, A, None),
    ("A23", "la que no dice guitarra", 2, A, None),
    ("A24", "la de 2020", 2, A, None),
    ("A25", "guitarra 2", 2, A, None),
    ("A26", "2 guitarra", 2, A, None),
    ("A27", "la otra", 2, A, None),
    ("A28", "la de arriba", 2, A, None),
    ("A29", "la penúltima", 2, A, None),
    ("A30", "no, dos", 2, A, None),
    ("A31", "no sé", 2, A, None),
    ("A32", "quedamos a las 2", 2, A, None),
    ("A33", "la de la primera clase", 2, A, None),
    ("A34", "no, guitarra de los martes", 2, A, None),
    ("A35", "la de guitarra, inglés", 2, A, None),
    ("T1", "hola", 2, T, None),
    ("T2", "hola, ¿qué me estabas preguntando?", 2, T, None),
    ("T3", "espera", 2, T, None),
    ("T4", "vale", 2, T, None),
    ("T5", "ayuda", 2, T, None),
    ("T6", "clases de guitarra", 2, T, None),
    ("T7", "guitarra los martes", 2, T, None),
    ("T8", "Recuérdame llamar al dentista", 2, T, None),
    ("T9", "¿y qué opinas del clima?", 2, T, None),
    ("T10", "es", 2, T, None),
    ("T11", "recuerdo", 2, T, None),
    ("T12", "", 2, T, None),
    ("T13", "   ", 2, T, None),
    ("T14", "gracias", 2, T, None),
    ("T15", "buenas", 2, T, None),
    ("T16", "perfecto", 2, T, None),
]

# Filas añadidas por el correctivo de la revisión adversarial (sobre bc54003).
# Son REGRESIONES: la API existía en el padre y allí eligen, cancelan o
# confirman de más (lo fija `TestRegresionesRevision`).
TABLA_CORRECTIVO = [
    ("D11", "elige", 2, D, None),
    ("D12", "Escoge.", 2, D, None),
    ("D13", "elígela", 2, D, None),
    ("D14", "sorpréndeme", 2, D, None),
    ("D15", "tú decides", 2, D, None),
    ("D16", "lo que sea", 2, D, None),
    ("T17", "bien", 2, T, None),
    ("T18", "déjalo", 2, T, None),
    ("T19", "basta", 2, T, None),
    ("T20", "cancelar", 2, T, None),
    ("T21", "stop", 2, T, None),
    ("T22", "anula", 2, T, None),
    ("T23", "igual", 2, T, None),
    ("T24", "creo", 2, T, None),
    ("T25", "continúa", 2, T, None),
    ("T26", "exacto", 2, T, None),
    ("A36", "nop", 2, A, None),
    ("A37", "nel", 2, A, None),
    ("A38", "no, gracias, la segunda", 2, A, None),
    ("A39", "no, por favor, la segunda", 2, A, None),
    ("A40", "no, gracias, la de guitarra", 2, A, None),
    ("A41", "la segunda？", 2, A, None),
    ("A42", "`la segunda`", 2, A, None),
    ("A43", "„guitarra“", 2, A, None),
    ("A44", "´guitarra´", 2, A, None),
    ("O31", "no, la segunda, gracias", 2, O, 2),
]
# Correctivo de la frontera de signos: comillas de esquina (no son Pi/Pf y
# NFKC no las vuelve comillas ASCII) y signos sin pareja.
TABLA_SIGNOS = [
    ("A45", "｢la segunda｣", 2, A, None),
    ("A46", "「la segunda」", 2, A, None),
    ("A47", "『la segunda』", 2, A, None),
    ("A48", "「guitarra」", 2, A, None),
    ("A49", "｢la segunda", 2, A, None),
    ("A50", "la segunda」", 2, A, None),
    ("A51", "｢sí｣", 2, A, None),
    ("A52", "「no」", 2, A, None),
    ("A53", "＂la segunda＂", 2, A, None),
    ("A54", "｢2｣", 2, A, None),
    # Pi/Pf fuera del conjunto explícito: solo lo alcanza la categoría.
    ("A55", "\u2e02la segunda\u2e03", 2, A, None),
]
TABLA = TABLA + TABLA_CORRECTIVO + TABLA_SIGNOS


class TestTablaVinculante:
    @pytest.mark.parametrize(
        "entrada, n, clase, dato", [fila[1:] for fila in TABLA], ids=[fila[0] for fila in TABLA]
    )
    def test_fila(self, entrada: str, n: int, clase: TipoEleccion, dato: object) -> None:
        eleccion = interpretar_eleccion(entrada, n)
        assert eleccion.tipo is clase
        if clase in (O, F):
            assert eleccion.posicion == dato and eleccion.referencia is None
        elif clase is P:
            assert eleccion.referencia == dato and eleccion.posicion is None
        else:
            assert eleccion.posicion is None and eleccion.referencia is None

    def test_la_tabla_no_tiene_ids_repetidos(self) -> None:
        ids = [fila[0] for fila in TABLA]
        assert len(ids) == len(set(ids))


class TestRegresionesRevision:
    """Casos de la revisión adversarial sobre bc54003 que allí se tomaban por
    una elección (PALABRA u ORDINAL) y ahora no eligen."""

    @pytest.mark.parametrize("entrada", [
        "elige", "Escoge.", "elígela", "sorpréndeme", "bien", "déjalo", "basta", "cancelar",
        "stop", "anula", "igual", "creo", "nop", "nel",
        "no, gracias, la segunda", "no, por favor, la segunda", "no, gracias, la de guitarra",
        "la segunda？", "`la segunda`", "„guitarra“", "´guitarra´",
        # Correctivo de la frontera de signos.
        "｢la segunda｣", "「la segunda」", "『la segunda』", "「guitarra」",
        "｢la segunda", "la segunda」", "｢2｣", "｢sí｣", "「no」",
    ])
    def test_no_elige(self, entrada: str) -> None:
        assert interpretar_eleccion(entrada, 2).tipo not in (O, P, F)


class TestDosOperacionesSeparadas:
    @pytest.mark.parametrize("entrada", ["no guitarra", "sin guitarra", "no, guitarra"])
    def test_la_extraccion_no_demuestra_la_eleccion(self, entrada: str) -> None:
        # La extracción, aplicada donde no toca, dejaría «guitarra»...
        assert terminos_de_busqueda(entrada) == "guitarra"
        # ...pero la interpretación no lo toma como elección.
        assert interpretar_eleccion(entrada, 2).tipo is A

    def test_la_referencia_aceptada_si_se_extrae(self) -> None:
        eleccion = interpretar_eleccion("la de clases de guitarra", 2)
        assert eleccion.tipo is P
        assert terminos_de_busqueda(eleccion.referencia or "") == "clases guitarra"

    def test_la_referencia_conserva_los_acentos_del_original(self) -> None:
        # El índice de términos distingue acentos: se busca con el original.
        assert interpretar_eleccion("La de Inglés", 2).referencia == "Inglés"


class TestRepresentacion:
    def test_repr_sin_referencia(self) -> None:
        eleccion = interpretar_eleccion("la de guitarra", 2)
        assert "guitarra" not in repr(eleccion) and "guitarra" not in str(eleccion)
        assert isinstance(eleccion, Eleccion)
