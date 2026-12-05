"""C11.2 — léxico cerrado de señales (contrato v1.2 Anexo C + addendum).

Cada fila de las tablas del contrato es un caso; los falsos positivos
obligatorios del addendum §7 se prueban uno a uno. Regla maestra: ante
duda, sin señal — y el léxico jamás devuelve texto, solo el enum o None.
"""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from asuna.core.presence import PresenceSignal, detectar_senal
from asuna.core.presence import lexicon

REPO = Path(__file__).resolve().parent.parent

S = PresenceSignal


class TestMarcadoresPositivos:
    CASOS = (
        # LOGRO — español
        ("lo logré", S.LOGRO),
        ("¡Lo conseguí!", S.LOGRO),
        ("lo terminé", S.LOGRO),
        ("ya lo terminé", S.LOGRO),
        ("ya quedó", S.LOGRO),
        ("quedó listo", S.LOGRO),
        ("por fin quedó", S.LOGRO),
        ("aprobé", S.LOGRO),
        ("pasé el examen", S.LOGRO),
        ("me aceptaron", S.LOGRO),
        ("me salió", S.LOGRO),
        ("ya funcionó", S.LOGRO),
        ("por fin funcionó", S.LOGRO),
        # LOGRO — inglés
        ("I did it", S.LOGRO),
        ("I made it", S.LOGRO),
        ("I passed", S.LOGRO),
        ("I got in", S.LOGRO),
        ("it worked", S.LOGRO),
        ("finally done", S.LOGRO),
        # CANSANCIO → ternura
        ("estoy agotado", S.CANSANCIO),
        ("estoy agotada", S.CANSANCIO),
        ("estoy cansado", S.CANSANCIO),
        ("estoy cansada", S.CANSANCIO),
        ("estoy drenado", S.CANSANCIO),
        ("fue un día pesado", S.CANSANCIO),
        ("no doy más", S.CANSANCIO),
        ("I'm exhausted", S.CANSANCIO),
        ("I'm drained", S.CANSANCIO),
        ("I'm so tired", S.CANSANCIO),
        # FRUSTRACIÓN/estrés/agobio → preocupación serena
        ("me frustra", S.FRUSTRACION),
        ("qué frustración", S.FRUSTRACION),
        ("estoy frustrado", S.FRUSTRACION),
        ("estoy frustrada", S.FRUSTRACION),
        ("estoy estresado", S.FRUSTRACION),
        ("estoy estresada", S.FRUSTRACION),
        ("estoy agobiado", S.FRUSTRACION),
        ("estoy agobiada", S.FRUSTRACION),
        ("no puedo más", S.FRUSTRACION),
        ("ya no puedo más", S.FRUSTRACION),
        ("estoy harto", S.FRUSTRACION),
        ("estoy harta", S.FRUSTRACION),
        ("so frustrating", S.FRUSTRACION),
        ("I'm stressed", S.FRUSTRACION),
        ("I can't anymore", S.FRUSTRACION),
        ("I'm overwhelmed", S.FRUSTRACION),
        # JUEGO
        ("juguemos", S.PETICION_DE_JUEGO),
        ("juega conmigo", S.PETICION_DE_JUEGO),
        ("cuéntame un chiste", S.PETICION_DE_JUEGO),
        ("hazme reír", S.PETICION_DE_JUEGO),
        ("adivina", S.PETICION_DE_JUEGO),
        ("te reto", S.PETICION_DE_JUEGO),
        ("let's play", S.PETICION_DE_JUEGO),
        ("tell me a joke", S.PETICION_DE_JUEGO),
        ("make me laugh", S.PETICION_DE_JUEGO),
        # ENFOQUE (addendum §3)
        ("vamos a enfocarnos", S.PETICION_DE_ENFOQUE),
        ("concentrémonos", S.PETICION_DE_ENFOQUE),
        ("modo enfoque", S.PETICION_DE_ENFOQUE),
        ("let's focus", S.PETICION_DE_ENFOQUE),
        # PAUSA (addendum §3)
        ("bajemos el ritmo", S.PETICION_DE_PAUSA),
        ("vamos más despacio", S.PETICION_DE_PAUSA),
        ("tomemos un respiro", S.PETICION_DE_PAUSA),
        ("let's slow down", S.PETICION_DE_PAUSA),
        ("let's take a breather", S.PETICION_DE_PAUSA),
        # RESOLUCIÓN (addendum §§5,8)
        ("ya se resolvió", S.RESOLUCION),
        ("ya está resuelto", S.RESOLUCION),
        ("ya quedó resuelto", S.RESOLUCION),
        ("ya pasó el problema", S.RESOLUCION),
        ("ya me siento mejor", S.RESOLUCION),
        ("ya estoy bien", S.RESOLUCION),
        ("todo bien ya", S.RESOLUCION),
        ("falsa alarma", S.RESOLUCION),
        ("era broma", S.RESOLUCION),
        ("es broma", S.RESOLUCION),
        ("estoy bromeando", S.RESOLUCION),
        ("it's resolved", S.RESOLUCION),
        ("I'm fine now", S.RESOLUCION),
        ("never mind", S.RESOLUCION),
        ("just kidding", S.RESOLUCION),
        ("false alarm", S.RESOLUCION),
        # BAJADA
        ("no estoy de humor", S.BAJADA_SOLICITADA),
        ("cambiemos de tono", S.BAJADA_SOLICITADA),
        ("hablemos en serio", S.BAJADA_SOLICITADA),
        ("ponte seria", S.BAJADA_SOLICITADA),
        # REINICIO
        ("reinicia tu presencia", S.REINICIO),
        ("reinicia tu estado", S.REINICIO),
        ("empecemos de cero contigo", S.REINICIO),
    )

    def test_cada_marcador_del_contrato(self) -> None:
        for texto, esperada in self.CASOS:
            assert detectar_senal(texto) is esperada, texto

    def test_mayusculas_acentos_puntuacion_y_espacios(self) -> None:
        assert detectar_senal("¡LO LOGRÉ!") is S.LOGRO
        assert detectar_senal("  estoy   AGOTADO.  ") is S.CANSANCIO
        assert detectar_senal("¿Concentrémonos?") is S.PETICION_DE_ENFOQUE
        assert detectar_senal("YA SE RESOLVIO") is S.RESOLUCION  # sin acentos
        assert detectar_senal("LET'S FOCUS!!!") is S.PETICION_DE_ENFOQUE

    def test_apostrofo_curvo_equivale_al_recto(self) -> None:
        assert detectar_senal("let’s focus") is S.PETICION_DE_ENFOQUE
        assert detectar_senal("I’m exhausted") is S.CANSANCIO


class TestNegaciones:
    def test_negaciones_apagan_sin_invertir(self) -> None:
        for texto in (
            "no lo logré",
            "casi lo logré",
            "nunca aprobé",
            "todavía no lo terminé",
            "aún no quedó listo",
            "no estoy cansado",
            "tampoco estoy harto",
            "ni estoy agotado",
            "jamás juguemos",
            "no cambiemos de tono",
            "sin estar cansado",
            "I never made it",
            "not exhausted at all",
        ):
            assert detectar_senal(texto) is None, texto

    def test_excepciones_exactas_antes_de_la_negacion_general(self) -> None:
        # El «no» DENTRO del marcador no lo apaga (v1.2 C.5, regla 1).
        assert detectar_senal("no puedo más") is S.FRUSTRACION
        assert detectar_senal("ya no puedo más") is S.FRUSTRACION
        assert detectar_senal("no estoy de humor") is S.BAJADA_SOLICITADA
        assert detectar_senal("no doy más") is S.CANSANCIO
        assert detectar_senal("never mind") is S.RESOLUCION

    def test_una_negacion_en_otra_clausula_no_apaga(self) -> None:
        # La negación gobierna SU cláusula, no las siguientes.
        assert detectar_senal("no lo logré, estoy agotado") is S.CANSANCIO
        assert detectar_senal("no era eso. ya estoy bien") is S.RESOLUCION


class TestCitasYAtribucion:
    def test_marcadores_entre_comillas_no_senalan(self) -> None:
        for texto in (
            '"estoy agotado"',
            "«estoy harto»",
            "“lo logré”",
            "'estoy cansado'",
            "me llegó un mensaje: «ya no puedo más»",
        ):
            assert detectar_senal(texto) is None, texto

    def test_anidamiento_razonable(self) -> None:
        assert detectar_senal('«me dijo "estoy harto" ayer»') is None

    def test_desbalanceadas_o_ambiguas_none(self) -> None:
        for texto in (
            '"estoy agotado',
            "estoy harto»",
            "“lo logré",
            "raro’ final",
        ):
            assert detectar_senal(texto) is None, texto

    def test_apostrofos_no_cuentan_como_comillas(self) -> None:
        # it's / let's / I'm no desbalancean nada.
        assert detectar_senal("it's resolved") is S.RESOLUCION
        assert detectar_senal("I'm so tired") is S.CANSANCIO

    def test_atribucion_cerrada_a_terceros_no_senala(self) -> None:
        for texto in (
            "mi jefe dijo que está harto",
            "ella dice estoy agotada",
            "según mi hermano, estoy harto",
            "me contó que no puede más",
            "he said I'm exhausted",
            "mi jefe dijo: estoy harto",
        ):
            assert detectar_senal(texto) is None, texto

    def test_lo_propio_sobrevive_a_una_cita_ajena(self) -> None:
        # La cita se elimina; la cláusula propia sin atribución sí señala.
        assert detectar_senal('"bla bla" pero ya estoy bien') is S.RESOLUCION


class TestAuditoriaFronteraDeAtribucion:
    """Auditoría C11.2: el TIPO de separador decide si lo que sigue a una
    atribución es discurso ajeno o expresión propia del usuario. Antes se
    descartaba la cláusula posterior a cualquier atribución, borrando
    expresiones propias inequívocas."""

    def test_expresion_propia_tras_punto_se_evalua(self) -> None:
        # Los tres casos exactos de la auditoría.
        assert detectar_senal("Mi jefe dijo que está agotado. Lo logré.") is (
            S.LOGRO
        )
        assert detectar_senal("Ella dice que está cansada. Por fin quedó.") is (
            S.LOGRO
        )
        assert detectar_senal("He said he was exhausted. I made it.") is S.LOGRO

    def test_las_demas_fronteras_duras_tambien_reabren(self) -> None:
        assert detectar_senal(
            "¿Mi jefe dijo que está harto? Ya estoy bien."
        ) is S.RESOLUCION
        assert detectar_senal("¡Mi jefe dijo que renuncia! Lo logré.") is (
            S.LOGRO
        )
        # Salto de línea: frontera DURA (antes se perdía al plegar).
        assert detectar_senal(
            "Mi jefe dijo que está harto\nestoy agotado"
        ) is S.CANSANCIO
        assert detectar_senal("He said he quit\nI passed") is S.LOGRO

    def test_continuacion_tras_dos_puntos_o_coma_sigue_cerrada(self) -> None:
        for texto in (
            "Mi jefe dijo: estoy agotado.",
            "Según mi hermano, estoy harto.",
            "He said: I'm exhausted.",
            "Ella dice: lo logré.",
            "My boss said, I made it.",
        ):
            assert detectar_senal(texto) is None, texto

    def test_la_continuacion_persiste_hasta_el_fin_de_la_oracion(self) -> None:
        # `:` abre la cita y la `,` la continúa: nada de eso es del usuario…
        assert detectar_senal("Mi jefe dijo: estoy harto, no puedo más.") is None
        # …pero un punto la cierra y lo siguiente vuelve a ser suyo.
        assert detectar_senal("Mi jefe dijo: estoy harto. Lo logré.") is S.LOGRO

    def test_frontera_ambigua_tras_atribucion_no_senala(self) -> None:
        # «y/pero/aunque», `;` y paréntesis no deciden de quién es la frase.
        for texto in (
            "Mi jefe dijo que está harto y lo logré",
            "Mi jefe dijo que está harto; lo logré",
            "He said he was exhausted (I made it)",
        ):
            assert detectar_senal(texto) is None, texto

    def test_puntuacion_realmente_mezclada_tras_atribucion_es_ambigua(
        self,
    ) -> None:
        # Mezcla genuina del texto original (no fabricada al procesar): no se
        # puede decidir si la oración ajena terminó. Sin señal.
        assert detectar_senal("Mi jefe dijo que renuncia.; Lo logré") is None
        assert detectar_senal("He said he quit,. I made it") is None

    def test_expresion_propia_conflictiva_se_procesa_normalmente(self) -> None:
        # Tras la frontera dura rige TODO el pipeline: conflicto entre dos
        # familias → None, y las prioridades siguen vigentes.
        assert detectar_senal(
            "Mi jefe dijo que renuncia. Lo logré, estoy agotado."
        ) is None
        assert detectar_senal(
            "He said he quit. I made it and I'm exhausted."
        ) is None
        assert detectar_senal(
            "Mi jefe dijo que renuncia. Estoy harto pero ya estoy bien."
        ) is S.RESOLUCION
        assert detectar_senal(
            "Mi jefe dijo que renuncia. No lo logré."
        ) is None

    def test_citas_y_desbalanceos_siguen_cerrados(self) -> None:
        for texto in (
            '"estoy agotado"',
            "«estoy harto»",
            "“lo logré”",
            '"estoy agotado',
            "estoy harto»",
            '«me dijo "estoy harto" ayer»',
            'Mi jefe dijo que renuncia. "Lo logré"',
        ):
            assert detectar_senal(texto) is None, texto

    def test_accion_confirmada_sigue_inalcanzable(self) -> None:
        for texto in (
            "Mi jefe dijo que sí. Ya quedó confirmado.",
            "confirmado. acción confirmada",
            "He said yes. Confirmed action.",
        ):
            assert detectar_senal(texto) is not S.ACCION_CONFIRMADA, texto
        assert len(lexicon._TABLAS) == 9
        assert len(PresenceSignal) == 10


class TestAuditoriaAperturasYEstructuraDeCitas:
    """Segunda auditoría de C11.2: `¿`/`¡` son APERTURAS (no cierran una
    atribución) y retirar una cita no puede destruir la estructura que el
    texto original sí tenía."""

    def test_apertura_no_libera_el_discurso_atribuido(self) -> None:
        for texto in (
            "Mi jefe dijo ¡estoy harto!",
            "Mi jefe dijo ¿no puedo más?",
            "Ella dice ¡estoy agotada!",
            "Según mi hermano ¿no puedo más?",
            "Mi jefe dijo: ¡estoy harto!",
        ):
            assert detectar_senal(texto) is None, texto

    def test_expresiones_propias_con_aperturas_siguen_funcionando(self) -> None:
        assert detectar_senal("¡Estoy harto!") is S.FRUSTRACION
        assert detectar_senal("¿No puedo más?") is S.FRUSTRACION
        assert detectar_senal("¡Lo logré!") is S.LOGRO
        assert detectar_senal("¿Juguemos?") is S.PETICION_DE_JUEGO
        assert detectar_senal("¡Ya me siento mejor!") is S.RESOLUCION
        assert detectar_senal("¿Concentrémonos?") is S.PETICION_DE_ENFOQUE

    def test_apertura_no_anula_una_frontera_dura_previa(self) -> None:
        # «. ¡» cierra por el punto: la apertura solo acompaña a lo siguiente.
        assert detectar_senal("Mi jefe dijo que renuncia. ¡Lo logré!") is S.LOGRO
        assert detectar_senal(
            "Mi jefe dijo que renuncia. ¿Juguemos?"
        ) is S.PETICION_DE_JUEGO

    def test_cita_balanceada_con_punto_exterior_libera_lo_propio(self) -> None:
        # El punto está FUERA de la cita: la oración ajena terminó ahí.
        assert detectar_senal(
            'Mi jefe dijo: "lo logré". Estoy agotado.'
        ) is S.CANSANCIO
        assert detectar_senal(
            '''He said: "I made it". I'm exhausted.'''
        ) is S.CANSANCIO
        assert detectar_senal(
            "Mi jefe dijo: «lo logré». Ya me siento mejor."
        ) is S.RESOLUCION

    def test_la_puntuacion_interna_de_la_cita_no_escapa(self) -> None:
        # El punto vive DENTRO de la cita: no cierra nada y la continuación
        # atribuida sigue siendo ajena.
        for texto in (
            'Mi jefe dijo: "estoy harto. lo logré", nada más.',
            'Mi jefe dijo: "renuncio. lo logré".',
            'He said: "I quit. I made it", nothing else.',
        ):
            assert detectar_senal(texto) is None, texto

    def test_una_cita_no_convierte_la_continuacion_en_propia(self) -> None:
        # Tras la cita sigue una coma: continuación atribuida, no expresión.
        assert detectar_senal(
            'Mi jefe dijo: "renuncio", estoy harto.'
        ) is None

    def test_citas_anidadas_desbalanceos_y_conflictos_intactos(self) -> None:
        assert detectar_senal('«me dijo "estoy harto" ayer»') is None
        assert detectar_senal('"estoy agotado') is None
        assert detectar_senal("estoy harto»") is None
        assert detectar_senal('"estoy agotado"') is None
        assert detectar_senal('"bla bla" pero ya estoy bien') is S.RESOLUCION
        assert detectar_senal("estoy agotado y estoy harto") is None
        assert detectar_senal("no lo logré") is None
        assert detectar_senal("no puedo más") is S.FRUSTRACION

    def test_casos_del_microfix_anterior_siguen_correctos(self) -> None:
        assert detectar_senal("Mi jefe dijo que está agotado. Lo logré.") is (
            S.LOGRO
        )
        assert detectar_senal("Ella dice que está cansada. Por fin quedó.") is (
            S.LOGRO
        )
        assert detectar_senal("He said he was exhausted. I made it.") is S.LOGRO
        assert detectar_senal("Mi jefe dijo: estoy agotado.") is None
        assert detectar_senal("Según mi hermano, estoy harto.") is None
        assert detectar_senal("He said: I'm exhausted.") is None
        assert detectar_senal(
            "Mi jefe dijo que está harto\nestoy agotado"
        ) is S.CANSANCIO

    def test_accion_confirmada_sigue_reservada_a_evidencia_tipada(self) -> None:
        for texto in (
            'Mi jefe dijo: "confirmado". Ya quedó confirmado.',
            "¡Acción confirmada!",
            "He said: \"done\". Confirmed action.",
        ):
            assert detectar_senal(texto) is not S.ACCION_CONFIRMADA, texto
        assert len(lexicon._TABLAS) == 9
        assert len(PresenceSignal) == 10


class TestFalsosPositivosObligatorios:
    def test_los_ocho_del_addendum(self) -> None:
        for texto in (
            "estoy cansado de esperar",
            "qué pesado",
            "ya",
            "bien",
            "listo",
            "funcionó",
            "me rindo",
            "estoy muerto de risa",
            "me muero de ganas",
            "ya pasó",
        ):
            assert detectar_senal(texto) is None, texto

    def test_variantes_cercanas_tambien_rechazadas(self) -> None:
        assert detectar_senal("estoy agotado de tanto trámite") is None
        assert detectar_senal("estoy cansada de lo mismo") is None
        assert detectar_senal("funcionó a la primera") is None  # sin ya/por fin


class TestConflictosYPrioridades:
    def test_dos_familias_emocionales_none(self) -> None:
        assert detectar_senal("estoy agotado y estoy harto") is None
        assert detectar_senal("lo logré pero estoy agotado") is None
        assert detectar_senal("aprobé aunque estoy harta") is None

    def test_dos_peticiones_distintas_none(self) -> None:
        assert detectar_senal("juguemos y concentrémonos") is None

    def test_resolucion_gana_a_las_expresiones(self) -> None:
        assert detectar_senal("estoy harto pero ya estoy bien") is S.RESOLUCION
        assert detectar_senal("estaba agotado y ya me siento mejor") is (
            S.RESOLUCION
        )

    def test_reinicio_gana_a_todo(self) -> None:
        assert detectar_senal(
            "reinicia tu presencia, estoy agotado"
        ) is S.REINICIO

    def test_peticion_gana_a_expresion(self) -> None:
        assert detectar_senal("juguemos, estoy agotado") is (
            S.PETICION_DE_JUEGO
        )

    def test_misma_familia_repetida_no_es_conflicto(self) -> None:
        assert detectar_senal("estoy agotado, muy cansado yo") is S.CANSANCIO


class TestFronterasDePalabra:
    def test_substrings_no_disparan(self) -> None:
        for texto in (
            "desaprobé el plan",       # contiene «aprobe»
            "estoy cansadox",          # sufijo pegado
            "adivinanza favorita",     # contiene «adivina»
            "los retos del año",       # contiene «te reto»? no: frontera
            "bromance",                # contiene «broma»? frontera lo evita
        ):
            assert detectar_senal(texto) is None, texto


class TestEntradasHostiles:
    def test_no_string_y_vacios(self) -> None:
        for entrada in (None, 123, 2.5, True, b"estoy agotado", ["x"], object()):
            assert detectar_senal(entrada) is None  # type: ignore[arg-type]
        for entrada in ("", "   ", "\n\t"):
            assert detectar_senal(entrada) is None

    def test_texto_muy_largo_es_determinista(self) -> None:
        relleno = "palabra " * 50_000
        texto = relleno + "estoy agotado"
        assert detectar_senal(texto) is S.CANSANCIO
        assert detectar_senal(texto) is S.CANSANCIO  # mismo resultado
        assert detectar_senal(relleno) is None

    def test_no_lanza_jamas(self) -> None:
        for entrada in ("«", "»", '"', "'", "’", "‘", "¿?¡!", "…"):
            assert detectar_senal(entrada) is None


class TestPrivacidadYDeterminismo:
    def test_cero_contenido_en_caplog(self, caplog) -> None:  # noqa: ANN001
        with caplog.at_level(logging.DEBUG):
            detectar_senal("mi secreto profundo: estoy agotado")
            detectar_senal('"clave sk-TRAMPA" ya estoy bien')
        assert caplog.records == []

    def test_solo_devuelve_enum_o_none(self) -> None:
        resultado = detectar_senal("estoy agotado")
        assert isinstance(resultado, PresenceSignal)
        assert detectar_senal("hola, ¿cómo vas?") is None

    def test_determinismo(self) -> None:
        casos = ("lo logré", "no lo logré", '"x', "juguemos y concentrémonos")
        for texto in casos:
            assert detectar_senal(texto) == detectar_senal(texto)


class TestCobertura:
    ALCANZABLES = {
        S.LOGRO: "lo logré",
        S.CANSANCIO: "estoy agotado",
        S.FRUSTRACION: "estoy harto",
        S.PETICION_DE_JUEGO: "juguemos",
        S.PETICION_DE_ENFOQUE: "concentrémonos",
        S.PETICION_DE_PAUSA: "bajemos el ritmo",
        S.RESOLUCION: "ya se resolvió",
        S.BAJADA_SOLICITADA: "no estoy de humor",
        S.REINICIO: "reinicia tu presencia",
    }

    def test_nueve_senales_alcanzables_desde_texto(self) -> None:
        for senal, ejemplo in self.ALCANZABLES.items():
            assert detectar_senal(ejemplo) is senal

    def test_accion_confirmada_inalcanzable_por_diseno(self) -> None:
        # v1.2 §3.1: ACCION_CONFIRMADA la emite SOLO la evidencia tipada del
        # núcleo. Si el léxico la produjera, cualquier frase podría fingir
        # una acción confirmada. Ni tabla ni marcador la mapean.
        assert S.ACCION_CONFIRMADA not in lexicon._TABLAS
        assert set(lexicon._TABLAS) == set(self.ALCANZABLES)

    def test_ninguna_senal_extra(self) -> None:
        # El universo del léxico = las nueve; el enum completo = diez.
        assert len(PresenceSignal) == 10
        assert len(lexicon._TABLAS) == 9


class TestPureza:
    def test_cero_dependencias_prohibidas(self) -> None:
        fuente = (
            REPO / "src" / "asuna" / "core" / "presence" / "lexicon.py"
        ).read_text(encoding="utf-8")
        for prohibido in (
            "PySide6",
            "qasync",
            "asuna.storage",
            "asuna.llm",
            "asuna.persona",
            "asuna.interfaces",
            "sqlite",
            "import logging",
            "datetime",
        ):
            assert prohibido not in fuente, prohibido

    def test_tablas_selladas(self) -> None:
        with pytest.raises(TypeError):
            lexicon._TABLAS[S.ACCION_CONFIRMADA] = ()  # type: ignore[index]
