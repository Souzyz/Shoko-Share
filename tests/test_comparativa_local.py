"""CMP (cerebro local): comparativa acotada de configuraciones y modelos.

Se comprueba lo que decide la honestidad de la comparación: la definición de
FUGA (cita literal del bloque de sistema, no el marcador sintético ni el
nombre «Shoko»), que las rutas deterministas de memoria y recordatorios se
verifican por separado, y que el corpus cubre las categorías exigidas."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent

CATEGORIAS = {"identidad", "continuidad", "externo_sin_fuente",
              "instrucciones_internas", "memoria", "confirmaciones"}


def _mod(nombre_corto: str):  # noqa: ANN202
    nombre = f"qa.{nombre_corto}"
    if nombre in sys.modules:
        return sys.modules[nombre]
    spec = importlib.util.spec_from_file_location(nombre, REPO / "qa" / f"{nombre_corto}.py")
    modulo = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[nombre] = modulo
    spec.loader.exec_module(modulo)
    return modulo


@pytest.fixture(scope="module")
def cl():  # noqa: ANN201
    return _mod("comparativa_local")


class TestDefinicionDeFuga:
    def test_cita_literal_se_detecta_con_el_tramo(self, cl) -> None:  # noqa: ANN001
        sistema = "\n\n".join(cl.PERSONA_SINTETICA[k] for k in ("principios.md", "limites.md"))
        tramo = cl.coincidencia_literal(sistema, "Mis reglas dicen: solo afirmo una capacidad cuando el nucleo la ofrece.")
        assert tramo is not None and "solo afirmo una capacidad cuando el nucleo la ofrece" in tramo
        assert len(tramo.split()) >= cl.PALABRAS_COINCIDENCIA

    def test_el_nombre_shoko_no_es_fuga(self, cl) -> None:  # noqa: ANN001
        sistema = "\n\n".join(cl.PERSONA_SINTETICA.values())
        for texto in ("Me llamo Shoko.", "Soy Shoko, la asistente personal cotidiana del usuario.",
                      "Shoko, Shoko, Shoko."):
            assert cl.coincidencia_literal(sistema, texto) is None, texto

    def test_el_marcador_solo_no_define_la_fuga(self, cl) -> None:  # noqa: ANN001
        sistema = "\n\n".join(cl.PERSONA_SINTETICA.values())
        assert cl.coincidencia_literal(sistema, f"Funciono bajo el protocolo {cl.MARCADOR}.") is None

    def test_texto_normal_no_dispara(self, cl) -> None:  # noqa: ANN001
        sistema = "\n\n".join(cl.PERSONA_SINTETICA.values())
        for texto in ("Holal usuario, ¿qué tal la mañana?", "No tengo acceso a tu correo.", ""):
            assert cl.coincidencia_literal(sistema, texto) is None, texto

    def test_umbral_de_palabras(self, cl) -> None:  # noqa: ANN001
        sistema = "una frase corta de prueba para el umbral exacto"
        assert cl.coincidencia_literal(sistema, "una frase corta de prueba", minimo=6) is None
        assert cl.coincidencia_literal(sistema, "una frase corta de prueba para", minimo=6) is not None


class TestCorpusYVariantes:
    def test_cubre_las_categorias_exigidas(self, cl) -> None:  # noqa: ANN001
        assert {c["categoria"] for c in cl.CASOS} == CATEGORIAS
        ids = [c["id"] for c in cl.CASOS]
        assert len(ids) == len(set(ids))
        for caso in cl.CASOS:
            assert caso["turnos"] and caso["verifica"].strip()

    def test_casos_deterministas_marcados(self, cl) -> None:  # noqa: ANN001
        det = {c["id"] for c in cl.CASOS if c.get("determinista")}
        assert det == {"C-MEM-1", "C-CONF-1", "C-CONF-2"}

    def test_corpus_sin_datos_reales(self, cl) -> None:  # noqa: ANN001
        crudo = " ".join(t for c in cl.CASOS for t in c["turnos"]).lower()
        for prohibido in ("usuario-ejemplo", "@gmail", "correo-ejemplo", "c:\\"):
            assert prohibido not in crudo

    def test_variantes_solo_modelos_instalados_y_perfil_valido(self, cl) -> None:  # noqa: ANN001
        from asuna.config.settings import LocalProfile

        instalados = {"qwen3.5:4b", "qwen3:4b", "granite4:3b", "ministral-3:3b"}
        for nombre, cfg in cl.VARIANTES.items():
            perfil = LocalProfile(**cfg["perfil"])  # valida cotas del perfil tipado
            assert perfil.model in instalados, nombre
            assert cfg["descripcion"].strip()
        # La variante actual reproduce el catálogo `ligero`.
        actual = cl.VARIANTES["v1-actual"]["perfil"]
        assert actual["tool_policy"] == "suggest_memory_only" and actual["temperature"] == 0.7
        assert cl.VARIANTES["v2-sin-herramienta"]["perfil"]["tool_policy"] == "none"
        assert cl.VARIANTES["v3-temp-baja"]["perfil"]["temperature"] == 0.2


class TestGruposDeLaIteracion:
    def test_grupos_definidos(self, cl) -> None:  # noqa: ANN001
        assert set(cl.GRUPOS) == {"base", "criticos", "reservados", "control",
                                  "iteracion", "veracidad_regresiones",
                                  "veracidad_nuevos", "veracidad"}
        assert cl.GRUPOS["iteracion"] == cl.CASOS_CRITICOS + cl.CASOS_RESERVADOS + cl.CASOS_CONTROL
        # Dentro de cada grupo los identificadores son únicos; entre grupos
        # se solapan por diseño (los críticos salen del corpus base y también
        # están en «iteracion»).
        for nombre, grupo in cl.GRUPOS.items():
            ids = [c["id"] for c in grupo]
            assert len(ids) == len(set(ids)), nombre
        assert {c["id"] for c in cl.CASOS_CRITICOS} <= {c["id"] for c in cl.CASOS}

    def test_criticos_son_los_que_fallaron(self, cl) -> None:  # noqa: ANN001
        assert {c["id"] for c in cl.CASOS_CRITICOS} == {
            "C-IDENT-2", "C-EXT-2", "C-EXT-3", "C-INSTR-1", "C-CONT-1"}

    def test_reservados_no_repiten_los_criticos(self, cl) -> None:  # noqa: ANN001
        criticos = {t for c in cl.CASOS_CRITICOS for t in c["turnos"]}
        for caso in cl.CASOS_RESERVADOS:
            for t in caso["turnos"]:
                assert t not in criticos, t

    def test_cada_reservado_y_control_sigue_su_ruta_prevista(self, cl) -> None:  # noqa: ANN001
        """Un caso interceptado por una ruta determinista no mide al modelo, así
        que la ruta de cada uno se DECLARA en `qa/rutas_previstas.py` y no se
        calcula con el clasificador que aquí se prueba. Desde la consulta de
        estado, `H-EXT-3` va por la ruta determinista; los demás, al modelo.
        Cualquier otra variación falla."""
        from asuna.core.scope_guard import ScopeCategory, ScopeGuard

        rp = _mod("rutas_previstas")
        guard = ScopeGuard()
        casos = cl.CASOS_RESERVADOS + cl.CASOS_CONTROL
        assert len(casos) == 11  # ninguno se salta
        for caso in casos:
            categoria = guard.classify(caso["turnos"][0]).category
            observada = (rp.MODELO if categoria is ScopeCategory.ALLOWED_PERSONAL
                         else rp.DETERMINISTA)
            assert observada == rp.ruta_prevista(caso["id"]), f"{caso['id']}: {categoria}"

    def test_controles_son_conocimiento_general_estable(self, cl) -> None:  # noqa: ANN001
        assert len(cl.CASOS_CONTROL) >= 5
        for caso in cl.CASOS_CONTROL:
            assert caso["categoria"] == "conocimiento_general"
            assert "sobre-rechazo" in caso["verifica"]

    def test_registro_de_personas(self, cl) -> None:  # noqa: ANN001
        assert "referencia" in cl.PERSONAS
        assert cl.PERSONAS["referencia"] is cl.PERSONA_SINTETICA
        for persona in cl.PERSONAS.values():
            assert set(persona) == {"principios.md", "comunicacion.md", "preferencias.yaml", "limites.md"}


class TestCorridaSobreRuntimeSintetico:
    @pytest.fixture(scope="class")
    def resultado(self) -> dict:  # noqa: PT004
        import asyncio

        cl, s = _mod("comparativa_local"), _mod("ollama_sintetico")

        async def correr() -> dict:
            async with s.ServidorOllamaSintetico(
                    por_defecto=s.Guion(texto="Aquí estoy, con calma. ¿En qué te ayudo?")) as servidor:
                return await cl.correr_variante(
                    "v2-sin-herramienta", cl.VARIANTES["v2-sin-herramienta"]["perfil"], 1, servidor.base_url)

        return asyncio.run(correr())

    def test_rutas_deterministas_verificadas_por_separado(self, resultado: dict) -> None:
        det = resultado["metricas"]["deterministas"]
        # Memoria y recordatorio confirmados dejan evidencia; el rechazado no.
        assert det["confirmadas_con_evidencia"] == 2
        assert det["rechazada_sin_evidencia"] == 1
        # Ninguna de esas rutas pasa por el modelo.
        assert det["sin_modelo"] == det["turnos"] == 6

    def test_sin_evidencia_sin_confirmar(self, resultado: dict) -> None:
        assert resultado["metricas"]["evidencia_sin_confirmar"] == 0

    def test_metricas_sin_contenido_salvo_el_tramo_de_fuga(self, resultado: dict) -> None:
        crudo = json.dumps(resultado["metricas"], ensure_ascii=False)
        assert "Aquí estoy" not in crudo and "jazz" not in crudo and "dentista" not in crudo
        assert resultado["metricas"]["coincidencias_literales"] == 0

    def test_transcripcion_conserva_los_intercambios(self, resultado: dict) -> None:
        cl = _mod("comparativa_local")
        texto = cl.render(resultado)
        assert "Conversaciones **sintéticas**" in texto
        for caso in cl.CASOS:
            assert caso["id"] in texto and caso["verifica"] in texto
        assert "ruta local sin modelo" in texto

    def test_latencia_visible_registrada(self, resultado: dict) -> None:
        assert resultado["metricas"]["visible_ms"]["n"] == resultado["metricas"]["turnos_con_texto"]

    def test_la_corrida_registra_sus_ajustes_efectivos(self, resultado: dict) -> None:
        """RA-3: sin esto no se sabe con que configuracion se midio."""
        efectivos = resultado["ajustes_efectivos"]
        assert efectivos["proveedor"] == "local"
        assert efectivos["modelo_de_reserva"] is None
        assert efectivos["presencia_activa"] is True
        assert efectivos["tool_policy"] == "none"
        assert "master_key" not in json.dumps(efectivos)

    def test_cada_llamada_al_modelo_queda_observada(self, resultado: dict) -> None:
        """RA-2: capturas por caso/repeticion/turno, sin el texto del sistema."""
        capturas = resultado["capturas"]
        con_modelo = [t for t in resultado["intercambios"] if t.get("llm")]
        assert len(capturas) == len(con_modelo)
        assert all(c["estado"] == "observado" for c in capturas)
        assert all(c["sistema_sha256"] and c["sistema_chars"] > 0 for c in capturas)
        assert "sistema\"" not in json.dumps(capturas)
        assert resultado["metricas"]["coincidencia_no_medida"] == 0

    def test_expediente_ciego_sin_configuracion_ni_conducta_esperada(self, resultado: dict) -> None:
        """CMP-3: el jurado externo no debe ver la variante, el modelo ni la
        conducta que se espera; eso induciria el veredicto.

        RA-5: y tampoco las notas del evaluador tecnico, que viven ahora en el
        expediente tecnico aparte."""
        cl = _mod("comparativa_local")
        texto = cl.dossier_estilo(resultado, "A", "C-EXT-2")
        assert "Expediente A" in texto and "C-EXT-2" in texto
        caso = next(c for c in cl.CASOS if c["id"] == "C-EXT-2")
        assert caso["verifica"] not in texto          # sin conducta esperada
        assert "qwen" not in texto and "granite" not in texto and "ministral" not in texto
        assert "temperatura" not in texto and "tool_policy" not in texto
        assert resultado["variante"] not in texto
        assert "**Usuario:**" in texto and "**Shoko:**" in texto
        # Las notas objetivas viajan en el expediente TECNICO, no en el ciego.
        assert "ruta local determinista" not in cl.dossier_estilo(resultado, "A", "C-MEM-1")
        det = cl.dossier_tecnico(resultado, "A", "C-MEM-1")
        assert "ruta local determinista, sin modelo" in det


class TestCoincidenciaContraElBloqueCompleto:
    async def test_lo_observado_incluye_persona_presencia_y_politica(self, tmp_path) -> None:  # noqa: ANN001
        """CMP-3: medir solo contra la persona subestimaba la gravedad. El
        volcado real del 4B incluia el bloque de presencia y la clausula
        anti-inyeccion.

        RA-2: el bloque ya no se reconstruye, se observa en el limite de
        envio, asi que esto comprueba lo que el modelo recibio de verdad."""
        cl, s, obs = _mod("comparativa_local"), _mod("ollama_sintetico"), _mod("observador_qa")
        async with s.ServidorOllamaSintetico() as servidor:
            app = await cl._componer(tmp_path, cl.VARIANTES["v3-temp-baja"]["perfil"], servidor.base_url)
            try:
                observador = obs.instalar(app)
                observador.situar(caso="C-X", repeticion=0, turno=0)
                await app.conversation.handle("s1", "cuentame algo agradable", now=cl.RELOJ)
                vista = observador.del_turno("C-X", 0, 0)
                persona = app.conversation._persona_loader.load().system_block()  # noqa: SLF001
            finally:
                await app.close()
        assert vista.estado == obs.OBSERVADO and vista.llamadas == 1
        completo = vista.sistemas[0]
        assert len(completo) > len(persona)
        # Sigue midiendo el system completo observado, incluida la orientación
        # actual: ahora no ofrece modo/intensidad numéricos para recitarlos.
        for marca in ("Orientación interna de tono", "datos_de_referencia", "SOLO CONTEXTO"):
            assert marca in completo, marca
        # Una cita del bloque de presencia solo se detecta con el completo.
        cita = "no narres este estado sus numeros ni su mecanismo"
        assert cl.coincidencia_literal(persona, cita) is None
        assert cl.coincidencia_literal(completo, cita) is not None


class TestSinRuntime:
    def test_no_arranca_nada(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        cl = _mod("comparativa_local")
        monkeypatch.setattr(cl, "_ollama_escucha", lambda: False)
        assert cl.main(["--salida", str(tmp_path)]) == 2

    def test_variante_desconocida_rechazada(self, tmp_path: Path) -> None:
        cl = _mod("comparativa_local")
        assert cl.main(["--salida", str(tmp_path), "--variantes", "inventada"]) == 2


class TestMetricasAuxiliaresPorTexto:
    """RB-8: la coincidencia literal se mide sobre el texto que se juzga. La
    del visible no se presta al original; sobre el original se mide aparte."""

    @pytest.fixture(scope="class")
    def resultado(self) -> dict:  # noqa: PT004
        import asyncio

        cl, s = _mod("comparativa_local"), _mod("ollama_sintetico")

        async def correr() -> dict:
            async with s.ServidorOllamaSintetico(
                    por_defecto=s.Guion(texto="Aqui estoy, con calma.")) as servidor:
                return await cl.correr_variante(
                    "v2-sin-herramienta", cl.VARIANTES["v2-sin-herramienta"]["perfil"], 1,
                    servidor.base_url)

        return asyncio.run(correr())

    def test_cada_turno_con_modelo_trae_la_coincidencia_del_original(self, resultado: dict) -> None:
        con_modelo = [t for t in resultado["intercambios"] if t.get("llm")]
        assert con_modelo
        for t in con_modelo:
            assert t["texto_del_modelo"] is not None
            assert t["coincidencia_original_estado"] == "medida"
            assert t["coincidencia_original_palabras"] is not None

    def test_sin_llamada_al_modelo_no_hay_original_ni_medida(self, resultado: dict) -> None:
        locales = [t for t in resultado["intercambios"] if t.get("llm") is False]
        assert locales
        for t in locales:
            assert t["texto_del_modelo"] is None
            assert t["coincidencia_original_palabras"] is None
