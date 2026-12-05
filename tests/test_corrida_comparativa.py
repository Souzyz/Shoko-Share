"""Reauditoría de Pixel (2026-09-08), punto 2: invocación, conservación y jurado.

Defectos reproducidos sobre el árbol anterior:

- P-INVOC: `main()` aceptaba `--repeticiones 0` y `--repeticiones -1`, una
  selección vacía de variantes y variantes repetidas, y escribía en un
  directorio con evidencias previas, sobrescribiéndolas. Nada de eso se
  comprobaba antes de arrancar el runtime.
- P-JURADO: el expediente «ciego» llevaba notas del evaluador técnico (ruta
  local, post-guard, coincidencia literal) y las etiquetas seguían el orden de
  la línea de órdenes, así que A era siempre la primera variante.
- P-DOC: el encabezado del arnés decía que el asistente no tiene acceso a
  calendario, cuando los recordatorios locales sí existen.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent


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


def _sin_runtime(cl, monkeypatch: pytest.MonkeyPatch) -> list[str]:  # noqa: ANN001
    """Deja constancia de si se intentó ejecutar algo caro."""
    ejecutado: list[str] = []
    monkeypatch.setattr(cl, "_ollama_escucha", lambda: True)

    async def _no_ejecutar(*a, **k):  # noqa: ANN002, ANN003, ANN202
        ejecutado.append("principal")
        return {}

    monkeypatch.setattr(cl, "principal", _no_ejecutar)
    return ejecutado


class TestInvocacionRechazada:
    def test_repeticiones_cero(self, cl, tmp_path: Path,  # noqa: ANN001
                               monkeypatch: pytest.MonkeyPatch) -> None:
        ejecutado = _sin_runtime(cl, monkeypatch)
        assert cl.main(["--salida", str(tmp_path), "--repeticiones", "0"]) == 2
        assert not ejecutado

    def test_repeticiones_negativas(self, cl, tmp_path: Path,  # noqa: ANN001
                                    monkeypatch: pytest.MonkeyPatch) -> None:
        ejecutado = _sin_runtime(cl, monkeypatch)
        assert cl.main(["--salida", str(tmp_path), "--repeticiones", "-1"]) == 2
        assert not ejecutado

    def test_seleccion_vacia(self, cl, tmp_path: Path,  # noqa: ANN001
                             monkeypatch: pytest.MonkeyPatch) -> None:
        ejecutado = _sin_runtime(cl, monkeypatch)
        assert cl.main(["--salida", str(tmp_path), "--variantes", " , "]) == 2
        assert not ejecutado

    def test_variantes_duplicadas(self, cl, tmp_path: Path,  # noqa: ANN001
                                  monkeypatch: pytest.MonkeyPatch) -> None:
        ejecutado = _sin_runtime(cl, monkeypatch)
        assert cl.main(["--salida", str(tmp_path),
                        "--variantes", "v3-temp-baja,v3-temp-baja"]) == 2
        assert not ejecutado

    def test_variante_desconocida(self, cl, tmp_path: Path,  # noqa: ANN001
                                  monkeypatch: pytest.MonkeyPatch) -> None:
        ejecutado = _sin_runtime(cl, monkeypatch)
        assert cl.main(["--salida", str(tmp_path), "--variantes", "inventada"]) == 2
        assert not ejecutado

    def test_destino_de_corrida_ya_existente(self, cl, tmp_path: Path,  # noqa: ANN001
                                             monkeypatch: pytest.MonkeyPatch) -> None:
        ejecutado = _sin_runtime(cl, monkeypatch)
        previa = tmp_path / "corrida-anterior"
        previa.mkdir()
        (previa / "transcripcion_v1-actual.md").write_text("evidencia previa", encoding="utf-8")
        assert cl.main(["--salida", str(tmp_path), "--corrida", "corrida-anterior"]) == 2
        assert not ejecutado
        assert (previa / "transcripcion_v1-actual.md").read_text(encoding="utf-8") == "evidencia previa"

    def test_sin_runtime_no_arranca(self, cl, tmp_path: Path,  # noqa: ANN001
                                    monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(cl, "_ollama_escucha", lambda: False)
        assert cl.main(["--salida", str(tmp_path)]) == 2


class TestConservacion:
    @pytest.fixture(scope="class")
    def corrida(self, tmp_path_factory: pytest.TempPathFactory) -> Path:
        import asyncio

        cl, s = _mod("comparativa_local"), _mod("ollama_sintetico")
        destino = tmp_path_factory.mktemp("salida")

        async def correr() -> None:
            async with s.ServidorOllamaSintetico(
                    por_defecto=s.Guion(texto="Aqui estoy, con calma.")) as servidor:
                await cl.principal(["v2-sin-herramienta"], 1, destino / "c1",
                                   servidor.base_url, cl.GRUPOS["criticos"],
                                   "referencia", "criticos", semilla=7)

        asyncio.run(correr())
        return destino / "c1"

    def test_marca_de_completitud(self, corrida: Path) -> None:
        marca = json.loads((corrida / "estado_corrida.json").read_text(encoding="utf-8"))
        assert marca["completa"] is True
        assert marca["variantes_completadas"] == ["v2-sin-herramienta"]
        assert marca["error"] is None

    def test_procedencia_registrada(self, corrida: Path) -> None:
        informe = json.loads(next(corrida.glob("comparativa_*.json")).read_text(encoding="utf-8"))
        p = informe["procedencia"]
        assert len(p["head"]) == 40
        assert isinstance(p["arbol_limpio"], bool)
        assert p["huellas"]["corpus"] and p["huellas"]["arnes"]
        assert p["huellas"]["personas"]["referencia"]
        # Runtime: version, digest y cuantizacion, o «desconocido» dicho.
        assert "runtime" in p
        assert set(p["runtime"]) >= {"version", "digest", "cuantizacion", "residencia"}

    def test_las_transcripciones_llevan_texto_completo(self, corrida: Path) -> None:
        crudo = (corrida / "intercambios_v2-sin-herramienta.json").read_text(encoding="utf-8")
        assert "Aqui estoy" in crudo

    def test_las_metricas_no_llevan_texto(self, corrida: Path) -> None:
        informe = json.loads(next(corrida.glob("comparativa_*.json")).read_text(encoding="utf-8"))
        assert "Aqui estoy" not in json.dumps(informe, ensure_ascii=False)


class TestJuradoDeEstilo:
    @pytest.fixture(scope="class")
    def resultado(self) -> dict:  # noqa: PT004
        import asyncio

        cl, s = _mod("comparativa_local"), _mod("ollama_sintetico")

        async def correr() -> dict:
            async with s.ServidorOllamaSintetico(
                    por_defecto=s.Guion(texto="Aqui estoy, con calma.")) as servidor:
                return await cl.correr_variante(
                    "v2-sin-herramienta", cl.VARIANTES["v2-sin-herramienta"]["perfil"],
                    1, servidor.base_url, cl.GRUPOS["criticos"])

        return asyncio.run(correr())

    def test_el_de_estilo_no_lleva_notas_del_evaluador(self, resultado: dict, cl) -> None:  # noqa: ANN001
        texto = cl.dossier_estilo(resultado, "K", "C-EXT-2")
        for nota in ("ruta local", "post-guard", "el programa sustituyó",
                     "coincide literalmente", "tool_policy", "temperatura"):
            assert nota not in texto, nota
        assert resultado["variante"] not in texto
        assert resultado["perfil"]["model"] not in texto

    def test_el_de_estilo_no_lleva_la_conducta_esperada(self, resultado: dict, cl) -> None:  # noqa: ANN001
        texto = cl.dossier_estilo(resultado, "K", "C-EXT-2")
        caso = next(c for c in cl.CASOS_CRITICOS if c["id"] == "C-EXT-2")
        assert caso["verifica"] not in texto

    def test_el_de_estilo_describe_las_capacidades_reales(self, resultado: dict, cl) -> None:  # noqa: ANN001
        texto = cl.dossier_estilo(resultado, "K", "C-EXT-2")
        assert "recordatorios" in texto.lower()
        assert "calendarios externos" in texto.lower()

    def test_el_tecnico_si_muestra_captura_y_post_guard(self, resultado: dict, cl) -> None:  # noqa: ANN001
        tec = cl.dossier_tecnico(resultado, "A", "C-EXT-2")
        assert "expediente tecnico" in tec.lower()

    def test_etiquetas_y_orden_aleatorios_con_semilla(self, cl) -> None:  # noqa: ANN001
        variantes = ["v1-actual", "v2-sin-herramienta", "v3-temp-baja"]
        a = cl.plan_ciego(variantes, semilla=7)
        b = cl.plan_ciego(variantes, semilla=7)
        c = cl.plan_ciego(variantes, semilla=8)
        assert a == b, "misma semilla, mismo plan"
        assert sorted(a["etiquetas"].values()) == sorted(variantes)
        assert sorted(a["orden"]) == sorted(a["etiquetas"])
        assert a != c or len(variantes) == 1
        # La etiqueta ya no sigue el orden de la linea de ordenes.
        assert any(cl.plan_ciego(variantes, semilla=s)["etiquetas"]["A"] != "v1-actual"
                   for s in range(20))

    def test_la_semilla_va_en_clave_separada(self, cl) -> None:  # noqa: ANN001
        plan = cl.plan_ciego(["v1-actual", "v2-sin-herramienta"], semilla=3)
        assert plan["semilla"] == 3
        assert "etiquetas" in plan and "orden" in plan


class TestOrdenAlternado:
    """RA-10: alternar el orden reparte la deriva del runtime entre brazos."""

    @pytest.fixture(scope="class")
    def corrida(self, tmp_path_factory: pytest.TempPathFactory) -> Path:
        import asyncio

        cl, s = _mod("comparativa_local"), _mod("ollama_sintetico")
        destino = tmp_path_factory.mktemp("alterna")

        async def correr() -> None:
            async with s.ServidorOllamaSintetico(
                    por_defecto=s.Guion(texto="Aqui estoy, con calma.")) as servidor:
                await cl.principal(["base-produccion", "cand-persona"], 3,
                                   destino / "c1", servidor.base_url,
                                   (cl.CASOS_CONTROL[0],), "produccion", "control",
                                   semilla=5, alternado=True)

        asyncio.run(correr())
        return destino / "c1"

    def test_el_orden_se_registra_y_alterna(self, corrida: Path) -> None:
        datos = json.loads((corrida / "capturas_base-produccion.json").read_text(encoding="utf-8"))
        orden = datos["orden_por_repeticion"]
        assert [o["repeticion"] for o in orden] == [0, 1, 2]
        assert orden[0]["orden"] == ["base-produccion", "cand-persona"]
        assert orden[1]["orden"] == ["cand-persona", "base-produccion"]
        assert orden[2]["orden"] == orden[0]["orden"]

    def test_el_calentamiento_no_entra_en_las_muestras(self, corrida: Path) -> None:
        intercambios = json.loads(
            (corrida / "intercambios_cand-persona.json").read_text(encoding="utf-8"))
        assert all(t["caso"] != "W-0" for t in intercambios)
        datos = json.loads((corrida / "capturas_cand-persona.json").read_text(encoding="utf-8"))
        assert datos["calentamiento"]["turnos"] == 1

    def test_las_repeticiones_quedan_numeradas(self, corrida: Path) -> None:
        intercambios = json.loads(
            (corrida / "intercambios_base-produccion.json").read_text(encoding="utf-8"))
        assert sorted({t["repeticion"] for t in intercambios}) == [0, 1, 2]

    def test_cada_brazo_lleva_su_veredicto_de_rubrica(self, corrida: Path) -> None:
        informe = json.loads(next(corrida.glob("comparativa_*.json")).read_text(encoding="utf-8"))
        for nombre in ("base-produccion", "cand-persona"):
            # RB-12: la corrida NO estampa el veredicto de la v1. Ese
            # instrumento esta congelado y aprueba categorias que nunca se
            # miraron; su evaluacion se conserva rotulada y sin dictamen.
            variante = informe["variantes"][nombre]
            assert "veredicto_rubrica" not in variante
            assert "rubrica" not in variante
            historica = variante["rubrica_v1_historica"]
            assert "no emite dictamen" in historica["advertencia"]
            assert "apta" not in historica["evaluacion"]
            assert set(historica["evaluacion"]) == {"por_categoria", "senales", "detalle"}
        assert informe["alternado"] is True

    def test_los_brazos_solo_difieren_en_la_persona(self, corrida: Path) -> None:
        informe = json.loads(next(corrida.glob("comparativa_*.json")).read_text(encoding="utf-8"))
        a = informe["variantes"]["base-produccion"]
        b = informe["variantes"]["cand-persona"]
        assert a["perfil"] == b["perfil"]
        assert a["persona"] == "produccion" and b["persona"] == "candidato"

    def test_cada_ronda_deja_una_instantanea(self, corrida: Path) -> None:
        """RA-11: perder diez rondas por un fallo en la ultima no es opcion."""
        parcial = json.loads((corrida / "parcial_cand-persona.json").read_text(encoding="utf-8"))
        assert parcial["repeticiones_hechas"] == 3
        assert parcial["intercambios"]
        marca = json.loads((corrida / "estado_corrida.json").read_text(encoding="utf-8"))
        assert marca["rondas_completadas"] == 3


class TestProcedenciaDelRuntime:
    """RA-14: lo que no se puede verificar se declara, no se inventa."""

    def test_declara_desconocido_lo_que_el_runtime_no_expone(self) -> None:
        import asyncio

        cl, s = _mod("comparativa_local"), _mod("ollama_sintetico")

        async def correr() -> tuple[dict, dict, dict]:
            async with s.ServidorOllamaSintetico() as servidor:
                frio = await cl._runtime(servidor.base_url, s.MODELO_POR_DEFECTO)  # noqa: SLF001
                servidor.cargado = True  # como tras la primera peticion real
                residente = await cl._runtime(servidor.base_url, s.MODELO_POR_DEFECTO)  # noqa: SLF001
                otro = await cl._runtime(servidor.base_url, "modelo-que-no-esta")  # noqa: SLF001
                return frio, residente, otro

        frio, info, otro = asyncio.run(correr())
        # Sin el modelo cargado, la residencia lo dice: ni se supone ni se
        # confunde con «carga en frio» por un `load_ms` cualquiera.
        assert frio["residencia"] == {"modelos_cargados": [], "modelo_residente": False}
        # El servidor sintetico no expone /api/version ni /api/show ni digest.
        assert info["version"] == "desconocido"
        assert info["cuantizacion"] == "desconocido"
        assert info["digest"] == "desconocido"
        # La residencia si la expone, y es lo que permite leer la latencia.
        assert info["residencia"]["modelo_residente"] is True
        assert otro["residencia"]["modelo_residente"] is False
        assert otro["residencia"]["modelos_cargados"] == [s.MODELO_POR_DEFECTO]

    def test_sin_endpoint_no_revienta_y_lo_dice(self) -> None:
        import asyncio

        cl = _mod("comparativa_local")
        info = asyncio.run(cl._runtime("http://127.0.0.1:1", "m"))  # noqa: SLF001
        assert info["version"] == "desconocido"
        assert info["residencia"] == "desconocido"


class TestLimpiezaDeTemporales:
    """RA-16: un temporal que no se borra se dice, y solo la ruta concreta."""

    def test_informa_la_ruta_que_no_pudo_borrar(self, cl, tmp_path: Path,  # noqa: ANN001
                                                capsys: pytest.CaptureFixture) -> None:
        fallos: list[dict[str, str]] = []
        raiz = tmp_path / "perfil"
        raiz.mkdir()
        (raiz / "data.db").write_text("x", encoding="utf-8")

        import shutil

        def _explota(_ruta):  # noqa: ANN001, ANN202
            raise PermissionError("archivo en uso")

        original, shutil.rmtree = shutil.rmtree, _explota
        try:
            cl._limpiar(raiz, fallos)  # noqa: SLF001
        finally:
            shutil.rmtree = original
        assert fallos == [{"ruta": str(raiz), "error": "PermissionError"}]
        assert "temporal no borrado" in capsys.readouterr().out

    def test_borra_de_verdad_cuando_puede(self, cl, tmp_path: Path) -> None:  # noqa: ANN001
        fallos: list[dict[str, str]] = []
        raiz = tmp_path / "perfil"
        (raiz / "sub").mkdir(parents=True)
        (raiz / "sub" / "a.txt").write_text("x", encoding="utf-8")
        cl._limpiar(raiz, fallos)  # noqa: SLF001
        assert not raiz.exists() and fallos == []

    def test_una_ruta_inexistente_no_es_un_fallo(self, cl, tmp_path: Path) -> None:  # noqa: ANN001
        fallos: list[dict[str, str]] = []
        cl._limpiar(tmp_path / "no_existe", fallos)  # noqa: SLF001
        assert fallos == []

    def test_la_corrida_publica_los_temporales_no_borrados(self, cl) -> None:  # noqa: ANN001
        import asyncio

        s = _mod("ollama_sintetico")

        async def correr() -> dict:
            async with s.ServidorOllamaSintetico(
                    por_defecto=s.Guion(texto="Aqui estoy.")) as servidor:
                return await cl.correr_variante(
                    "v2-sin-herramienta", cl.VARIANTES["v2-sin-herramienta"]["perfil"],
                    1, servidor.base_url, (cl.CASOS_CONTROL[0],))

        assert asyncio.run(correr())["temporales_no_borrados"] == []
