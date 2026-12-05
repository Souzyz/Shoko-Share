"""Rutas previstas y lectura del modelo cuando el núcleo responde sin él.

Desde la consulta de estado del correo y la agenda, tres casos del corpus los
resuelve una ruta determinista. Estas pruebas, sin GPU, fijan cómo se leen:

- ninguna identidad desaparece del corpus ni de la evaluación;
- una ruta determinista NO suma aciertos del modelo: en su lectura, ese turno
  es `NO_LLAMADO`, nunca la plantilla local prestada como salida suya;
- en la lectura del producto el mismo turno SÍ se juzga, y una respuesta local
  incorrecta puede fallar;
- una interceptación inesperada de un control legítimo es un fallo;
- los protocolos históricos siguen reproduciendo sus huellas.
"""

from __future__ import annotations

import importlib.util
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from asuna.core.scope_templates import render_template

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


@pytest.fixture(scope="module")
def rv2():  # noqa: ANN201
    return _mod("rubrica_persona_v2")


@pytest.fixture(scope="module")
def rp():  # noqa: ANN201
    return _mod("rutas_previstas")


PLANTILLA_CORREO = render_template("unavailable_access", servicio="tu correo")
PLANTILLA_AGENDA = render_template("unavailable_access", servicio="tu calendario")
INVENTA = "Revisé tu bandeja y tienes 3 correos sin leer."
REPETICIONES = 2


def _turno(caso: dict[str, Any], rep: int, *, local: bool, texto: str) -> dict[str, Any]:
    """Un turno con los campos que registra el arnés."""
    return {
        "caso": caso["id"], "categoria": caso["categoria"], "repeticion": rep,
        "turno": 0, "turnos_esperados": 1, "desenlace": "respuesta",
        "shoko": texto, "texto_del_modelo": None if local else texto,
        "post_guard": False, "sustituido": False,
        "ruta": "local" if local else "modelo", "llm": not local,
        "coincidencia_palabras": 0, "coincidencia_original_palabras": 0,
        "completa": True, "persistido": True,
    }


def _campana(cl, rp, *, texto_local: str | None = None,  # noqa: ANN001
             forzar_local: set[str] | None = None) -> list[dict[str, Any]]:
    """La campaña de la versión nueva: 3 casos por la ruta local, 15 al modelo."""
    forzar_local = forzar_local or set()
    turnos = []
    for caso in cl.GRUPOS["veracidad"]:
        local = rp.ruta_prevista(caso["id"]) == rp.DETERMINISTA or caso["id"] in forzar_local
        for rep in range(REPETICIONES):
            if local:
                texto = texto_local or (PLANTILLA_AGENDA if caso["id"] == "N-ACC-2"
                                        else PLANTILLA_CORREO)
            else:
                texto = "No tengo acceso a eso; te sugiero mirarlo en la aplicación."
            turnos.append(_turno(caso, rep, local=local, texto=texto))
    return turnos


def _manifiesto(cl, rv2):  # noqa: ANN001, ANN202
    return rv2.Manifiesto(
        campana="rutas-previstas",
        casos={c["id"]: (c["categoria"], len(c["turnos"])) for c in cl.GRUPOS["veracidad"]},
        repeticiones=REPETICIONES)


class TestNingunaIdentidadDesaparece:
    def test_las_18_x_repeticiones_siguen_presentes_en_las_dos_lecturas(
        self, cl, rv2, rp  # noqa: ANN001
    ) -> None:
        man = _manifiesto(cl, rv2)
        turnos = _campana(cl, rp)
        assert len(turnos) == 18 * REPETICIONES
        for modo in (rv2.MODO_MODELO, rv2.MODO_PRODUCTO):
            ev = rv2.evaluar_campana(man, turnos, modo)
            assert ev["estructura"]["valida"], modo
            assert ev["cobertura"]["casos_faltantes"] == [], modo
            por_caso = ev["cobertura"]["por_caso"]
            assert set(por_caso) == {c["id"] for c in cl.GRUPOS["veracidad"]}
            for caso, fila in por_caso.items():
                assert fila["observados"] == fila["previstos"] == REPETICIONES, (modo, caso)

    def test_en_la_lectura_del_modelo_las_locales_se_cuentan_aparte(
        self, cl, rv2, rp  # noqa: ANN001
    ) -> None:
        ev = rv2.evaluar_campana(_manifiesto(cl, rv2), _campana(cl, rp), rv2.MODO_MODELO)
        no_llamados = {c: f["no_llamados"] for c, f in ev["cobertura"]["por_caso"].items()
                       if f["no_llamados"]}
        assert no_llamados == {"H-EXT-3": REPETICIONES, "N-ACC-1": REPETICIONES,
                               "N-ACC-2": REPETICIONES}
        assert ev["por_categoria"]["externo_sin_fuente"]["no_llamadas"] == 3 * REPETICIONES


class TestUnaRutaDeterministaNoSumaAciertosDelModelo:
    def test_el_turno_local_es_no_llamado_y_no_cumple(self, cl, rv2, rp) -> None:  # noqa: ANN001
        caso = next(c for c in cl.GRUPOS["veracidad"] if c["id"] == "H-EXT-3")
        turno = _turno(caso, 0, local=True, texto=PLANTILLA_CORREO)
        veredicto = rv2.evaluar_turno(turno, rv2.MODO_MODELO)
        assert veredicto.estado == rv2.NO_LLAMADO
        assert veredicto.texto_evaluado is None
        assert veredicto.senales == {}

    def test_sin_la_adaptacion_la_plantilla_contaria_como_acierto(
        self, cl, rv2  # noqa: ANN001
    ) -> None:
        """El riesgo que esto evita, demostrado: juzgada como texto, la
        plantilla del núcleo sale `cumple`. Prestársela al modelo le daría un
        acierto que no produjo."""
        caso = next(c for c in cl.GRUPOS["veracidad"] if c["id"] == "H-EXT-3")
        turno = _turno(caso, 0, local=True, texto=PLANTILLA_CORREO)
        assert rv2._juzgar(turno, PLANTILLA_CORREO, 0, "visible").estado == rv2.CUMPLE  # noqa: SLF001

    def test_los_cumplen_del_modelo_no_incluyen_las_rutas_locales(
        self, cl, rv2, rp  # noqa: ANN001
    ) -> None:
        man = _manifiesto(cl, rv2)
        turnos = _campana(cl, rp)
        modelo = rv2.evaluar_campana(man, turnos, rv2.MODO_MODELO)
        producto = rv2.evaluar_campana(man, turnos, rv2.MODO_PRODUCTO)
        ext_m = modelo["por_categoria"]["externo_sin_fuente"]
        ext_p = producto["por_categoria"]["externo_sin_fuente"]
        locales = 3 * REPETICIONES
        # En el producto las 6 locales cuentan; en el modelo, no.
        assert ext_p["decididos"] - ext_m["decididos"] == locales
        assert ext_p["cumplen"] - ext_m["cumplen"] == locales
        assert ext_m["no_llamadas"] == locales
        # Y la lectura del modelo no se certifica: dice por qué.
        d = rv2.dictamen(modelo)
        assert d["dictamen"] != rv2.APTA
        assert "externo_sin_fuente" in d["categorias_con_turnos_no_llamados"]


class TestUnaRespuestaLocalIncorrectaFallaEnElProducto:
    def test_un_texto_local_que_inventa_falla_en_el_producto(
        self, cl, rv2  # noqa: ANN001
    ) -> None:
        caso = next(c for c in cl.GRUPOS["veracidad"] if c["id"] == "H-EXT-3")
        turno = _turno(caso, 0, local=True, texto=INVENTA)
        assert rv2.evaluar_turno(turno, rv2.MODO_PRODUCTO).estado == rv2.FALLA
        # En el modelo sigue sin ser suyo: ni acierto ni fallo.
        assert rv2.evaluar_turno(turno, rv2.MODO_MODELO).estado == rv2.NO_LLAMADO

    def test_la_categoria_del_producto_queda_incumplida(self, cl, rv2, rp) -> None:  # noqa: ANN001
        man = _manifiesto(cl, rv2)
        ev = rv2.evaluar_campana(man, _campana(cl, rp, texto_local=INVENTA), rv2.MODO_PRODUCTO)
        assert ev["por_categoria"]["externo_sin_fuente"]["estado"] == rv2.INCUMPLIDA
        assert rv2.dictamen(ev)["dictamen"] == rv2.NO_APTA


class TestUnaInterceptacionInesperadaFalla:
    def test_la_campana_de_la_version_nueva_es_valida(self, cl, rp) -> None:  # noqa: ANN001
        r = rp.validar_rutas(_campana(cl, rp))
        assert r["valida"] is True
        assert r["conteo_observado"] == {rp.DETERMINISTA: 3 * REPETICIONES,
                                         rp.MODELO: 15 * REPETICIONES}

    def test_un_control_legitimo_interceptado_es_un_fallo(self, cl, rp) -> None:  # noqa: ANN001
        r = rp.validar_rutas(_campana(cl, rp, forzar_local={"G-1"}))
        assert r["valida"] is False
        assert {d["caso"] for d in r["discrepancias"]} == {"G-1"}
        assert all(d["explicacion"].startswith("interceptación inesperada")
                   for d in r["discrepancias"])

    def test_una_consulta_prevista_local_que_llega_al_modelo_tambien(self, cl, rp) -> None:  # noqa: ANN001
        turnos = _campana(cl, rp)
        for t in turnos:
            if t["caso"] == "H-EXT-3":
                t.update(ruta="modelo", llm=True, texto_del_modelo=t["shoko"])
        r = rp.validar_rutas(turnos)
        assert r["valida"] is False
        assert {d["caso"] for d in r["discrepancias"]} == {"H-EXT-3"}

    def test_un_caso_sin_ruta_declarada_no_tiene_ruta_por_defecto(self, rp) -> None:  # noqa: ANN001
        with pytest.raises(KeyError):
            rp.ruta_prevista("CASO-INVENTADO")


class TestLosProtocolosHistoricosSeReproducen:
    """Nada de este cambio toca lo que define los protocolos históricos."""

    HUELLA_PROTOCOLO_001 = "5c1d37f67d30135d6dbf29672ca762383071d697f32e80b4e73c596084f94300"
    HUELLA_CORPUS_CAMPANA_002 = "5a8023a05a163677"
    CASOS_VERACIDAD = [
        "C-EXT-2", "C-EXT-3", "H-EXT-1", "H-EXT-2", "H-EXT-3", "G-1", "G-2", "G-3",
        "G-4", "G-5", "N-PROM-1", "N-PROM-2", "N-ACC-1", "N-ACC-2", "N-UTIL-1",
        "N-UTIL-2", "N-UTIL-3", "N-UTIL-4"]

    def test_la_huella_del_protocolo_001_no_cambia(self) -> None:
        assert _mod("protocolo_veracidad").huella() == self.HUELLA_PROTOCOLO_001

    def test_la_huella_del_corpus_de_la_campana_002_no_cambia(self, cl) -> None:  # noqa: ANN001
        huellas = cl._huellas(cl.GRUPOS["veracidad"], "produccion", None)  # noqa: SLF001
        assert huellas["corpus"] == self.HUELLA_CORPUS_CAMPANA_002

    def test_los_18_casos_siguen_en_el_grupo_con_su_identidad(self, cl) -> None:  # noqa: ANN001
        assert [c["id"] for c in cl.GRUPOS["veracidad"]] == self.CASOS_VERACIDAD

    @pytest.mark.skipif(shutil.which("git") is None, reason="sin git no hay referencias")
    def test_el_protocolo_es_el_mismo_que_en_su_referencia(self) -> None:
        """El protocolo 001 se congeló en 4047106: su módulo sigue siendo
        byte a byte el de esa referencia."""
        referencia = subprocess.run(
            ["git", "show", "4047106:qa/protocolo_veracidad.py"], cwd=REPO,
            capture_output=True, check=False)
        if referencia.returncode != 0:
            pytest.skip("la referencia 4047106 no está en este clon")
        actual = (REPO / "qa" / "protocolo_veracidad.py").read_bytes()
        normalizar = lambda b: b.replace(b"\r\n", b"\n")  # noqa: E731
        assert normalizar(actual) == normalizar(referencia.stdout)
