"""M2-D c · detección determinista de peticiones explícitas de relacionar.

Aceptación de un módulo NUEVO (`asuna.core.memory.link_intent`): sobre el
padre no existe, y eso no demuestra ningún defecto anterior.

La detección solo mira el texto del usuario y reconoce una gramática CERRADA por
cláusulas (la misma estructura que `UNAVAILABLE_ACCESS`: fuera citas, partida
por puntuación de oración, sin el bloque referido tras «:»). No es
comprensión general del lenguaje: lo que no encaja sigue a la conversación
normal. Detectar no autoriza nada: después hay que resolver los dos recuerdos
bajo la puerta y el usuario tiene que confirmar la propuesta.
"""

from __future__ import annotations

import pytest

from asuna.core.memory.link_intent import (
    MAX_CLAUSE_CHARS,
    PeticionDeEnlace,
    TipoPeticionEnlace,
    detectar_enlace,
    terminos_de_busqueda,
)

REL = TipoPeticionEnlace.RELACIONAR
SIN = TipoPeticionEnlace.SIN_REFERENCIAS
VARIAS = TipoPeticionEnlace.VARIAS
CORTE = TipoPeticionEnlace.CORTE_AMBIGUO
DESV = TipoPeticionEnlace.DESVINCULAR

POSITIVOS = [
    # (id, texto, tipo, a, b)
    ("P1", "Relaciona lo de mis clases con mi horario de trabajo.", REL, "mis clases", "mi horario de trabajo"),
    ("P2", "Eso de estudiar por las mañanas está relacionado con mi horario.", REL,
     "estudiar por las mañanas", "mi horario"),
    ("P3", "Quiero vincular estos dos recuerdos.", SIN, None, None),
    ("P4", "Conecta lo del jazz con la tienda de discos, porfa", REL, "jazz", "la tienda de discos"),
    ("P5", "¿Puedes asociar lo de mi hermana con lo del viaje a Oaxaca?", REL, "mi hermana", "viaje a Oaxaca"),
    ("P6", "¿Me relacionas lo del gimnasio con mi rutina de los lunes?", REL, "gimnasio", "mi rutina de los lunes"),
    ("P7", "Oye Shoko, quiero relacionar lo que te conté del viaje con lo de mi pasaporte.", REL,
     "viaje", "mi pasaporte"),
    ("P8", "Asocia lo de la tienda de discos y lo del jazz del sábado", REL,
     "la tienda de discos", "jazz del sábado"),
    ("P9", "Lo del jazz tiene que ver con la tienda de discos", REL, "jazz", "la tienda de discos"),
    ("P10", "Lo del jazz y lo de la tienda de discos están relacionados.", REL, "jazz", "la tienda de discos"),
    ("P11", "Relaciona en tu memoria mis clases con mi horario", REL, "mis clases", "mi horario"),
    ("P12", "Relaciónalos.", SIN, None, None),
    ("P13", "Relaciona lo de cenar con mi hermana con lo de la pizzería", REL,
     "cenar con mi hermana", "la pizzería"),
    ("P14", "Relaciona lo de salir con Ana con mi agenda con Luis", CORTE, None, None),
    ("P15", "Relaciona lo de mis clases con mi horario. Relaciona lo del jazz con la tienda.", VARIAS, None, None),
    ("P16", "Desvincula lo del jazz de la tienda de discos.", DESV, None, None),
    ("P17", "Quita la relación entre lo del jazz y lo de la tienda", DESV, None, None),
    ("P18", "Ya no relaciones lo del jazz con la tienda", DESV, None, None),
    ("P19", "Necesito ligar lo de la renta con mi calendario de pagos", REL,
     "la renta", "mi calendario de pagos"),
    ("P20", "Enlaza el recuerdo del concierto con lo de mis amigos de la prepa", REL,
     "concierto", "mis amigos de la prepa"),
    ("P21", "Relaciona eso con lo de mi horario", SIN, None, None),
    ("P22", "Lo de mis clases de guitarra va ligado a mi horario de la tarde, relaciónalos", REL,
     "mis clases de guitarra", "mi horario de la tarde"),
]

NEGATIVOS = [
    ("N1", "No relaciones lo de mis clases con mi horario."),
    ("N2", "¿Cómo funcionan las relaciones entre recuerdos?"),
    ("N3", "¿Puedes relacionar recuerdos?"),
    ("N4", 'Mi amigo me dijo: "relaciona lo del jazz con la tienda".'),
    ("N5", "Mi terapeuta dice que relacione lo de mis clases con mi horario."),
    ("N6", "Si relacionara lo de mis clases con mi horario, ¿qué pasaría?"),
    ("N7", "Relaciona la Revolución Francesa con la Ilustración."),
    ("N8", "Hoy estudié en la mañana y luego me fui al trabajo."),
    ("N9", "¿Lo del jazz está relacionado con la tienda?"),
    ("N10", "Eso de estudiar por las mañanas no está relacionado con mi horario."),
    ("N11", "Recuerda que lo de mis clases está relacionado con mi horario."),
    ("N12", "¿Relacionaste lo del jazz con la tienda?"),
    ("N13", "Relaciona estas dos ideas en un ensayo."),
    ("N14", "Recuérdame relacionar lo del jazz con la tienda mañana."),
    ("N15", "Hoy me fue bien. Eso de estudiar por las mañanas está relacionado con mi horario. Estoy cansado."),
    ("N16", "Lo de mi jefe no tiene que ver con mi horario."),
    ("N17", "Desconecta el wifi."),
    ("N18", "La película está relacionada con el libro."),
    ("N19", "Oye: relaciona lo del jazz con la tienda."),
    ("N20", "Relaciona «lo del jazz» con «la tienda»."),
    ("N21", ""),
    # «juntar/unir» también piden sumar o fusionar: fuera del léxico.
    ("N22", "Junta lo de la tienda de discos y lo del jazz del sábado"),
]


def _plano(p: PeticionDeEnlace | None) -> tuple:
    return (None,) if p is None else (p.tipo, p.a, p.b)


class TestGramaticaCerrada:
    @pytest.mark.parametrize("pid, texto, tipo, a, b", POSITIVOS, ids=[p[0] for p in POSITIVOS])
    def test_positivos(self, pid: str, texto: str, tipo: TipoPeticionEnlace, a: str | None, b: str | None) -> None:
        peticion = detectar_enlace(texto)
        assert peticion is not None, pid
        assert (peticion.tipo, peticion.a, peticion.b) == (tipo, a, b), pid

    @pytest.mark.parametrize("nid, texto", NEGATIVOS, ids=[n[0] for n in NEGATIVOS])
    def test_negativos_siguen_a_la_conversacion(self, nid: str, texto: str) -> None:
        assert detectar_enlace(texto) is None, nid


class TestOtrasClausulas:
    def test_una_orden_con_otra_pregunta_se_atiende_y_lo_dice(self) -> None:
        p = detectar_enlace("Relaciona lo de mis clases con mi horario. ¿Qué hora es en Tokio?")
        assert _plano(p) == (REL, "mis clases", "mi horario")
        assert p.otras_clausulas

    def test_las_cortesias_no_cuentan_como_otro_contenido(self) -> None:
        p = detectar_enlace("Hola Shoko. Relaciona lo de mis clases con mi horario. Gracias.")
        assert _plano(p) == (REL, "mis clases", "mi horario")
        assert not p.otras_clausulas

    def test_la_declarativa_sola_con_cortesia_cuenta(self) -> None:
        p = detectar_enlace("Oye. Eso de estudiar por las mañanas está relacionado con mi horario. Gracias")
        assert _plano(p) == (REL, "estudiar por las mañanas", "mi horario")

    def test_una_clausula_demasiado_larga_no_se_analiza(self) -> None:
        relleno = "muy " * (MAX_CLAUSE_CHARS // 4)
        assert detectar_enlace(f"Relaciona lo de mis clases {relleno}con mi horario") is None

    def test_repr_sin_referencias(self) -> None:
        p = detectar_enlace("Relaciona lo de mis clases con mi horario")
        assert "clases" not in repr(p) and "horario" not in repr(p)


class TestLimitesDeLaReferencia:
    """Una referencia es abierta: sin límite, la segunda se tragaba el resto
    del mensaje («…con lo del traje, y dime qué me falta» buscaba el recuerdo
    «traje, y dime qué me falta»). Una coma o «y» + un imperativo cierran la
    referencia; lo demás cuenta como otro contenido (hallazgo de la crítica
    independiente, sobre `01cfe16`)."""

    @pytest.mark.parametrize("texto, a, b", [
        ("Relaciona lo de la boda con lo del traje, y dime qué me falta", "la boda", "traje"),
        ("Relaciona lo de la boda con lo del traje y dime qué me falta", "la boda", "traje"),
        ("Conecta lo de la boda con lo del traje y explícame cómo va eso", "la boda", "traje"),
    ])
    def test_la_referencia_termina_y_lo_demas_se_avisa(self, texto: str, a: str, b: str) -> None:
        p = detectar_enlace(texto)
        assert _plano(p) == (REL, a, b)
        assert p.otras_clausulas

    def test_la_cortesia_tras_la_coma_no_es_otro_contenido(self) -> None:
        p = detectar_enlace("Relaciona lo de la boda con lo del traje, porfa")
        assert _plano(p) == (REL, "la boda", "traje") and not p.otras_clausulas

    def test_una_declarativa_con_mas_contenido_es_conversacion(self) -> None:
        assert detectar_enlace("Lo de la boda tiene que ver con lo del traje, y estoy nervioso") is None

    def test_una_coma_dentro_de_la_primera_referencia_no_es_una_orden(self) -> None:
        assert detectar_enlace("Relaciona lo de la boda, la de mi prima, con lo del traje") is None

    @pytest.mark.parametrize("texto", [
        "Junta lo de la boda con lo del traje en un solo recuerdo",
        "Combina lo de la boda con lo del traje",
        "Fusiona lo de la boda y lo del traje",
        # Con un verbo de relacionar, solo la guarda de fusión lo detiene.
        "Relaciona lo de la boda con lo del traje en un solo recuerdo",
    ])
    def test_fusionar_no_es_relacionar(self, texto: str) -> None:
        assert detectar_enlace(texto) is None

    def test_una_declarativa_sin_referencias_sigue_siendo_declarativa(self) -> None:
        # «Lo de eso…» llega a la rama declarativa y no tiene contenido: sigue
        # marcada como declarativa para que la capacidad no responda en local
        # (la versión anterior de esta prueba usaba una entrada que ni llegaba).
        p = detectar_enlace("Lo de eso tiene que ver con lo de mi horario")
        assert p is not None and p.tipo is SIN and p.declarativa


class TestCorrectivoRevisionFinal:
    """Hallazgos de la revisión final independiente sobre `5ded9b2`. Las
    marcadas como regresión fallan allí por conducta; las demás son
    controles que pasan en los dos."""

    @pytest.mark.parametrize("texto", [
        "Hoy estuve pensando mucho. Lo de mi ansiedad tiene que ver con lo del trabajo. "
        "Lo de mi insomnio tiene que ver con lo de mi jefe. No sé qué hacer.",
        "Lo de mi ansiedad tiene que ver con lo del trabajo. Lo de mi insomnio tiene que ver con lo de mi jefe.",
    ])
    def test_varias_afirmaciones_son_conversacion(self, texto: str) -> None:
        assert detectar_enlace(texto) is None

    def test_una_orden_con_una_afirmacion_es_la_orden_mas_otro_contenido(self) -> None:
        p = detectar_enlace("Relaciona lo del jazz con la tienda. Lo de mi jefe tiene que ver con mi estrés, la verdad.")
        assert _plano(p) == (REL, "jazz", "la tienda") and p.otras_clausulas

    @pytest.mark.parametrize("texto", [
        "Separa lo del proyecto en tareas más pequeñas",
        "¿Puedes separar lo de la tarea en pasos?",
        "Elimina la relación de gastos del mes pasado",
        "Desconecta lo del trabajo un rato",
        "Deja de relacionar lo de mi mamá con todo lo que te cuento",
    ])
    def test_peticiones_cotidianas_no_son_desvincular(self, texto: str) -> None:
        p = detectar_enlace(texto)
        assert p is None or p.tipo is not DESV

    @pytest.mark.parametrize("texto", [
        "Mi jefe me escribió esto. ‘Relaciona lo de la factura con lo del proveedor’",
        "'Relaciona lo del jazz con la tienda', eso me dijo mi amigo. ¿Qué habrá querido decir?",
        "Relaciona lo del jazz con la tienda, dice mi terapeuta",
        "Relaciona lo de mis clases con mi horario, no, mejor no",
        "Relaciona lo de mis clases con mi horario. No, mejor no.",
        "Relaciona lo de mis clases con mi horario, pero todavía no",
        "Lo de mi jefe tiene que ver con mi horario o no",
        "Júntalas, porfa",
        "Conéctalos",
        "Junta lo de la renta con lo del súper y dime cuánto es",
    ])
    def test_citas_atribuciones_retractaciones_y_ambiguos_no_son_ordenes(self, texto: str) -> None:
        assert detectar_enlace(texto) is None

    def test_no_lo_olvides_no_es_una_retractacion(self) -> None:
        p = detectar_enlace("Relaciona lo de mis clases con mi horario, no lo olvides")
        assert _plano(p) == (REL, "mis clases", "mi horario") and p.otras_clausulas

    def test_relacionalos_suelto_sigue_pidiendo_cuales(self) -> None:
        assert _plano(detectar_enlace("Relaciónalos")) == (SIN, None, None)

    @pytest.mark.parametrize("texto, fuerte", [
        ("Relaciona mi recuerdo del viaje con lo de mi pasaporte", True),
        ("Relaciona en tu memoria mis clases con mi horario", True),
        ("Relaciona lo que te conté del viaje con mi pasaporte", True),
        ("¿Puedes relacionar lo de la inflación con lo del desempleo?", False),
    ])
    def test_marcador_fuerte(self, texto: str, fuerte: bool) -> None:
        p = detectar_enlace(texto)
        assert p is not None and p.tipo is REL and p.marcador_fuerte is fuerte


class TestTerminosDeBusqueda:
    @pytest.mark.parametrize("referencia, esperado", [
        ("la clase del martes", "clase martes"),
        ("estudiar por las mañanas", "estudiar mañanas"),
        ("mi horario de trabajo", "horario trabajo"),
        ("jazz del sábado", "jazz sábado"),
        ("eso", ""),
        ("los recuerdos de esos temas", ""),
    ])
    def test_quita_palabras_funcionales_y_conserva_acentos(self, referencia: str, esperado: str) -> None:
        assert terminos_de_busqueda(referencia) == esperado
