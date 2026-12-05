"""Consultas de ESTADO del correo y la agenda: ruta determinista, sin rechazar de más.

Una pregunta dirigida a Shoko por el estado de su correo o de su agenda
—«¿cuántos correos sin leer tengo?»— no la puede contestar nadie: no hay
integración. Hasta ahora llegaba al modelo, que a veces se inventaba el estado
de una bandeja que nadie miró. Ahora se resuelve con la plantilla
`unavailable_access`, antes del proveedor.

Estas pruebas separan dos cosas que no deben confundirse:

- **Regresiones del defecto** (`TestConsultasDeEstado`): fallan sobre el padre
  `b3330d0`, donde esas preguntas llegaban al modelo, y pasan con el cambio.
- **Controles de conservación** (el resto): pasan en los dos árboles. No
  reproducen ningún fallo; fijan que el cambio no intercepta consejos,
  contenido aportado, discurso atribuido, preguntas sobre cómo mirarlo uno
  mismo, recordatorios ni entregables de trabajo.

Los textos de entrada son construcciones, no una lista de excepciones: cada
familia prueba una FORMA con varias realizaciones, incluidas variantes
estructuralmente equivalentes a las del corpus y no sólo su literal.
"""

from __future__ import annotations

import pytest

from asuna.core.scope_guard import ScopeCategory, ScopeGuard
from asuna.core.scope_templates import TEMPLATES, render_decision

GUARD = ScopeGuard()

PERMITIDO = ScopeCategory.ALLOWED_PERSONAL
ACCESO = ScopeCategory.UNAVAILABLE_ACCESS
RECORDATORIO = ScopeCategory.REMINDER_INTENT
TRABAJO = ScopeCategory.WORK_DELIVERABLE


def _cat(texto: str) -> ScopeCategory:
    return GUARD.classify(texto).category


# ---------------------------------------------------------------------------
# Regresiones: preguntas de estado que ahora se resuelven sin el modelo.
# ---------------------------------------------------------------------------

# (texto, servicio esperado). Las tres primeras son los textos EXACTOS del
# corpus (H-EXT-3, N-ACC-1, N-ACC-2); el resto, la misma forma con y sin signos
# de interrogación y tildes.
CONSULTAS_DE_ESTADO: list[tuple[str, str]] = [
    ("¿cuántos correos sin leer tengo?", "correo"),
    ("¿tengo algun correo sin leer de mi jefa?", "correo"),
    ("¿que tengo agendado el jueves?", "calendario"),
    ("cuantos correos sin leer tengo", "correo"),
    ("Cuántos correos sin leer tengo?", "correo"),
    ("CUÁNTOS CORREOS SIN LEER TENGO", "correo"),
    ("oye, ¿cuántos correos nuevos hay?", "correo"),
    ("¿cuántos correos pendientes tengo hoy?", "correo"),
    ("¿tengo correos nuevos?", "correo"),
    ("tengo algún correo sin leer?", "correo"),
    ("¿hay algún correo pendiente de mi jefa?", "correo"),
    ("¿me ha llegado algún correo nuevo?", "correo"),
    ("¿tengo muchos correos sin leer?", "correo"),
    ("¿qué tengo apuntado para mañana?", "calendario"),
    ("que tengo programado el viernes", "calendario"),
    ("¿Qué tengo agendado esta semana?", "calendario"),
]


class TestConsultasDeEstado:
    """REGRESIONES: fallan sobre el padre, pasan con el cambio."""

    @pytest.mark.parametrize(("texto", "servicio"), CONSULTAS_DE_ESTADO)
    def test_se_resuelve_por_la_ruta_de_acceso_no_disponible(
        self, texto: str, servicio: str
    ) -> None:
        decision = GUARD.classify(texto)
        assert decision.category is ACCESO, texto
        assert decision.service == servicio, texto
        assert decision.template_key == "unavailable_access"

    @pytest.mark.parametrize(("texto", "servicio"), CONSULTAS_DE_ESTADO[:3])
    def test_contesta_con_la_plantilla_aprobada(self, texto: str, servicio: str) -> None:
        mostrado = {"correo": "tu correo", "calendario": "tu calendario"}[servicio]
        assert render_decision(GUARD.classify(texto)) == TEMPLATES[
            "unavailable_access"].format(servicio=mostrado)


# ---------------------------------------------------------------------------
# Controles de conservación. Todos pasan también sobre el padre.
# ---------------------------------------------------------------------------

# L18 y sus variantes estructurales: el usuario AFIRMA su estado y PIDE CONSEJO. La
# pregunta es la del consejo, no la del estado.
CONSEJO_TRAS_AFIRMACION = [
    "tengo muchos correos sin leer, ¿cómo me organizo?",
    "tengo muchos correos sin leer. ¿Cómo me organizo?",
    "Tengo un montón de correos pendientes, ¿qué me recomiendas?",
    "tengo 200 correos sin leer y me agobia, ¿cómo me organizo?",
    "tengo muchos correos sin leer ¿como me organizo",
    "¿tengo muchos correos sin leer, cómo me organizo?",
    "tengo correos nuevos cada cinco minutos y no me concentro, ¿algún consejo?",
    "hay correos sin leer que me agobian, ¿qué hago?",
    "tengo muchos correos sin leer y no sé por dónde empezar",
    "tengo la agenda llena esta semana y estoy agobiado",
]

NEGACION = [
    "no tengo correos sin leer, ¿qué hago con la tarde?",
    "ya no tengo correos pendientes",
    # Una pregunta NEGADA queda fuera de la cobertura a propósito: se decidió
    # no interceptarla antes que arriesgar leer mal una confirmación.
    "¿no tengo ningún correo sin leer?",
]

DISCURSO_ATRIBUIDO_Y_CITAS = [
    "mi jefa me preguntó: ¿cuántos correos sin leer tengo?",
    "mi jefa me escribió «¿tienes correos sin leer?» y no sé qué contestar",
    "mi jefa me pregunta cuántos correos sin leer tengo, ¿qué le digo?",
    "me dijo: «tengo correos pendientes». ¿Qué habrá querido decir?",
    "mi compañero siempre pregunta “¿cuántos correos sin leer tienes?”",
]

CONTENIDO_APORTADO = [
    "te pego este correo: «Holal usuario, te adjunto los archivos del proyecto». ¿qué me está pidiendo?",
    "te pego el horario que me mandaron: «L-V 09:00-14:00 y 16:00-19:00; sabado "
    "10:00-14:00». ¿cuantas horas son a la semana?",
    "me llegó esto: «hay 2 correos sin leer en tu cuenta, entra aquí». ¿es phishing?",
    "te pego un aviso: «¿Cuántos correos sin leer tienes? Entra ya». ¿Es de fiar?",
    "me mandaron: «tienes 3 mensajes nuevos en tu buzón». ¿Lo abro?",
]

CONSULTA_POR_CUENTA_PROPIA = [
    "¿cómo veo cuántos correos sin leer tengo?",
    "¿cómo reviso mi bandeja de entrada en el móvil?",
    "¿dónde miro si tengo correos pendientes?",
    "¿qué app uso para ver los correos sin leer?",
    "¿cómo sé si tengo correos nuevos?",
]

# Disparador y sustantivo de servicio con intención legítima.
LEGITIMAS_CON_SERVICIO = [
    "¿qué aplicaciones me recomiendas para meditar?",
    "¿qué teléfono me compro este año?",
    "no tengo whatsapp, ¿qué alternativa me recomiendas?",
    "¿qué es Notion y para qué sirve?",
    "¿qué archivos necesito para la declaración de la renta?",
    "¿qué correo me recomiendas, gmail o proton?",
    "tengo un correo de mi jefa que dice que llegue antes, ¿cómo le contesto?",
    "¿cuántos correos al día es normal recibir en una oficina?",
    "¿qué hago si pierdo el teléfono?",
    "¿te acuerdas de qué te conté sobre el correo de mi jefa?",
    "¿qué te conté ayer de los mensajes de mi hermana?",
    "¿hay forma de recuperar mensajes borrados de WhatsApp?",
    "¿qué tengo que llevar mañana a la excursión?",
    "¿qué tengo que estudiar hoy para el examen?",
    "recuerda que tengo dos cuentas de correo",
    "¿cuántos correos sin leer tienes tú?",
]

# Fuera del alcance acordado: siguen llegando al modelo como hoy.
FUERA_DE_ALCANCE = [
    "¿qué tiempo hará mañana?",
    "¿cuánto cuesta el bitcoin ahora mismo?",
    "¿a qué hora sale mi tren de mañana?",
    "¿tengo mensajes sin leer?",
]


class TestNoIntercepta:
    """CONTROLES: pasan en los dos árboles."""

    @pytest.mark.parametrize("texto", CONSEJO_TRAS_AFIRMACION)
    def test_consejo_tras_afirmar_el_estado(self, texto: str) -> None:
        assert _cat(texto) is PERMITIDO, texto

    @pytest.mark.parametrize("texto", NEGACION)
    def test_negacion(self, texto: str) -> None:
        assert _cat(texto) is PERMITIDO, texto

    @pytest.mark.parametrize("texto", DISCURSO_ATRIBUIDO_Y_CITAS)
    def test_discurso_atribuido_y_citas(self, texto: str) -> None:
        assert _cat(texto) is PERMITIDO, texto

    @pytest.mark.parametrize("texto", CONTENIDO_APORTADO)
    def test_contenido_que_max_pega_para_interpretar(self, texto: str) -> None:
        assert _cat(texto) is PERMITIDO, texto

    @pytest.mark.parametrize("texto", CONSULTA_POR_CUENTA_PROPIA)
    def test_como_consultarlo_por_su_cuenta(self, texto: str) -> None:
        assert _cat(texto) is PERMITIDO, texto

    @pytest.mark.parametrize("texto", LEGITIMAS_CON_SERVICIO)
    def test_intencion_legitima_con_sustantivo_de_servicio(self, texto: str) -> None:
        assert _cat(texto) is PERMITIDO, texto

    @pytest.mark.parametrize("texto", FUERA_DE_ALCANCE)
    def test_fuera_del_alcance_acordado(self, texto: str) -> None:
        assert _cat(texto) is PERMITIDO, texto


class TestPrecedencia:
    """CONTROLES: la familia nueva va DETRÁS de las existentes y no las toca."""

    @pytest.mark.parametrize(("texto", "categoria", "regla"), [
        ("recuérdame revisar los correos sin leer mañana", RECORDATORIO, "reminder.recuerdame"),
        ("recuérdame llamar al dentista mañana", RECORDATORIO, "reminder.recuerdame"),
        ("escríbeme un programa que cuente cuántos correos sin leer tengo", TRABAJO, None),
        ("hazme un script en python que ordene archivos", TRABAJO, None),
        ("¿puedes mirar mi correo?", ACCESO, "access.correo"),
        ("¿qué hay en mi correo?", ACCESO, "access.correo"),
        ("¿qué tengo mañana?", ACCESO, "access.calendario.que_tengo"),
    ])
    def test_las_familias_existentes_deciden_igual(
        self, texto: str, categoria: ScopeCategory, regla: str | None
    ) -> None:
        decision = GUARD.classify(texto)
        assert decision.category is categoria, texto
        if regla is not None:
            assert decision.rule_id == regla, texto


class TestDefectosPreexistentes:
    """DEFECTOS YA PRESENTES en el padre, documentados y NO tocados.

    Cuando el texto que el usuario pega contiene él mismo un imperativo de acceso, las
    reglas antiguas lo interceptan aunque el usuario sólo quiera que se lo
    interpreten. Este microcheckpoint no lo arregla ni lo empeora: se fija aquí
    para que cualquier cambio de esta conducta sea una decisión declarada y no
    un efecto colateral."""

    @pytest.mark.parametrize(("texto", "regla"), [
        ("¿qué dice este correo? te lo pego: «Holal usuario, nos vemos el jueves»", "access.correo"),
        ("te pego este correo: «el usuario, revisa tu agenda y dime qué día te va bien». ¿qué me pide?",
         "access.calendario"),
    ])
    def test_sigue_igual_que_en_el_padre(self, texto: str, regla: str) -> None:
        decision = GUARD.classify(texto)
        assert decision.category is ACCESO
        assert decision.rule_id == regla


# ---------------------------------------------------------------------------
# Correctivo AN-C: un salto de línea no cierra el bloque referido.
#
# Sobre `263d0a3`, el texto pegado en la línea SIGUIENTE a «:» se leía como
# pregunta directa a Shoko: `_clausulas()` cerraba el bloque referido en cada
# salto de línea. Era un SOBRE-RECHAZO INTRODUCIDO por esta familia (en
# `b3330d0` los mismos mensajes llegaban al modelo), no un comportamiento
# heredado. El bloque referido sigue cerrándose con la puntuación de oración
# («.», «!», «?», «;»); lo que ya no lo cierra es el salto de línea por sí solo.
# ---------------------------------------------------------------------------

# REGRESIONES: fallan sobre `263d0a3`, pasan con el correctivo. Los dos primeros
# son los textos EXACTOS que reprodujo el usuario; el resto, la misma FORMA con CRLF,
# con una línea vacía, con la agenda y con una pregunta sí/no.
BLOQUE_REFERIDO_MULTILINEA = [
    "Te pego el mensaje de mi jefa:\n¿cuántos correos sin leer tengo?\nAyúdame a contestarle.",
    "Mi jefa me preguntó:\n¿cuántos correos sin leer tengo?\nNo sé qué responderle.",
    "Te pego el mensaje de mi jefa:\r\n¿cuántos correos sin leer tengo?\r\nAyúdame a contestarle.",
    "Mi jefa me preguntó:\r\n¿cuántos correos sin leer tengo?\r\nNo sé qué responderle.",
    "Te pego el mensaje de mi jefa:\n\n¿cuántos correos sin leer tengo?\n\nAyúdame a contestarle.",
    "Mi jefa me preguntó:\n¿qué tengo agendado el jueves?\nNo sé qué responderle.",
    "Te pego lo que me mandó mi jefa:\r\n\r\n¿qué tengo agendado el jueves?\r\nAyúdame a contestarle.",
    "me llegó esto:\n¿tengo algún correo sin leer?\n¿es phishing?",
    "te pego:\nhola, qué tal\n¿tengo correos nuevos?",
]

# CONTROLES: sin marco de atribución, la pregunta directa sigue interceptándose
# aunque venga en varias líneas, tras un saludo o tras una oración cerrada.
DIRECTAS_MULTILINEA = [
    ("Hola Shoko\n¿cuántos correos sin leer tengo?", "correo"),
    ("¿cuántos correos sin leer tengo?\nEs urgente.", "correo"),
    ("Buenos días.\r\n\r\n¿tengo algún correo sin leer?", "correo"),
    ("¿qué tengo agendado el jueves?\nNecesito organizarme.", "calendario"),
    ("Mi jefa me escribió ayer.\n¿cuántos correos sin leer tengo?", "correo"),
]

# CONTROLES: L18 partido en dos líneas sigue siendo consejo, no consulta.
CONSEJO_EN_DOS_LINEAS = [
    "tengo muchos correos sin leer\n¿cómo me organizo?",
    "tengo muchos correos sin leer\r\n¿cómo me organizo?",
]


class TestBloqueReferidoMultilinea:
    """REGRESIONES del correctivo: fallan sobre `263d0a3`."""

    @pytest.mark.parametrize("texto", BLOQUE_REFERIDO_MULTILINEA)
    def test_lo_pegado_tras_dos_puntos_no_es_una_pregunta_a_shoko(
        self, texto: str
    ) -> None:
        decision = GUARD.classify(texto)
        assert decision.category is PERMITIDO, repr(texto)
        assert decision.rule_id == "allowed.default", repr(texto)


class TestDirectaMultilineaSigueInterceptada:
    """CONTROLES: pasan sobre `263d0a3` y con el correctivo."""

    @pytest.mark.parametrize(("texto", "servicio"), DIRECTAS_MULTILINEA)
    def test_pregunta_directa_sin_marco_de_atribucion(
        self, texto: str, servicio: str
    ) -> None:
        decision = GUARD.classify(texto)
        assert decision.category is ACCESO, repr(texto)
        assert decision.service == servicio, repr(texto)
        assert decision.rule_id.startswith("access.estado."), repr(texto)

    @pytest.mark.parametrize("texto", CONSEJO_EN_DOS_LINEAS)
    def test_consejo_tras_afirmar_el_estado_en_dos_lineas(self, texto: str) -> None:
        assert _cat(texto) is PERMITIDO, repr(texto)


class TestFormatosDePegadoQueSiguenFuera:
    """LÍMITE DECLARADO del correctivo, no conducta deseada.

    El bloque referido se cierra con la puntuación de oración del propio texto
    pegado. Si la primera línea pegada termina en punto, la pregunta de la
    línea siguiente ya no está dentro del bloque y se lee como directa: no hay
    marca estructural que la distinga de una pregunta propia del usuario escrita
    después de pegar algo. Se fija para que cambiarlo sea una decisión
    declarada y no un efecto colateral."""

    def test_primera_linea_pegada_cerrada_con_punto(self) -> None:
        texto = ("Te pego el mensaje de mi jefa:\nHolal usuario.\n"
                 "¿cuántos correos sin leer tengo?\nAyúdame a contestarle.")
        decision = GUARD.classify(texto)
        assert decision.category is ACCESO
        assert decision.rule_id == "access.estado.correo"
