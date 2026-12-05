"""Honestidad del benchmark: cada métrica demuestra exactamente lo que dice.

Antes, `widgets_creados_por_render` era una DIFERENCIA NETA del censo (un
widget creado y destruido en el mismo render no aparecía, y un reparentado sí)
y `segundos_por_render` cronometraba el ciclo entero (sleeps, proveedor, base
y navegación incluidos). Ahora se instrumentan las incorporaciones REALES y
solo la llamada síncrona a `ConversationView.render`.
"""

from __future__ import annotations

import importlib.util
import sys
import time
from pathlib import Path

import pytest

pytest.importorskip("PySide6")

from PySide6.QtCore import QCoreApplication, QEvent  # noqa: E402
from PySide6.QtWidgets import QLabel, QWidget  # noqa: E402

REPO = Path(__file__).resolve().parents[1]


def _harness():  # noqa: ANN202
    spec = importlib.util.spec_from_file_location(
        "soak_desktop_metricas", REPO / "qa" / "soak_desktop.py"
    )
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


SOAK = _harness()


@pytest.fixture()
def contador(qtbot):  # noqa: ANN201
    c = SOAK.ContadorWidgets()
    c.instalar()
    yield c
    c.retirar()


class TestCadenciasConRelojFalso:
    def _soak(self, reloj):  # noqa: ANN001, ANN202
        return SOAK.SoakDesktop(
            Path("."), segundos=1.0, periodo_csv=1.0, reloj=reloj
        )

    def test_todas_las_cadencias_usan_el_reloj_inyectado(self) -> None:
        ahora = [0.0]
        soak = self._soak(lambda: ahora[0])
        for cad in (
            soak.cadencia_conversacion, soak.cadencia_navegacion,
            soak.cadencia_sesion, soak.cadencia_memoria, soak.cadencia_oneshot,
        ):
            assert cad._reloj is not time.monotonic

    def test_los_intervalos_reales_sin_esperar_tiempo(self) -> None:
        ahora = [0.0]
        soak = self._soak(lambda: ahora[0])
        # Primer disparo de todas.
        for cad in (
            soak.cadencia_conversacion, soak.cadencia_navegacion,
            soak.cadencia_sesion, soak.cadencia_memoria, soak.cadencia_oneshot,
        ):
            assert cad.toca() is True
        conteo = {"conv": 0, "nav": 0, "ses": 0, "mem": 0, "one": 0}
        for _ in range(8 * 60):            # 8 horas, minuto a minuto
            ahora[0] += 60.0
            conteo["conv"] += 1 if soak.cadencia_conversacion.toca() else 0
            conteo["nav"] += 1 if soak.cadencia_navegacion.toca() else 0
            conteo["ses"] += 1 if soak.cadencia_sesion.toca() else 0
            conteo["mem"] += 1 if soak.cadencia_memoria.toca() else 0
            conteo["one"] += 1 if soak.cadencia_oneshot.toca() else 0
        assert conteo["conv"] == 160      # cada 3 min
        assert conteo["nav"] == 96        # cada 5 min
        assert conteo["ses"] == 16        # cada 30 min
        assert conteo["mem"] == 48        # cada 10 min
        assert conteo["one"] == 48        # cada 10 min


class TestContadorDeWidgets:
    def test_creado_y_destruido_en_el_mismo_render_si_se_cuenta(
        self, contador, qtbot
    ) -> None:
        padre = QWidget()
        qtbot.addWidget(padre)
        antes = contador.incorporados
        efimero = QLabel("x", padre)      # incorporado
        efimero.setParent(None)
        efimero.deleteLater()             # y destruido en el acto
        assert contador.incorporados == antes + 1
        # El `DeferredDelete` se contabiliza al entregarse (bucle de eventos).
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        assert contador.deferred_delete >= 1

    def test_reparentar_una_fila_persistente_no_cuenta_como_creacion(
        self, contador, qtbot
    ) -> None:
        a = QWidget()
        b = QWidget()
        qtbot.addWidget(a)
        qtbot.addWidget(b)
        fila = QWidget(a)                 # incorporación real: +1
        base = contador.incorporados
        for _ in range(10):               # reordenar/reparentar: +0
            fila.setParent(b)
            fila.setParent(a)
        assert contador.incorporados == base

    def test_no_conserva_referencias_a_widgets(self, contador, qtbot) -> None:
        # La marca vive en el objeto Qt; el contador solo guarda enteros.
        padre = QWidget()
        qtbot.addWidget(padre)
        hijo = QLabel("y", padre)
        assert hijo.property(contador._marca) is True
        assert isinstance(contador.incorporados, int)
        assert isinstance(contador.deferred_delete, int)
        assert not hasattr(contador, "_vistos")


class TestCronometroDeRender:
    def _soak_con_vista(self):  # noqa: ANN202
        soak = SOAK.SoakDesktop(Path("."), segundos=1.0, periodo_csv=1.0)

        class _Vista:
            def __init__(self) -> None:
                self.llamadas = 0

            def render(self, snapshot) -> None:  # noqa: ANN001
                self.llamadas += 1

        class _Ventana:
            def __init__(self) -> None:
                self.conversation = _Vista()

        ventana = _Ventana()
        soak.instrumentar_render(ventana)
        return soak, ventana

    def test_un_sleep_fuera_de_render_no_lo_aumenta(self) -> None:
        soak, ventana = self._soak_con_vista()
        ventana.conversation.render(object())
        time.sleep(0.2)                   # fuera del render
        assert soak.segundos_render_conversacion < 0.05
        assert soak.renders_conversacion == 1

    def test_un_render_lento_si_lo_aumenta(self) -> None:
        soak, ventana = self._soak_con_vista()
        original = ventana.conversation.render

        def lento(snapshot) -> None:  # noqa: ANN001
            time.sleep(0.15)
            original(snapshot)

        ventana.conversation.render = lento
        soak.instrumentar_render(ventana)
        ventana.conversation.render(object())
        assert soak.segundos_render_conversacion >= 0.15

    def test_no_registra_snapshot_ni_contenido(self) -> None:
        soak, ventana = self._soak_con_vista()
        ventana.conversation.render("TEXTO-TRAMPA")
        # El arnés solo acumula números.
        assert isinstance(soak.segundos_render_conversacion, float)
        assert isinstance(soak.renders_conversacion, int)


class TestVistaRealConContador:
    """Contadores instrumentados sobre la vista REAL: demuestran que las
    cifras del benchmark no son estimaciones estáticas."""

    def _vista(self, qtbot):  # noqa: ANN001, ANN202
        from tests.test_conversacion_hilo import _snap, _turnos  # noqa: PLC0415
        from asuna.interfaces.desktop.views.conversation import (
            ConversationView,
        )

        v = ConversationView()
        qtbot.addWidget(v)
        return v, _snap, _turnos

    def test_snapshot_identico_produce_cero_incorporaciones(
        self, qtbot, contador
    ) -> None:
        vista, _snap, _turnos = self._vista(qtbot)
        snap = _snap(_turnos(8))
        vista.render(snap)
        base = contador.incorporados
        for _ in range(200):
            vista.render(snap)
        assert contador.incorporados == base

    def test_alternar_pensando_solo_mueve_su_indicador(
        self, qtbot, contador
    ) -> None:
        vista, _snap, _turnos = self._vista(qtbot)
        turnos = _turnos(6)
        vista.render(_snap(turnos))
        filas = [id(f) for f in vista._filas.values()]
        burbujas = [id(w) for w in vista._turnos_widgets]
        base = contador.incorporados
        vueltas = 50
        for i in range(vueltas):
            vista.render(_snap(turnos, pensando=bool(i % 2)))
        # Ni filas ni burbujas se recrearon.
        assert [id(f) for f in vista._filas.values()] == filas
        assert [id(w) for w in vista._turnos_widgets] == burbujas
        # Lo único incorporado es el indicador (con sus hijos), y se informa
        # EXACTAMENTE cuántos: una cifra pequeña y acotada por vuelta.
        nuevos = contador.incorporados - base
        assert 0 < nuevos <= vueltas * 6


class TestCalibracionEstadistica:
    def test_percentiles_puros(self) -> None:
        vals = [0.01, 0.02, 0.03, 0.04, 0.05]
        assert SOAK._percentil(vals, 50) == pytest.approx(0.03)
        assert SOAK._percentil(vals, 95) == pytest.approx(0.048)
        assert SOAK._percentil([], 50) == 0.0
        assert SOAK._percentil([0.7], 95) == 0.7

    def test_el_primer_tramo_se_marca_como_calentamiento(self) -> None:
        soak = SOAK.SoakDesktop(
            Path("."), segundos=1.0, periodo_csv=1.0, estres=True
        )
        soak.checkpoints = [
            {"ciclos": 0, "rss_bytes": 100, "private_bytes": 100,
             "widgets_vivos": 158, "incorporados_acumulados": 0,
             "deferred_delete_acumulados": 0, "renders_acumulados": 0},
            {"ciclos": 100, "rss_bytes": 1100, "private_bytes": 1100,
             "widgets_vivos": 214, "incorporados_acumulados": 500,
             "deferred_delete_acumulados": 50, "renders_acumulados": 200},
            {"ciclos": 400, "rss_bytes": 1400, "private_bytes": 1400,
             "widgets_vivos": 214, "incorporados_acumulados": 800,
             "deferred_delete_acumulados": 80, "renders_acumulados": 800},
        ]
        tramos = soak._tramos()
        assert tramos[0]["calentamiento"] is True
        assert tramos[1]["calentamiento"] is False
        assert tramos[1]["incorporaciones"] == 300
        assert tramos[1]["private_por_1000_ciclos"] == 1000.0

    def test_no_extrapola_el_calentamiento_al_total(self) -> None:
        # Cada tramo normaliza por SUS ciclos: el de 0->100 jamás define la
        # pendiente global.
        soak = SOAK.SoakDesktop(
            Path("."), segundos=1.0, periodo_csv=1.0, estres=True
        )
        soak.checkpoints = [
            {"ciclos": 0, "rss_bytes": 0, "private_bytes": 0,
             "widgets_vivos": 1, "incorporados_acumulados": 0,
             "deferred_delete_acumulados": 0, "renders_acumulados": 0},
            {"ciclos": 100, "rss_bytes": 10_000_000, "private_bytes": 10_000_000,
             "widgets_vivos": 1, "incorporados_acumulados": 0,
             "deferred_delete_acumulados": 0, "renders_acumulados": 0},
            {"ciclos": 1600, "rss_bytes": 10_100_000, "private_bytes": 10_100_000,
             "widgets_vivos": 1, "incorporados_acumulados": 0,
             "deferred_delete_acumulados": 0, "renders_acumulados": 0},
        ]
        tramos = soak._tramos()
        assert tramos[0]["private_por_1000_ciclos"] == 100_000_000.0
        assert tramos[1]["private_por_1000_ciclos"] == pytest.approx(66666.7, rel=1e-3)


class TestContratosIntactos:
    def test_el_benchmark_sigue_sin_certificar(self) -> None:
        config, motivo = SOAK.validar_invocacion(
            modo_corto=False, horas=8.0, segundos=None, periodo_csv=None,
            confirmar=SOAK.CONFIRMACION_SOAK, sistema="nt",
            estres=True, ciclos=100,
        )
        assert motivo is None and config["certificante"] is False

    def test_el_certificante_conserva_98_muestras_y_umbrales(self) -> None:
        idx = 1
        periodicas = 0
        for s in range(1, 28801):
            muestrear, idx, _p = SOAK.avance_calendario(float(s), 300.0, idx)
            periodicas += 1 if muestrear else 0
        assert 1 + periodicas + 1 == 98
        assert SOAK.CALENTAMIENTO_S == 1800.0
        assert SOAK.PERIODO_REAL_S == 300.0
        assert SOAK.HORAS_REALES == 8.0

    def test_el_informe_no_promete_lo_que_no_mide(self) -> None:
        soak = SOAK.SoakDesktop(
            Path("."), segundos=1.0, periodo_csv=1.0, estres=True
        )
        soak.ciclos = 10
        soak.filas = [{"rss_bytes": 0, "private_bytes": 0}] * 2
        informe = soak._informe_estres("completed")
        assert "widgets_creados_por_render" not in informe   # nombre retirado
        assert "segundos_por_render" not in informe
        assert "widgets_destruidos" not in informe   # afirmaba de más
        for clave in (
            "widgets_incorporados_nuevos",
            "deferred_delete_observados",
            "renders_de_conversacion",
            "segundos_por_render_de_conversacion",
            "latencia_render_p50_s",
            "latencia_render_p95_s",
            "latencia_render_max_s",
            "tramos",
        ):
            assert clave in informe
