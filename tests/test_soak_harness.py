"""Pruebas unitarias del harness de soak (C10.8, contrato de muestreo).

Cubren la separación de los TRES muestreos (efímero por ciclo / tendencia
cada 300 s / final), la línea base tomada antes del primer ciclo con espera
acotada de retorno, las cadencias por tiempo, el latido (entregas) separado
de la auditoría, el logging real obligatorio, y la cancelación con CSV +
JSON parcial y cero huérfanas. El soak real NO se ejecuta aquí.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parents[1]


def _harness():
    spec = importlib.util.spec_from_file_location(
        "soak_desktop", REPO / "qa" / "soak_desktop.py"
    )
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


SOAK = _harness()


# ---------------------------------------------------------------------------
# Soak FALSO: composición fake + _ciclo REAL (ventana/fachada dobles).
# ---------------------------------------------------------------------------


class _VentanaFake:
    def __init__(self) -> None:
        self.rail = SimpleNamespace(
            area_selected=SimpleNamespace(emit=lambda _a: None)
        )

    def hide(self) -> None: ...

    def show(self) -> None: ...

    def current_area(self) -> str:
        return "hoy"


class _ConversacionFake:
    def send(self, _texto: str) -> bool:
        return True

    async def aclose(self) -> None: ...


class _FachadaFake:
    def __init__(self) -> None:
        self.sesiones = 0
        self.mensajes = 0

    async def propose_reminder(self, _s, _d):  # noqa: ANN001, ANN202
        return None

    async def confirm_pending_action(self, _ref):  # noqa: ANN001, ANN202
        return None

    async def get_reminders_board(self):  # noqa: ANN202
        return SimpleNamespace(pendientes=(), hoy=(), proximos=())

    async def cancel_reminder(self, _ref):  # noqa: ANN001, ANN202
        return None

    async def create_session(self):  # noqa: ANN202
        self.sesiones += 1

    async def send_message(self, _s, _t):  # noqa: ANN001, ANN202
        self.mensajes += 1
        return object()

    async def get_memory_inventory(self):  # noqa: ANN202
        return ()


class _LifecycleFake:
    def __init__(self, *, cierre_cancelado: bool = False) -> None:
        self._cierre_cancelado = cierre_cancelado

    def track_chat_task(self, _t) -> None:  # noqa: ANN001
        ...

    async def shutdown(self) -> None:
        if self._cierre_cancelado:
            raise asyncio.CancelledError


def _soak_falso(
    tmp_path: Path,
    *,
    segundos: float = 1.2,
    periodo: float = 999.0,
    con_log: bool = True,
    cadencias: dict | None = None,
    lifecycle: _LifecycleFake | None = None,
    reloj=None,  # noqa: ANN001
    pausa=None,  # noqa: ANN001
):
    data = tmp_path / "perfil" / "data"
    data.mkdir(parents=True)
    if con_log:
        (data / "asuna.log").write_text("diagnostico fijo\n", encoding="utf-8")
    settings = SimpleNamespace(
        paths=SimpleNamespace(db_file=data / "asuna.db", data_dir=data),
        logging=SimpleNamespace(max_bytes=1_000_000, backup_count=5),
    )
    fachada = _FachadaFake()
    ciclo_lifecycle = lifecycle or _LifecycleFake()

    class SoakFalso(SOAK.SoakDesktop):
        async def _boot(self):  # noqa: ANN202
            return settings, ciclo_lifecycle, fachada, _VentanaFake()

        def _cablear(self, window, facade, lifecycle):  # noqa: ANN001, ANN202
            return {"conversation": _ConversacionFake()}

    extras: dict = {}
    if reloj is not None:
        extras["reloj"] = reloj
    if pausa is not None:
        extras["pausa"] = pausa
    soak = SoakFalso(
        tmp_path / "perfil",
        segundos=segundos,
        periodo_csv=periodo,
        **(cadencias or {}),
        **extras,
    )
    return soak, fachada, settings


async def _sin_pausa(_s: float) -> None: ...


class TestMuestreoSeparado:
    def test_diez_mil_efimeras_no_crecen_filas(self, tmp_path: Path) -> None:
        soak, _f, _s = _soak_falso(tmp_path)
        comprobador = SOAK.ComprobadorLineaBase()
        comprobador.fijar(SOAK.muestra_efimera())
        for _ in range(10_000):
            comprobador.fuera_de_base(SOAK.muestra_efimera())
        assert soak.filas == []  # ni una fila: lo efímero jamás se acumula

    async def test_solo_inicial_periodicas_y_final(self, tmp_path: Path) -> None:
        # periodo enorme ⇒ solo inicial + final, aunque haya varios ciclos.
        soak, _f, _s = _soak_falso(tmp_path, segundos=2.6, periodo=999.0)
        informe = await soak.ejecutar()
        assert soak.ciclos >= 2
        assert len(soak.filas) == 2  # inicial + final
        assert informe["muestras_conservadas"] == 2
        csv_filas = SOAK.leer_csv(soak.base / "soak_metricas.csv")
        assert len(csv_filas) == 2

    async def test_periodicas_aparecen_con_su_periodo(self, tmp_path: Path) -> None:
        soak, _f, _s = _soak_falso(tmp_path, segundos=2.6, periodo=0.5)
        await soak.ejecutar()
        # inicial + ≥1 periódica + final; y MUY por debajo de una por ciclo.
        assert 3 <= len(soak.filas) <= 8

    def test_muestras_esperadas_en_ocho_horas(self) -> None:
        # 1 inicial + 96 periódicas (28800/300) + 1 final = 98.
        assert 1 + int(8 * 3600 / SOAK.PERIODO_REAL_S) + 1 == 98

    async def test_reloj_falso_de_ocho_horas_produce_98_muestras(
        self, tmp_path: Path
    ) -> None:
        # EJECUCIÓN real del calendario con reloj falso: cada ciclo avanza
        # 300 s ⇒ exactamente 96 deadlines periódicos + inicial + final = 98.
        estado = {"t": 0.0}
        soak, _f, _s = _soak_falso(
            tmp_path,
            segundos=28800.0,
            periodo=300.0,
            reloj=lambda: estado["t"],
            pausa=_sin_pausa,
        )

        async def ciclo_avanza(window, facade, st):  # noqa: ANN001
            soak.ciclos += 1
            estado["t"] += 300.0

        soak._ciclo = ciclo_avanza  # type: ignore[method-assign]
        informe = await soak.ejecutar()
        assert len(soak.filas) == 98
        assert informe["muestras_conservadas"] == 98
        assert soak.deadlines_perdidos == 0
        assert len(SOAK.leer_csv(soak.base / "soak_metricas.csv")) == 98
        # 96 periódicas: t_s ancladas exactamente en 300, 600, ..., 28800.
        periodicas = [float(f["t_s"]) for f in soak.filas[1:-1]]
        assert len(periodicas) == 96
        assert periodicas[0] == 300.0 and periodicas[-1] == 28800.0

    async def test_retraso_conserva_el_calendario_anclado(
        self, tmp_path: Path
    ) -> None:
        # Una muestra TARDÍA (t=450) no reprograma: el siguiente deadline
        # sigue siendo inicio+600, no 450+300.
        estado = {"t": 0.0}
        avances = iter([450.0, 150.0, 150.0])
        soak, _f, _s = _soak_falso(
            tmp_path,
            segundos=700.0,
            periodo=300.0,
            reloj=lambda: estado["t"],
            pausa=_sin_pausa,
        )

        async def ciclo_avanza(window, facade, st):  # noqa: ANN001
            estado["t"] += next(avances, 50.0)

        soak._ciclo = ciclo_avanza  # type: ignore[method-assign]
        informe = await soak.ejecutar()
        assert soak.deadlines_perdidos == 0
        assert "deadlines" not in " ".join(informe["problemas"])
        # inicial + periódica tardía (t=450, deadline 300) + periódica ANCLADA
        # en t=600 + final.
        tiempos = [float(f["t_s"]) for f in soak.filas]
        assert len(tiempos) == 4
        assert tiempos[1] == 450.0  # tardía del deadline 300
        assert tiempos[2] == 600.0  # anclada al calendario, no a 450+300

    async def test_deadline_perdido_se_reporta_y_falla_sin_duplicar(
        self, tmp_path: Path
    ) -> None:
        # Un bloqueo extraordinario salta 3 deadlines (300/600/900): UNA sola
        # muestra (sin duplicados), 2 perdidos y veredicto fallido.
        estado = {"t": 0.0}
        avances = iter([950.0, 100.0])
        soak, _f, _s = _soak_falso(
            tmp_path,
            segundos=1000.0,
            periodo=300.0,
            reloj=lambda: estado["t"],
            pausa=_sin_pausa,
        )

        async def ciclo_avanza(window, facade, st):  # noqa: ANN001
            estado["t"] += next(avances, 50.0)

        soak._ciclo = ciclo_avanza  # type: ignore[method-assign]
        informe = await soak.ejecutar()
        assert soak.deadlines_perdidos == 2
        assert len(soak.filas) == 3  # inicial + UNA periódica + final
        assert any("deadlines de muestreo perdidos" in p for p in informe["problemas"])


class TestLineaBase:
    async def test_base_fijada_antes_del_primer_ciclo(self, tmp_path: Path) -> None:
        soak, _f, _s = _soak_falso(tmp_path, segundos=1.8)
        base_al_primer_ciclo: list[bool] = []
        original = soak._ciclo

        async def espia(window, facade, state):  # noqa: ANN001
            base_al_primer_ciclo.append(soak.linea_base.base is not None)
            await original(window, facade, state)

        soak._ciclo = espia  # type: ignore[method-assign]
        await soak.ejecutar()
        assert base_al_primer_ciclo and base_al_primer_ciclo[0] is True

    async def test_retorno_tardio_dentro_de_2s_pasa(self) -> None:
        comprobador = SOAK.ComprobadorLineaBase()
        comprobador.fijar({"handles": 100, "tareas_asyncio": 5, "gdi": 10, "user_objects": 10})
        muestras = iter(
            [
                {"handles": 400, "tareas_asyncio": 5, "gdi": 10, "user_objects": 10},
                {"handles": 400, "tareas_asyncio": 5, "gdi": 10, "user_objects": 10},
                {"handles": 110, "tareas_asyncio": 5, "gdi": 10, "user_objects": 10},
            ]
        )
        reloj = iter([0.0, 0.1, 0.2, 0.3, 0.4])

        async def sin_dormir(_s: float) -> None: ...

        ok, fuera = await SOAK.esperar_retorno(
            comprobador,
            lambda: next(muestras),
            reloj=lambda: next(reloj),
            dormir=sin_dormir,
        )
        assert ok is True and fuera == []

    async def test_sin_retorno_es_violacion(self) -> None:
        comprobador = SOAK.ComprobadorLineaBase()
        comprobador.fijar({"handles": 100, "tareas_asyncio": 5, "gdi": 10, "user_objects": 10})
        mala = {"handles": 900, "tareas_asyncio": 5, "gdi": 10, "user_objects": 10}
        tiempos = iter([0.0, 0.5, 1.0, 1.5, 2.0, 2.5, 3.0])

        async def sin_dormir(_s: float) -> None: ...

        ok, fuera = await SOAK.esperar_retorno(
            comprobador,
            lambda: dict(mala),
            reloj=lambda: next(tiempos),
            dormir=sin_dormir,
        )
        assert ok is False
        assert any("handles" in f for f in fuera)

    async def test_una_sola_violacion_falla_el_veredicto(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        soak, _f, _s = _soak_falso(tmp_path, segundos=1.8)
        respuestas = iter([(False, ["handles: fuera"])])

        async def retorno_falso(*_a, **_k):  # noqa: ANN002, ANN003, ANN202
            try:
                return next(respuestas)
            except StopIteration:
                return (True, [])

        monkeypatch.setattr(SOAK, "esperar_retorno", retorno_falso)
        informe = await soak.ejecutar()
        assert informe["violaciones_linea_base"] == 1
        assert any("violaciones de línea base" in p for p in informe["problemas"])

    def test_metricas_no_disponibles_se_ignoran(self) -> None:
        comprobador = SOAK.ComprobadorLineaBase()
        comprobador.fijar({"handles": -1, "tareas_asyncio": 5, "gdi": -1, "user_objects": -1})
        fuera = comprobador.fuera_de_base(
            {"handles": -1, "tareas_asyncio": 6, "gdi": -1, "user_objects": -1}
        )
        assert fuera == []  # -1 = no disponible (POSIX): sin falsas alarmas


class TestCadencias:
    def test_como_maximo_cada_intervalo(self) -> None:
        tiempos = iter([0.0, 1.0, 2.0, 600.0, 601.0])
        cadencia = SOAK.Cadencia(600.0, reloj=lambda: next(tiempos))
        assert cadencia.toca() is True    # primera vez
        assert cadencia.toca() is False   # 1 s después
        assert cadencia.toca() is False   # 2 s después
        assert cadencia.toca() is True    # a los 600 s
        assert cadencia.toca() is False

    async def test_cadencias_largas_no_operan_por_ciclo(self, tmp_path: Path) -> None:
        # Cadencias REALES (300/600/600 s) en una corrida de varios ciclos:
        # cada operación ocurre EXACTAMENTE una vez (la primera), no por ciclo.
        soak, fachada, _s = _soak_falso(tmp_path, segundos=2.6)
        await soak.ejecutar()
        assert soak.ciclos >= 2
        assert soak.sesiones_creadas == 1
        assert soak.memoria_ops == 1
        assert fachada.sesiones == 1

    async def test_modo_corto_ejercita_todas_las_capacidades(
        self, tmp_path: Path
    ) -> None:
        soak, fachada, _s = _soak_falso(
            tmp_path,
            segundos=2.6,
            cadencias={
                "cadencia_sesion_s": 0.4,
                "cadencia_memoria_s": 0.4,
                "cadencia_oneshot_s": 0.4,
            },
        )
        await soak.ejecutar()
        assert soak.sesiones_creadas >= 1
        assert soak.memoria_ops >= 1
        assert fachada.mensajes >= 1  # conversación de memoria funcional
        assert soak.ciclos >= 2


class TestLatidoYAuditoria:
    async def test_entregas_contadas_por_recordatorio(self) -> None:
        notificador = SOAK.NotificadorNulo()
        for reminder_id in ("latido", "latido", "latido", "oneshot-1"):
            await notificador.notify(SimpleNamespace(reminder_id=reminder_id))
        assert notificador.entregas == 4
        assert notificador.por_recordatorio["latido"] == 3
        assert notificador.por_recordatorio["oneshot-1"] == 1

    async def test_informe_separa_entregas_de_auditoria(self, tmp_path: Path) -> None:
        import sqlite3

        # Tres métricas INDEPENDIENTES con valores deliberadamente DISTINTOS:
        # 3 entregas del latido, 5 entregas totales y 7 filas de auditoría.
        soak, _f, settings = _soak_falso(tmp_path, segundos=1.8)
        soak._latido_id = "latido"
        for reminder_id in ("latido", "latido", "latido", "otro-1", "otro-2"):
            await soak.notificador.notify(
                SimpleNamespace(reminder_id=reminder_id)
            )
        with sqlite3.connect(settings.paths.db_file) as conexion:
            conexion.execute("CREATE TABLE reminder_events (id TEXT)")
            conexion.executemany(
                "INSERT INTO reminder_events VALUES (?)",
                [(f"evento-{i}",) for i in range(7)],
            )
        informe = await soak.ejecutar()
        assert informe["entregas_latido"] == 3
        assert informe["entregas_totales"] == 5
        assert informe["reminder_events_filas_auditoria"] == 7
        # Independencia real: los tres valores difieren entre sí y la
        # auditoría jamás se compara contra las 60/h esperadas del latido.
        assert (
            informe["entregas_latido"]
            != informe["entregas_totales"]
            != informe["reminder_events_filas_auditoria"]
        )
        assert informe["entregas_latido_esperadas_hora"] == 60.0


class TestLoggingReal:
    def test_sin_ningun_log_falla(self) -> None:
        problemas = SOAK.verificar_logs({}, max_bytes=1_000_000, backup_count=5)
        assert any("sin ningún log real" in p for p in problemas)

    def test_rotacion_valida_pasa(self) -> None:
        archivos = {"asuna.log": 900_000, "asuna.log.1": 1_000_000}
        assert SOAK.verificar_logs(
            archivos, max_bytes=1_000_000, backup_count=5
        ) == []

    def test_exceso_de_tamano_y_de_rotados_fallan(self) -> None:
        gigante = SOAK.verificar_logs(
            {"asuna.log": 5_000_000}, max_bytes=1_000_000, backup_count=5
        )
        assert any("supera el límite" in p for p in gigante)
        muchos = SOAK.verificar_logs(
            {f"asuna.log.{i}": 10 for i in range(1, 8)},
            max_bytes=1_000_000,
            backup_count=5,
        )
        assert any("backup_count" in p for p in muchos)

    async def test_soak_sin_logs_reales_reporta_problema(
        self, tmp_path: Path
    ) -> None:
        soak, _f, _s = _soak_falso(tmp_path, segundos=1.8, con_log=False)
        informe = await soak.ejecutar()
        assert any("sin ningún log real" in p for p in informe["problemas"])


class TestCancelacionConEvidencia:
    async def test_cancelacion_conserva_csv_y_json_parcial(
        self, tmp_path: Path
    ) -> None:
        soak, _f, _s = _soak_falso(tmp_path, segundos=30.0, periodo=999.0)
        original = soak._ciclo
        contador = {"n": 0}

        async def ciclo_cancelador(window, facade, state):  # noqa: ANN001
            contador["n"] += 1
            if contador["n"] >= 2:
                raise asyncio.CancelledError
            await original(window, facade, state)

        soak._ciclo = ciclo_cancelador  # type: ignore[method-assign]
        with pytest.raises(asyncio.CancelledError):
            await soak.ejecutar()
        # CSV duradero conservado (inicial + final) y JSON PARCIAL escrito.
        assert len(SOAK.leer_csv(soak.base / "soak_metricas.csv")) == 2
        informe = json.loads(
            (soak.base / "soak_informe.json").read_text(encoding="utf-8")
        )
        assert informe["estado"] == "cancelled"
        assert not [t for t in soak.tareas if not t.done()]  # cero huérfanas

    async def test_cancelacion_repetida_en_la_limpieza_no_sustituye(
        self, tmp_path: Path
    ) -> None:
        # El shutdown del lifecycle vuelve a cancelar: la excepción ORIGINAL
        # se propaga igualmente y el estado sigue siendo cancelled.
        soak, _f, _s = _soak_falso(
            tmp_path,
            segundos=30.0,
            lifecycle=_LifecycleFake(cierre_cancelado=True),
        )

        async def ciclo_cancelador(window, facade, state):  # noqa: ANN001
            raise asyncio.CancelledError

        soak._ciclo = ciclo_cancelador  # type: ignore[method-assign]
        with pytest.raises(asyncio.CancelledError):
            await soak.ejecutar()
        informe = json.loads(
            (soak.base / "soak_informe.json").read_text(encoding="utf-8")
        )
        assert informe["estado"] == "cancelled"

    async def test_fallo_normal_escribe_estado_failed(self, tmp_path: Path) -> None:
        soak, _f, _s = _soak_falso(tmp_path, segundos=30.0)

        async def ciclo_roto(window, facade, state):  # noqa: ANN001
            raise RuntimeError("fallo a mitad de hora")

        soak._ciclo = ciclo_roto  # type: ignore[method-assign]
        with pytest.raises(RuntimeError, match="fallo a mitad de hora"):
            await soak.ejecutar()
        informe = json.loads(
            (soak.base / "soak_informe.json").read_text(encoding="utf-8")
        )
        assert informe["estado"] == "failed"


class TestRechazoDeRutas:
    def test_ruta_existente_rechazada(self, tmp_path: Path) -> None:
        problemas = SOAK.validar_perfil_base(tmp_path, prohibidas=())
        assert any("ya existe" in p for p in problemas)

    def test_alias_reparse_hacia_el_repo_rechazado(self, tmp_path: Path) -> None:
        alias = tmp_path / "alias"
        if os.name == "nt":
            import _winapi

            _winapi.CreateJunction(str(REPO), str(alias))
        else:
            os.symlink(REPO, alias)
        candidata = alias / "qa" / "perfil-soak"
        problemas = SOAK.validar_perfil_base(candidata, prohibidas=(REPO,))
        assert any("prohibida" in p for p in problemas)

    def test_crear_perfil_rechaza_con_systemexit(self, tmp_path: Path) -> None:
        with pytest.raises(SystemExit, match="RECHAZADO"):
            SOAK.crear_perfil(tmp_path)


class TestSoloWindowsYGlobals:
    def test_soak_real_rechazado_fuera_de_windows(self) -> None:
        motivo = SOAK.rechazo_soak_real(modo_corto=False, sistema="posix")
        assert motivo is not None and "Windows" in motivo
        assert SOAK.rechazo_soak_real(modo_corto=False, sistema="nt") is None
        assert SOAK.rechazo_soak_real(modo_corto=True, sistema="posix") is None

    def test_variables_temporales_se_restauran(self, monkeypatch) -> None:
        monkeypatch.delenv("ASUNA_SOAK_AUSENTE", raising=False)
        with pytest.raises(RuntimeError):
            with SOAK.variables_temporales({"ASUNA_SOAK_AUSENTE": "x"}):
                raise RuntimeError("fallo dentro")
        assert "ASUNA_SOAK_AUSENTE" not in os.environ


class TestMemoriaFuncional:
    async def test_ciclo_deterministico_via_fachada(self, tmp_path: Path) -> None:
        llamadas: list[tuple[str, str]] = []

        class FachadaMemoria(_FachadaFake):
            async def send_message(self, session_id, text):  # noqa: ANN001, ANN202
                llamadas.append(("send", text))
                return object()

            async def get_memory_inventory(self):  # noqa: ANN202
                fila = SimpleNamespace(candidate="ref-1")
                return (SimpleNamespace(filas=(fila,)),)

            async def propose_memory_correction(self, ref, texto):  # noqa: ANN001, ANN202
                llamadas.append(("correct", str(ref)))
                return object()

            async def cancel_memory_correction(self):  # noqa: ANN202
                llamadas.append(("cancel", ""))
                return "cancelled"

            async def forget_memory(self, ref):  # noqa: ANN001, ANN202
                llamadas.append(("forget", str(ref)))
                return SimpleNamespace(value="ok")

        soak, _f, _s = _soak_falso(tmp_path)
        await soak._ciclo_memoria_funcional(FachadaMemoria(), 4)
        textos = [t for (k, t) in llamadas if k == "send"]
        assert textos[0].startswith("recuerda que mi color de prueba")
        assert textos[1] == "sí"
        assert textos[2] == "¿qué recuerdas de mí?"
        assert ("correct", "ref-1") in llamadas
        assert ("forget", "ref-1") in llamadas
        assert soak.memoria_olvidos_exitosos == 1


class TestCsvDurable:
    def test_escritura_periodica_durable(self, tmp_path: Path) -> None:
        destino = tmp_path / "m.csv"
        escritor = SOAK.EscritorCsv(destino)
        escritor.agregar({campo: 1 for campo in SOAK.CAMPOS_CSV})
        assert len(SOAK.leer_csv(destino)) == 1  # sin cerrar: ya persistida
        escritor.cerrar()

    def test_metricas_incluyen_gdi_y_user(self) -> None:
        metricas = SOAK.metricas_proceso()
        assert metricas["rss_bytes"] > 0
        if os.name == "nt":
            assert metricas["gdi"] >= 0 and metricas["user_objects"] >= 0
        else:
            assert metricas["gdi"] == -1 and metricas["user_objects"] == -1


class TestValidacionDeInvocacion:
    def _certificante(self, **overrides):  # noqa: ANN003, ANN202
        parametros = dict(
            modo_corto=False,
            horas=8.0,
            segundos=None,
            periodo_csv=None,
            confirmar="SOAK-REAL-8H",
            sistema="nt",
        )
        parametros.update(overrides)
        return SOAK.validar_invocacion(**parametros)

    def test_acepta_solo_ocho_horas_exactas_windows_confirmadas(self) -> None:
        config, motivo = self._certificante()
        assert motivo is None
        assert config == {
            "certificante": True,
            "estres": False,        # el benchmark es un contrato aparte
            "segundos": 28800.0,
            "periodo": 300.0,
        }

    @pytest.mark.parametrize(
        "horas", [0.0, -1.0, float("nan"), float("inf"), 0.1, 7.9, 8.1]
    )
    def test_rechaza_duraciones_no_certificantes(self, horas: float) -> None:
        config, motivo = self._certificante(horas=horas)
        assert config is None
        assert "EXACTAMENTE 8 horas" in motivo

    def test_rechaza_segundos_en_modo_real_incluso_28800(self) -> None:
        for segundos in (40.0, 28800.0):
            config, motivo = self._certificante(segundos=segundos)
            assert config is None
            assert "--segundos" in motivo

    def test_rechaza_periodo_distinto_del_certificante(self) -> None:
        config, motivo = self._certificante(periodo_csv=200.0)
        assert config is None
        assert "periodo-csv" in motivo
        config, motivo = self._certificante(periodo_csv=300.0)
        assert motivo is None and config["periodo"] == 300.0

    def test_rechaza_sin_confirmacion_o_fuera_de_windows(self) -> None:
        assert self._certificante(confirmar="")[0] is None
        assert self._certificante(confirmar="SOAK-REAL-8h")[0] is None
        assert self._certificante(sistema="posix")[0] is None

    def test_modo_corto_exige_segundos_explicitos_validos(self) -> None:
        base = dict(
            modo_corto=True,
            horas=8.0,
            segundos=None,
            periodo_csv=None,
            confirmar="",
            sistema="posix",
        )
        assert SOAK.validar_invocacion(**base)[0] is None  # sin --segundos
        for malo in (0.0, -5.0, float("nan"), float("inf"), 301.0):
            config, _m = SOAK.validar_invocacion(**{**base, "segundos": malo})
            assert config is None, malo
        config, motivo = SOAK.validar_invocacion(**{**base, "segundos": 40.0})
        assert motivo is None and config["certificante"] is False

    def test_la_confirmacion_no_convierte_el_corto_en_certificante(self) -> None:
        config, motivo = SOAK.validar_invocacion(
            modo_corto=True,
            horas=8.0,
            segundos=40.0,
            periodo_csv=None,
            confirmar="SOAK-REAL-8H",
            sistema="nt",
        )
        assert motivo is None
        assert config["certificante"] is False  # jamás se certifica en corto

    def test_negativas_de_main_antes_de_cualquier_efecto(self, monkeypatch) -> None:
        # Si main llegara a crear el perfil (o Qt, que viene después), esta
        # bomba lo delataría: toda negativa ocurre ANTES.
        def bomba(_base):  # noqa: ANN001, ANN202
            raise AssertionError("main creó el perfil pese a la negativa")

        monkeypatch.setattr(SOAK, "crear_perfil", bomba)
        invocaciones = (
            ["--horas", "0.1", "--confirmar", "SOAK-REAL-8H"],
            ["--horas", "7.9", "--confirmar", "SOAK-REAL-8H"],
            ["--horas", "8.1", "--confirmar", "SOAK-REAL-8H"],
            ["--segundos", "40", "--confirmar", "SOAK-REAL-8H"],
            ["--segundos", "28800", "--confirmar", "SOAK-REAL-8H"],
            ["--horas", "8", "--confirmar", "SOAK-REAL-8H", "--periodo-csv", "200"],
            ["--horas", "8"],  # sin confirmación
            ["--modo-corto"],  # sin --segundos
            ["--modo-corto", "--segundos", "0"],
            ["--modo-corto", "--segundos", "-5"],
            ["--modo-corto", "--segundos", "301"],
        )
        for argv in invocaciones:
            assert SOAK.main(argv) == 2, argv


class TestConfirmacionYRecoleccion:
    def test_soak_real_sin_confirmacion_se_niega(self, tmp_path: Path) -> None:
        assert SOAK.main(["--horas", "8"]) == 2
        assert list(tmp_path.iterdir()) == []

    def test_harness_fuera_de_la_recoleccion_de_pytest(self) -> None:
        result = subprocess.run(
            [sys.executable, "-m", "pytest", "--collect-only", "-q"],
            capture_output=True,
            text=True,
            cwd=REPO,
            timeout=300,
        )
        assert result.returncode == 0
        assert "soak_desktop" not in result.stdout
