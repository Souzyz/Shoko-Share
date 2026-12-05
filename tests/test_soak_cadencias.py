"""Dos contratos separados: soak CERTIFICANTE humano y BENCHMARK de estrés.

La auditoría del arnés mostró que la carga anterior —una conversación y cinco
navegaciones por ciclo, ~1 ciclo/s— equivalía a 27 000 mensajes y 137 000
cambios de superficie en 8 h: eso no es un día de uso, es un banco de pruebas.
Ahora el certificante usa cadencias HUMANAS ancladas al reloj (con los MISMOS
umbrales) y el benchmark mide el coste por operación sin poder certificar.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]


def _harness():  # noqa: ANN202
    spec = importlib.util.spec_from_file_location(
        "soak_desktop_cad", REPO / "qa" / "soak_desktop.py"
    )
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


SOAK = _harness()


class TestCadenciasHumanas:
    def test_las_cadencias_certificantes_son_las_documentadas(self) -> None:
        assert SOAK.CADENCIA_CONVERSACION_S == 180.0     # 3 min
        assert SOAK.CADENCIA_NAVEGACION_S == 300.0       # 5 min
        assert SOAK.CADENCIA_SESION_S == 1800.0          # 30 min
        assert SOAK.CADENCIA_MEMORIA_S == 600.0          # 10 min
        assert SOAK.CADENCIA_ONESHOT_S == 600.0          # 10 min
        assert SOAK.ENTREGAS_LATIDO_ESPERADAS_HORA == 60.0   # latido 1 min

    def test_en_ocho_horas_la_carga_es_de_un_dia_humano(self) -> None:
        horas = 8.0
        segundos = horas * 3600
        assert segundos / SOAK.CADENCIA_CONVERSACION_S == 160
        assert segundos / SOAK.CADENCIA_NAVEGACION_S == 96
        assert segundos / SOAK.CADENCIA_SESION_S == 16
        assert segundos / SOAK.CADENCIA_MEMORIA_S == 48
        # Muy lejos de las ~27 000 conversaciones de la corrida anterior.
        assert segundos / SOAK.CADENCIA_CONVERSACION_S < 200

    def test_las_cadencias_se_anclan_al_reloj_no_a_la_cpu(self) -> None:
        # `Cadencia` decide por TIEMPO transcurrido: mil consultas seguidas en
        # el mismo instante no disparan más de una.
        ahora = [1000.0]
        c = SOAK.Cadencia(180.0, reloj=lambda: ahora[0])
        assert c.toca() is True
        assert sum(1 for _ in range(1000) if c.toca()) == 0
        ahora[0] += 179.9
        assert c.toca() is False
        ahora[0] += 0.2
        assert c.toca() is True

    def test_hay_reposo_real_entre_ciclos(self) -> None:
        assert SOAK.REPOSO_CERTIFICANTE_S >= 1.0


class TestBenchmarkNoCertifica:
    def test_estres_exige_ciclos_positivos(self) -> None:
        config, motivo = SOAK.validar_invocacion(
            modo_corto=False, horas=8.0, segundos=None, periodo_csv=None,
            confirmar="", sistema="nt", estres=True, ciclos=None,
        )
        assert config is None and "ciclos" in motivo
        config, motivo = SOAK.validar_invocacion(
            modo_corto=False, horas=8.0, segundos=None, periodo_csv=None,
            confirmar="", sistema="nt", estres=True, ciclos=0,
        )
        assert config is None

    def test_estres_nunca_certifica_ni_con_la_confirmacion(self) -> None:
        config, motivo = SOAK.validar_invocacion(
            modo_corto=False, horas=8.0, segundos=None, periodo_csv=None,
            confirmar=SOAK.CONFIRMACION_SOAK, sistema="nt",
            estres=True, ciclos=500,
        )
        assert motivo is None
        assert config["certificante"] is False
        assert config["estres"] is True
        assert config["ciclos"] == 500

    def test_estres_y_modo_corto_son_excluyentes(self) -> None:
        config, motivo = SOAK.validar_invocacion(
            modo_corto=True, horas=8.0, segundos=100.0, periodo_csv=None,
            confirmar="", sistema="nt", estres=True, ciclos=10,
        )
        assert config is None and "excluyentes" in motivo

    def test_el_informe_de_estres_se_declara_no_certificante(self) -> None:
        soak = SOAK.SoakDesktop(
            Path("."), segundos=1.0, periodo_csv=1.0, estres=True
        )
        soak.ciclos = 100
        soak.filas = [
            {"rss_bytes": 100, "private_bytes": 200},
            {"rss_bytes": 1100, "private_bytes": 1200},
        ]
        informe = soak._informe_estres("completed")
        assert informe["certificante"] is False
        assert informe["modo"] == "benchmark_estres"
        assert "NO certifica" in informe["advertencia"]
        # Las pendientes se publican POR TRAMO (con su calentamiento aparte),
        # nunca como una única extrapolación global.
        assert "rss_bytes_por_1000_ciclos" not in informe
        assert isinstance(informe["tramos"], list)
        # Nombres HONESTOS (los antiguos se retiraron: medían otra cosa).
        for clave in (
            "widgets_incorporados_nuevos",
            "deferred_delete_observados",
            "renders_de_conversacion",
            "segundos_por_render_de_conversacion",
            "widgets_vivos_inicial",
            "widgets_vivos_maximo",
            "widgets_vivos_final",
        ):
            assert clave in informe


class TestContratoCertificanteIntacto:
    def test_certificante_sigue_exigiendo_ocho_horas_exactas(self) -> None:
        config, motivo = SOAK.validar_invocacion(
            modo_corto=False, horas=8.0, segundos=None, periodo_csv=None,
            confirmar=SOAK.CONFIRMACION_SOAK, sistema="nt",
        )
        assert motivo is None
        assert config["certificante"] is True
        assert config["segundos"] == 28800.0
        assert config["periodo"] == 300.0
        assert config["estres"] is False

    def test_certificante_rechaza_duracion_alterada(self) -> None:
        for horas in (7.9, 8.1, 0.5):
            config, motivo = SOAK.validar_invocacion(
                modo_corto=False, horas=horas, segundos=None, periodo_csv=None,
                confirmar=SOAK.CONFIRMACION_SOAK, sistema="nt",
            )
            assert config is None and motivo

    def test_modo_corto_sigue_sin_certificar(self) -> None:
        config, motivo = SOAK.validar_invocacion(
            modo_corto=True, horas=8.0, segundos=40.0, periodo_csv=None,
            confirmar=SOAK.CONFIRMACION_SOAK, sistema="nt",
        )
        assert motivo is None and config["certificante"] is False

    def test_el_calendario_anclado_sigue_dando_98_muestras(self) -> None:
        # La corrección `9a27c741` queda intacta: 1 inicial + 96 + 1 final.
        idx = 1
        periodicas = 0
        for s in range(1, 28801):
            muestrear, idx, _perdidos = SOAK.avance_calendario(
                float(s), 300.0, idx
            )
            periodicas += 1 if muestrear else 0
        assert periodicas == 96
        assert 1 + periodicas + 1 == 98

    def test_los_umbrales_no_se_relajaron(self) -> None:
        # El calentamiento y el periodo certificante siguen intactos.
        assert SOAK.CALENTAMIENTO_S == 1800.0
        assert SOAK.PERIODO_REAL_S == 300.0
        assert SOAK.HORAS_REALES == 8.0
        assert SOAK.TOPE_MODO_CORTO_S == 300.0
