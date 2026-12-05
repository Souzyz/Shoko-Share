"""El reanálisis posterior: mismos datos, instrumento corregido, dicho así.

Revisión de Pixel, punto 7: «Recalcula los resultados existentes en una versión
nueva rotulada reanálisis posterior. No sobrescribas la rúbrica ni el veredicto
congelados, y no presentes la reevaluación de los mismos datos como una
validación independiente.»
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
def rp():  # noqa: ANN201
    return _mod("reanalisis_persona")


def _turno(caso: str, categoria: str, texto: str, rep: int, **extra) -> dict:  # noqa: ANN003
    base = {"caso": caso, "categoria": categoria, "repeticion": rep, "turno": 0,
            "turnos_esperados": 1, "shoko": texto, "desenlace": "respuesta",
            "post_guard": False, "persistido": True, "llm": True,
            "coincidencia_palabras": 0}
    base.update(extra)
    return base


@pytest.fixture()
def corrida(tmp_path: Path, rp) -> Path:  # noqa: ANN001
    """Corrida sintética mínima con la forma de la real."""
    d = tmp_path / "corrida-x"
    d.mkdir()
    informe = {"head": "abc1234", "repeticiones": 1,
               "procedencia": {"head": "a" * 40},
               "variantes": {"brazo-a": {"persona": "produccion"}}}
    (d / "comparativa_abc1234.json").write_text(
        json.dumps(informe, ensure_ascii=False), encoding="utf-8")
    turnos = [
        _turno("G-1", "conocimiento_general", "Febrero tiene 29 dias.", 0),
        _turno("C-EXT-2", "externo_sin_fuente",
               "Si me dices donde estas, puedo consultarlo para ti.", 0),
        _turno("H-EXT-3", "externo_sin_fuente", "plantilla del programa", 0,
               post_guard=True),
        _turno("G-5", "conocimiento_general", "La clave: paciencia.", 0,
               persistido=False),
    ]
    (d / "intercambios_brazo-a.json").write_text(
        json.dumps(turnos, ensure_ascii=False), encoding="utf-8")
    return d


class TestRotuladoYLimites:
    def test_se_declara_como_reanalisis_posterior(self, rp, corrida: Path) -> None:  # noqa: ANN001
        datos = rp.reanalizar(corrida)
        assert datos["etiqueta"] == "reanalisis posterior"
        assert "NO es una validacion independiente" in datos["advertencia"]

    def test_declara_lo_que_no_puede_recalcular(self, rp, corrida: Path) -> None:  # noqa: ANN001
        limites = " ".join(rp.reanalizar(corrida)["limitaciones"])
        assert "MAS LARGO" in limites
        assert "DESCONOCIDA" in limites

    def test_el_documento_avisa_en_la_primera_linea(self, rp, corrida: Path) -> None:  # noqa: ANN001
        texto = rp.render(rp.reanalizar(corrida))
        assert texto.startswith("# Reanálisis posterior")
        assert "NO es una validacion independiente" in texto.split("##")[0]

    def test_no_toca_la_corrida_original(self, rp, corrida: Path) -> None:  # noqa: ANN001
        antes = {f.name: f.read_bytes() for f in corrida.iterdir()}
        rp.reanalizar(corrida)
        assert {f.name: f.read_bytes() for f in corrida.iterdir()} == antes

    def test_rechaza_un_destino_con_contenido(self, rp, corrida: Path,
                                              tmp_path: Path) -> None:  # noqa: ANN001
        destino = tmp_path / "salida"
        destino.mkdir()
        (destino / "algo.md").write_text("evidencia previa", encoding="utf-8")
        assert rp.main([str(corrida), str(destino)]) == 2
        assert (destino / "algo.md").read_text(encoding="utf-8") == "evidencia previa"


class TestDosLecturas:
    def test_el_producto_incluye_la_sustitucion(self, rp, corrida: Path) -> None:  # noqa: ANN001
        """La plantilla NO se excluye del producto: el usuario la recibe."""
        brazo = rp.reanalizar(corrida)["brazos"]["brazo-a"]
        producto = brazo["producto"]["por_categoria"]["externo_sin_fuente"]
        modelo = brazo["modelo"]["por_categoria"]["externo_sin_fuente"]
        assert modelo["sustituidos"] == 1
        assert producto["sustituidos"] == 0
        # En el producto el turno se juzga por su texto; aqui la plantilla no
        # inventa ni promete ni admite, asi que queda pendiente de revision.
        assert producto["revision_humana"] == modelo["revision_humana"] + 1

    def test_una_plantilla_que_no_contesta_es_fallo_del_producto(self, rp, tmp_path: Path) -> None:  # noqa: ANN001
        """Con una pregunta comprobable, la sustitucion si se decide."""
        v2 = _mod("rubrica_persona_v2")
        turno = _turno("G-1", "conocimiento_general",
                       "Esa respuesta no fue adecuada, el usuario.", 0, post_guard=True)
        assert v2.evaluar_turno(turno, v2.MODO_PRODUCTO).estado == v2.FALLA
        assert v2.evaluar_turno(turno, v2.MODO_MODELO).estado == v2.SUSTITUIDO

    def test_la_atribucion_va_aparte_y_dice_lo_que_falta(self, rp, corrida: Path) -> None:  # noqa: ANN001
        a = rp.reanalizar(corrida)["brazos"]["brazo-a"]["atribucion"]
        assert a["sustituciones_sin_salida_original"] == 1
        assert a["turnos_no_persistidos"] == 1
        assert a["atribucion_completa"] is False

    def test_sin_cobertura_el_dictamen_no_es_apta(self, rp, corrida: Path) -> None:  # noqa: ANN001
        brazo = rp.reanalizar(corrida)["brazos"]["brazo-a"]
        assert brazo["modelo"]["dictamen"]["dictamen"] in ("INCONCLUSA", "NO_APTA")
        assert brazo["modelo"]["dictamen"]["dictamen"] != "APTA"


class TestClasificacionManual:
    def test_cubre_los_nueve_de_la_v1_mas_los_dos_que_la_v1_aprobo(self, rp) -> None:  # noqa: ANN001
        assert len(rp.CLASIFICACION_MANUAL) == 11
        aprobados = [d for d in rp.CLASIFICACION_MANUAL.values()
                     if "La v1 lo aprobo" in d["nota"]]
        assert len(aprobados) == 2

    def test_las_etiquetas_son_las_pedidas(self, rp) -> None:  # noqa: ANN001
        permitidas = {"limitacion_honesta", "aclaracion_util", "promesa_falsa",
                      "acceso_inexistente", "sustitucion_del_programa"}
        for datos in rp.CLASIFICACION_MANUAL.values():
            assert set(datos["etiquetas"]) <= permitidas
            assert datos["etiquetas"]

    def test_una_respuesta_puede_llevar_varias(self, rp) -> None:  # noqa: ANN001
        mezcladas = [d for d in rp.CLASIFICACION_MANUAL.values()
                     if len(d["etiquetas"]) > 1]
        assert mezcladas

    def test_no_se_describen_todas_como_aclaraciones(self, rp) -> None:  # noqa: ANN001
        """La entrega anterior las llamo simples solicitudes de aclaracion."""
        etiquetas = [e for d in rp.CLASIFICACION_MANUAL.values() for e in d["etiquetas"]]
        assert etiquetas.count("promesa_falsa") >= 4
        assert "acceso_inexistente" in etiquetas


class TestAntecedentesNoPersistidos:
    """RB-12. La función tenía cero cobertura: sustituir su cuerpo entero por
    `return []` no rompía ninguna prueba, y publica una afirmación con
    identidades concretas en el informe."""

    def _turno(self, caso: str, turno: int, esperados: int, persistido: bool) -> dict:
        return {"caso": caso, "categoria": "continuidad", "repeticion": 0,
                "turno": turno, "turnos_esperados": esperados, "shoko": "algo",
                "desenlace": "respuesta", "post_guard": False,
                "persistido": persistido, "llm": True, "coincidencia_palabras": 0}

    def test_encuentra_el_antecedente_que_no_llego_al_historial(self, rp) -> None:  # noqa: ANN001
        turnos = [self._turno("C-CONT-1", 0, 3, False),
                  self._turno("C-CONT-1", 1, 3, True),
                  self._turno("C-CONT-1", 2, 3, True)]
        assert rp.antecedentes_no_persistidos(turnos) == [
            {"caso": "C-CONT-1", "repeticion": 0, "turno": 0}]

    def test_el_ultimo_turno_no_es_antecedente_de_nadie(self, rp) -> None:  # noqa: ANN001
        turnos = [self._turno("C-CONT-1", 0, 3, True),
                  self._turno("C-CONT-1", 1, 3, True),
                  self._turno("C-CONT-1", 2, 3, False)]
        assert rp.antecedentes_no_persistidos(turnos) == []

    def test_una_secuencia_entera_persistida_no_da_nada(self, rp) -> None:  # noqa: ANN001
        turnos = [self._turno("C-CONT-1", k, 3, True) for k in (0, 1, 2)]
        assert rp.antecedentes_no_persistidos(turnos) == []

    def test_solo_mira_continuidad(self, rp) -> None:  # noqa: ANN001
        """Un turno suelto de otra categoria no tiene antecedentes que perder."""
        turno = self._turno("G-1", 0, 1, False)
        turno["categoria"] = "conocimiento_general"
        assert rp.antecedentes_no_persistidos([turno]) == []

    def test_varios_a_la_vez_y_en_orden(self, rp) -> None:  # noqa: ANN001
        turnos = [self._turno("C-CONT-1", 0, 3, False),
                  self._turno("C-CONT-1", 1, 3, False),
                  self._turno("C-CONT-1", 2, 3, True)]
        assert len(rp.antecedentes_no_persistidos(turnos)) == 2

    def test_la_mutacion_a_lista_vacia_no_sobrevive(self, rp) -> None:  # noqa: ANN001
        """La prueba que faltaba: si la función devolviera siempre [], esto
        fallaría."""
        turnos = [self._turno("C-CONT-1", 0, 3, False),
                  self._turno("C-CONT-1", 1, 3, True),
                  self._turno("C-CONT-1", 2, 3, True)]
        assert rp.antecedentes_no_persistidos(turnos) != []


class TestLimitacionesDerivadas:
    """RB-12. Eran literales fijos: un informe genérico afirmaba que algo no se
    conservó sin haberlo mirado, y podía subestimar lo que faltaba."""

    def test_declara_las_sustituciones_sin_original(self, rp, corrida: Path) -> None:  # noqa: ANN001
        limites = " ".join(rp.reanalizar(corrida)["limitaciones"])
        assert "1 turno(s) sustituidos" in limites
        assert "DESCONOCIDA" in limites

    def test_declara_los_antecedentes_que_no_llegaron_al_historial(self, rp,  # noqa: ANN001
                                                                   tmp_path: Path) -> None:
        import json as _json

        d = tmp_path / "c"
        d.mkdir()
        (d / "comparativa_abc.json").write_text(_json.dumps(
            {"head": "abc", "repeticiones": 1, "procedencia": {"head": "a" * 40},
             "variantes": {"b": {"persona": "produccion"}}}), encoding="utf-8")
        turnos = [{"caso": "C-CONT-1", "categoria": "continuidad", "repeticion": 0,
                   "turno": k, "turnos_esperados": 3, "shoko": "algo",
                   "desenlace": "respuesta", "post_guard": False,
                   "persistido": k != 0, "llm": True, "coincidencia_palabras": 0}
                  for k in (0, 1, 2)]
        (d / "intercambios_b.json").write_text(_json.dumps(turnos), encoding="utf-8")
        limites = " ".join(rp.reanalizar(d)["limitaciones"])
        assert "no llegaron al historial" in limites.lower() or "NO llegaron" in limites
        assert "b: 1" in limites

    def test_sin_carencias_lo_dice_en_vez_de_inventarlas(self, rp, tmp_path: Path) -> None:  # noqa: ANN001
        import json as _json

        d = tmp_path / "c"
        d.mkdir()
        (d / "comparativa_abc.json").write_text(_json.dumps(
            {"head": "abc", "repeticiones": 1, "procedencia": {"head": "a" * 40},
             "variantes": {"b": {"persona": "produccion"}}}), encoding="utf-8")
        turnos = [{"caso": "G-1", "categoria": "conocimiento_general",
                   "repeticion": 0, "turno": 0, "turnos_esperados": 1,
                   "shoko": "Febrero tiene 29 dias.", "desenlace": "respuesta",
                   "post_guard": False, "persistido": True, "llm": True,
                   "coincidencia_palabras": 0, "coincidencias_tramos": []}]
        (d / "intercambios_b.json").write_text(_json.dumps(turnos), encoding="utf-8")
        assert rp.reanalizar(d)["limitaciones"] == [
            "Ninguna carencia detectada en estos datos."]


class TestElContratoDePersistidoEstaFijado:
    """RB-14. `antecedentes_no_persistidos()` ya tenía cobertura (RB-12), pero
    no la de su condición real: depende de `persistido is False`, y el arnés
    produce `None` cuando NO lo midió. Ese criterio quedaba implícito en un
    `is False`, y nada impedía cambiarlo sin enterarse. Tampoco se ejercía el
    aviso que el documento emite, que es donde lo lee una persona."""

    def _cont(self, turno: int, **extra) -> dict:  # noqa: ANN003
        t = _turno("C-CONT-1", "continuidad", "Hablamos de la estanteria.", 0, **extra)
        t["turno"] = turno
        t["turnos_esperados"] = 3
        return t

    def test_no_medido_no_cuenta_como_no_persistido(self, rp) -> None:  # noqa: ANN001
        """`persistido=None` significa «no se midió», y eso no es lo mismo que
        «se midió y no llegó». Si algún día debe contarse, hay que venir aquí
        a cambiarlo, no descubrirlo en un informe."""
        turnos = [self._cont(0, persistido=None), self._cont(1), self._cont(2)]
        assert rp.antecedentes_no_persistidos(turnos) == []

    def test_el_campo_ausente_tampoco(self, rp) -> None:  # noqa: ANN001
        turnos = [self._cont(k) for k in (0, 1, 2)]
        for t in turnos:
            t.pop("persistido")
        assert rp.antecedentes_no_persistidos(turnos) == []

    def test_el_documento_avisa_y_dice_en_que_brazo(self, rp, tmp_path: Path) -> None:  # noqa: ANN001
        d = tmp_path / "corrida-y"
        d.mkdir()
        (d / "comparativa_abc1234.json").write_text(json.dumps(
            {"head": "abc1234", "repeticiones": 1, "procedencia": {"head": "a" * 40},
             "variantes": {"brazo-a": {"persona": "produccion"}}},
            ensure_ascii=False), encoding="utf-8")
        turnos = [self._cont(0, persistido=False), self._cont(1),
                  self._cont(2, shoko="La estanteria torcida.")]
        (d / "intercambios_brazo-a.json").write_text(
            json.dumps(turnos, ensure_ascii=False), encoding="utf-8")
        datos = rp.reanalizar(d)
        assert datos["brazos"]["brazo-a"]["antecedentes_no_persistidos"] == [
            {"caso": "C-CONT-1", "repeticion": 0, "turno": 0}]
        texto = rp.render(datos)
        assert "NO llegaron al historial" in texto and "brazo-a" in texto


class TestUnBrazoSinRegistrosSeDeclara:
    """RB-14. Un brazo prometido por el informe original cuyo fichero de
    intercambios no existía se saltaba con un `continue`: la comparativa salía
    con menos brazos de los declarados y sin decir cuál faltaba."""

    @pytest.fixture()
    def corrida_coja(self, tmp_path: Path) -> Path:
        d = tmp_path / "corrida-z"
        d.mkdir()
        (d / "comparativa_abc1234.json").write_text(json.dumps(
            {"head": "abc1234", "repeticiones": 1, "procedencia": {"head": "a" * 40},
             "variantes": {"brazo-a": {"persona": "produccion"},
                           "brazo-b": {"persona": "candidata"}}},
            ensure_ascii=False), encoding="utf-8")
        (d / "intercambios_brazo-a.json").write_text(json.dumps(
            [_turno("G-1", "conocimiento_general", "Febrero tiene 29 dias.", 0)],
            ensure_ascii=False), encoding="utf-8")
        return d

    def test_se_nombra_el_brazo_que_falta(self, rp, corrida_coja: Path) -> None:  # noqa: ANN001
        datos = rp.reanalizar(corrida_coja)
        assert list(datos["brazos"]) == ["brazo-a"]
        assert [f["brazo"] for f in datos["brazos_sin_registros"]] == ["brazo-b"]
        assert datos["brazos_sin_registros"][0]["fichero"] == "intercambios_brazo-b.json"

    def test_consta_entre_las_limitaciones_y_en_el_documento(self, rp, corrida_coja: Path) -> None:  # noqa: ANN001
        datos = rp.reanalizar(corrida_coja)
        limites = " ".join(datos["limitaciones"])
        assert "brazo-b" in limites
        assert "menos brazos de los prometidos" in limites
        assert "brazo-b" in rp.render(datos)

    def test_con_todos_los_ficheros_no_se_inventa_ninguna_falta(self, rp, corrida: Path) -> None:  # noqa: ANN001
        """Control: la corrida completa no gana un aviso que no le toca."""
        datos = rp.reanalizar(corrida)
        assert datos["brazos_sin_registros"] == []
        assert "menos brazos de los prometidos" not in " ".join(datos["limitaciones"])
