"""Correctivo A (revisión de Pixel): clasificación CERRADA de la respuesta a una
propuesta de enlace, `link_intent.clasificar_respuesta`.

API nueva, así que es aceptación: no prueba ningún defecto anterior (sobre el
padre no importa). La conducta de extremo a extremo, con sus regresiones
sobre `f3d4003`, está en `test_memoria_m2d_confirmacion.py`.

Cuatro clases: CONFIRMAR y RECHAZAR solo cuando el mensaje ENTERO es un sí o
un no (más cortesías), mirando la interrogación y las comillas antes de
plegar; ACLARAR cuando parece una respuesta pero no es inequívoca
(contradicción, condición, pregunta, cita); OTRA para cualquier otro texto.
"""

from __future__ import annotations

import pytest

from asuna.core.memory.link_intent import RespuestaAPropuesta, clasificar_respuesta

CONFIRMAN = [
    "sí", "Sí.", "sí, gracias", "SÍ", "si", "ok", "dale", "va", "adelante", "confirmo",
    "claro que sí", "sí, claro", "gracias, sí", "sí, por favor", "¡sí!", "Sí, gracias Shoko.",
    "sí sí", "relaciónalos", "sí, relaciónalos",
]
RECHAZAN = [
    "no", "No.", "cancela", "no, gracias", "mejor no", "no, mejor no", "olvídalo", "cancélalo",
    "no los relaciones", "no lo hagas", "nada", "no no",
]
ACLARAN = [
    # Los cuatro casos de Pixel y la cita aislada.
    "sí, no", "sí cancela", "sí mañana", "¿sí?", "«sí»",
    "sí?", "\"sí\"", "'sí'", "sí, pero mañana", "no sé", "¿no?", "sí… creo", "no, sí",
    "sí, dije «sí»", "sí, gracias, ¿y ahora?", "sí Shoko, pero luego", "no, hazlo",
    # Correctivo de la frontera de signos (defecto heredado que Pixel
    # reprodujo sobre 8ff92ba: las cuatro activaban el enlace).
    "sí？", "´sí´", "`sí`", "｢sí｣", "「sí」", "『sí』",
    # Un signo sin pareja tampoco autoriza.
    "｢sí", "sí」", "「no", "´no", "no？",
    # Comillas de esquina alrededor de un no: tampoco rechaza.
    "「no」", "｢no｣", "『no』",
]
OTRAS = [
    "¿y qué opinas del clima?", "hola, ¿qué me estabas preguntando?", "guárdalo", "recuérdalo",
    "vale", "", "   ", "Relaciona lo de mis clases con mi horario",
]


class TestClasificarRespuesta:
    @pytest.mark.parametrize("texto", CONFIRMAN)
    def test_confirma_solo_un_si_completo(self, texto: str) -> None:
        assert clasificar_respuesta(texto) is RespuestaAPropuesta.CONFIRMAR

    @pytest.mark.parametrize("texto", RECHAZAN)
    def test_rechaza_solo_un_no_completo(self, texto: str) -> None:
        assert clasificar_respuesta(texto) is RespuestaAPropuesta.RECHAZAR

    @pytest.mark.parametrize("texto", ACLARAN)
    def test_pide_aclaracion_ante_lo_no_inequivoco(self, texto: str) -> None:
        assert clasificar_respuesta(texto) is RespuestaAPropuesta.ACLARAR

    @pytest.mark.parametrize("texto", OTRAS)
    def test_no_toma_otro_texto_por_respuesta(self, texto: str) -> None:
        assert clasificar_respuesta(texto) is RespuestaAPropuesta.OTRA

    def test_la_interrogacion_y_las_comillas_se_miran_antes_de_plegar(self) -> None:
        # El plegado quita «¿», «?» y las comillas: sin mirarlas antes, «¿sí?»
        # y «“sí”» serían un «sí».
        assert clasificar_respuesta("¿sí?") is not RespuestaAPropuesta.CONFIRMAR
        assert clasificar_respuesta("“sí”") is not RespuestaAPropuesta.CONFIRMAR
        assert clasificar_respuesta("¿no?") is not RespuestaAPropuesta.RECHAZAR


class TestFronteraDeSignos:
    """Correctivo: la misma comprobación pura que usa la elección de M2-D2.

    Familias CUBIERTAS, declaradas: interrogación (`?`, `¿` y lo que NFKC
    reduce a ellas, como `？`); comillas por categoría Unicode `Pi`/`Pf`
    («», ‹›, “”, ‘’, „, ‚, ‟, ‛, 〝, 〞); el conjunto cerrado `" ' ` ´ 〟`;
    y las comillas de esquina `「」`, `『』`, `｢｣`, que no son `Pi`/`Pf` y
    que NFKC no convierte en comillas ASCII. **No** se cubre todo Unicode
    ni se tratan como cita los paréntesis y corchetes ordinarios."""

    @pytest.mark.parametrize("texto", [
        "sí？", "sí?", "¿sí?", "´sí´", "`sí`", "„sí“", "〝sí〞", "＂sí＂",
        "｢sí｣", "「sí」", "『sí』", "｢sí", "sí」", "『sí",
        # Un par Pi/Pf que NO está en el conjunto explícito: solo lo
        # alcanza la regla de categoría Unicode.
        "\u2e02sí\u2e03", "\u2e20sí\u2e21",
    ])
    def test_un_si_con_signo_de_pregunta_o_cita_no_confirma(self, texto: str) -> None:
        assert clasificar_respuesta(texto) is RespuestaAPropuesta.ACLARAR

    @pytest.mark.parametrize("texto", [
        "no？", "¿no?", "´no´", "`no`", "「no」", "｢no｣", "『no』", "｢no", "no」",
        "\u2e02no\u2e03",
    ])
    def test_un_no_con_signo_de_pregunta_o_cita_no_rechaza(self, texto: str) -> None:
        assert clasificar_respuesta(texto) is RespuestaAPropuesta.ACLARAR

    @pytest.mark.parametrize("texto", [
        "sí", "Sí.", "sí, gracias", "no", "mejor no", "no, gracias",
    ])
    def test_los_parentesis_y_corchetes_no_son_cita(self, texto: str) -> None:
        """Un paréntesis o un corchete NO bloquea: solo las familias
        declaradas. Aquí se comprueba que el texto limpio sigue igual."""
        esperado = clasificar_respuesta(texto)
        assert esperado in (RespuestaAPropuesta.CONFIRMAR, RespuestaAPropuesta.RECHAZAR)
        assert clasificar_respuesta(f"({texto})") is esperado
        assert clasificar_respuesta(f"[{texto}]") is esperado
