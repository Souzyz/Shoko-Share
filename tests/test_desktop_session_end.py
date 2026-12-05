"""Pruebas del fin de sesión de Windows y la segunda instancia (C10.4).

Cubren F-3/R-6: coordinador de fin de sesión best-effort NO bloqueante (señal
como disparador, idempotente, nunca oculta), segunda instancia sin AppContext, y
la integridad ante terminación forzada demostrada con transacciones + WAL sobre
una base de datos DESECHABLE (no bloqueando).

La prueba de terminación forzada usa `Popen.kill()`: en Windows es
`TerminateProcess` (certifica el caso Windows); en WSL/POSIX es `SIGKILL`
(equivalente, NO certifica Windows). Se etiqueta con honestidad.
"""

from __future__ import annotations

import asyncio
import inspect
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
from pydantic import SecretStr

from asuna.config.settings import AsunaSettings
from asuna.interfaces.desktop.lifecycle import DesktopLifecycle
from asuna.interfaces.desktop.main_window import decide_window_close
from asuna.interfaces.desktop.session_end import SessionEndCoordinator
from asuna.interfaces.desktop.single_instance import (
    ALREADY_OPEN_MESSAGE,
    InMemoryGuard,
)
from asuna.storage.db import Database
from asuna.security.secrets import generate_master_key


# ---------------------------------------------------------------------------
# commitDataRequest en el Qt REAL fijado (defecto atrapado por el smoke C10.7:
# setFallbackSessionManagementEnabled NO existe en PySide6/Qt 6.11.1 y tumbaba
# el arranque congelado con AttributeError).
# ---------------------------------------------------------------------------

DESKTOP_DIR = Path(__file__).resolve().parents[1] / "src" / "asuna" / "interfaces" / "desktop"


class TestCommitDataRequestReal:
    def test_api_inexistente_prohibida_en_el_camino_desktop(self) -> None:
        # Regresión ESTRICTA: el símbolo no puede volver a aparecer en NINGÚN
        # módulo del camino Desktop — ni como llamada, ni con hasattr/try como
        # disfraz, ni siquiera mencionado en un comentario.
        for path in DESKTOP_DIR.rglob("*.py"):
            text = path.read_text(encoding="utf-8")
            assert "setFallbackSessionManagementEnabled" not in text, (
                f"{path.name} reintroduce la API inexistente"
            )

    def test_qapplication_fijado_no_tiene_esa_api(self, qtbot) -> None:
        # En la versión FIJADA (PySide6==6.11.1) la API no existe: si algún
        # día apareciera, esta prueba obliga a re-decidir explícitamente.
        from PySide6.QtWidgets import QApplication

        app = QApplication.instance()
        assert not hasattr(app, "setFallbackSessionManagementEnabled")

    def test_commit_data_request_existe_y_conecta_directo(self, qtbot) -> None:
        # commitDataRequest existe en el QApplication real y la conexión
        # DIRECTA es realizable (sin fallback, sin API dinámica).
        from PySide6.QtCore import Qt
        from PySide6.QtWidgets import QApplication

        app = QApplication.instance()
        assert hasattr(app, "commitDataRequest")

        def _handler(*_args: object) -> None: ...

        conexion = app.commitDataRequest.connect(
            _handler, Qt.ConnectionType.DirectConnection
        )
        assert conexion
        app.commitDataRequest.disconnect(_handler)

    def test_run_desktop_conecta_directo_sin_api_inexistente(self) -> None:
        # Estructural sobre el código real: la señal se conecta con
        # DirectConnection y la inicialización no invoca API inexistente.
        from asuna.interfaces.desktop import app as app_module

        source = inspect.getsource(app_module.run_desktop)
        assert "commitDataRequest.connect(" in source
        assert "Qt.ConnectionType.DirectConnection" in source
        assert "setFallbackSessionManagementEnabled" not in source

    def test_callback_programa_un_solo_cierre_sin_dialogos(self, qtbot) -> None:
        # Emisión simulada del callback (misma forma que _on_commit_data en
        # run_desktop): marca fin de sesión, programa UNA vez el cierre y
        # regresa de inmediato; emisiones repetidas no duplican; jamás abre
        # diálogos ni bombea eventos.
        from PySide6.QtWidgets import QApplication, QMessageBox

        cierres: list[str] = []
        coordinator = SessionEndCoordinator(
            request_close=lambda: cierres.append("cierre")
        )

        def _on_commit_data(*_args: object) -> None:
            coordinator.on_session_end()

        antes = time.monotonic()
        _on_commit_data(object())
        _on_commit_data(object())  # repetida: no duplica
        duracion = time.monotonic() - antes
        assert cierres == ["cierre"]
        assert coordinator.session_end is True
        assert duracion < 0.5  # regresa de inmediato, sin bloquear
        abiertos = [
            w
            for w in QApplication.topLevelWidgets()
            if isinstance(w, QMessageBox)
        ]
        assert abiertos == []  # cero diálogos


# ---------------------------------------------------------------------------
# Cierre coordinado SIN REBOTE (defecto atrapado por el smoke C10.7: el
# `closeEvent` ignoraba SIEMPRE, así que `app.quit()` pedía cerrar la ventana,
# esta lo rechazaba y volvía a emitir `close_requested` → otra limpieza →
# `app.quit()` → bucle infinito; el proceso nunca salía).
# ---------------------------------------------------------------------------


class TestCierreSinRebote:
    def test_x_normal_ignora_y_emite_una_solicitud(self, qtbot) -> None:
        from PySide6.QtGui import QCloseEvent

        from asuna.interfaces.desktop.main_window import MainWindow

        window = MainWindow()
        qtbot.addWidget(window)
        emitidas: list[int] = []
        window.close_requested.connect(lambda: emitidas.append(1))
        evento = QCloseEvent()
        evento.accept()  # estado inicial contrario, para ver el ignore real
        window.closeEvent(evento)
        assert evento.isAccepted() is False  # ignora: no cierra por su cuenta
        assert emitidas == [1]               # y delega la decisión UNA vez
        assert window.cierre_definitivo_autorizado() is False

    def test_cierre_definitivo_acepta_y_no_emite(self, qtbot) -> None:
        from PySide6.QtGui import QCloseEvent

        from asuna.interfaces.desktop.main_window import MainWindow

        window = MainWindow()
        qtbot.addWidget(window)
        emitidas: list[int] = []
        window.close_requested.connect(lambda: emitidas.append(1))
        window.permitir_cierre_definitivo()
        assert window.cierre_definitivo_autorizado() is True
        evento = QCloseEvent()
        evento.ignore()
        window.closeEvent(evento)
        assert evento.isAccepted() is True   # acepta el cierre real
        assert emitidas == []                # y JAMÁS vuelve a pedir cierre
        # Repetido: sigue aceptando y sin emitir (nada de rebote).
        otro = QCloseEvent()
        otro.ignore()
        window.closeEvent(otro)
        assert otro.isAccepted() is True
        assert emitidas == []

    def test_solicitudes_repetidas_reservan_un_solo_cierre(self) -> None:
        from asuna.interfaces.desktop.app import reservar_cierre

        state: dict[str, object] = {}
        assert reservar_cierre(state) is True     # primera: programa
        assert reservar_cierre(state) is False    # clic repetido
        assert reservar_cierre(state) is False    # ✕ repetida
        assert reservar_cierre(state) is False    # fin de sesión concurrente
        assert state["cerrando"] is True

    def test_reserva_independiente_por_proceso(self) -> None:
        from asuna.interfaces.desktop.app import reservar_cierre

        # Sin globals: dos estados distintos no se contaminan entre sí.
        a: dict[str, object] = {}
        b: dict[str, object] = {}
        assert reservar_cierre(a) is True
        assert reservar_cierre(b) is True

    def test_run_desktop_usa_la_guarda_y_el_permiso(self) -> None:
        # Estructural sobre el código REAL: la guarda se consulta antes de
        # crear la tarea y el permiso se activa entre la limpieza y quit().
        from asuna.interfaces.desktop import app as app_module

        source = inspect.getsource(app_module.run_desktop)
        assert "if not reservar_cierre(state):" in source
        pos_limpieza = source.index("await close_ui_and_lifecycle(")
        pos_permiso = source.index("window.permitir_cierre_definitivo()")
        # El `app.quit()` relevante es el del CIERRE (hay otro anterior en la
        # rama de segunda instancia, que no muestra la ventana principal).
        pos_quit = source.index("app.quit()", pos_permiso)
        assert pos_limpieza < pos_permiso < pos_quit
        # La guarda se consulta ANTES de crear la tarea de cierre.
        pos_guarda = source.index("if not reservar_cierre(state):")
        pos_spawn = source.index("spawn(_shutdown_and_quit())", pos_guarda)
        assert pos_guarda < pos_spawn

    def test_x_sigue_ocultando_a_bandeja_en_uso_normal(self) -> None:
        # Regresión de la política: con bandeja y sin fin de sesión, la ✕
        # OCULTA; el resto de rutas (Gate, sin bandeja, logout) cierran.
        assert decide_window_close(False, True, session_end=False) == "hide"
        assert decide_window_close(True, True, session_end=False) == "quit"
        assert decide_window_close(False, False, session_end=False) == "quit"
        assert decide_window_close(False, True, session_end=True) == "quit"

    def test_integracion_real_el_proceso_sale_con_cero(self) -> None:
        """Integración REAL en un SUBPROCESO aislado (QApplication + qasync +
        MainWindow + `close_ui_and_lifecycle` reales), con salvaguarda FINITA.
        Mide lo mismo que el smoke: el CÓDIGO DE SALIDA del proceso. Antes del
        arreglo, el rebote de `closeEvent` impedía terminar (rc≠0); ahora el
        loop termina solo, la limpieza corre UNA vez, los recursos se cierran,
        no quedan tareas huérfanas y el proceso sale con 0. Aislado en su
        propio proceso para no tocar la QApplication compartida de la suite."""
        guion = r"""
import asyncio, sys
import qasync
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication
from asuna.interfaces.desktop.app import close_ui_and_lifecycle, reservar_cierre
from asuna.interfaces.desktop.main_window import MainWindow

app = QApplication.instance() or QApplication([])
app.setQuitOnLastWindowClosed(False)
window = MainWindow()
window.show()

limpiezas = []
recursos = {"scheduler": "abierto", "db": "abierta", "mutex": "tomado"}
salvaguarda = {"disparada": False}

class LifecycleFalso:
    async def shutdown(self):
        recursos["scheduler"] = "cerrado"
        recursos["db"] = "cerrada"
        recursos["mutex"] = "liberado"

class ControladorFalso:
    def __init__(self):
        self.cerrado = False
    async def aclose(self):
        self.cerrado = True

controlador = ControladorFalso()
loop = qasync.QEventLoop(app)
asyncio.set_event_loop(loop)
tareas = set()
estado = {}

def spawn(coro):
    tarea = asyncio.ensure_future(coro)
    tareas.add(tarea)
    tarea.add_done_callback(tareas.discard)
    return tarea

async def _shutdown_and_quit():
    limpiezas.append(1)
    await close_ui_and_lifecycle(
        [controlador], LifecycleFalso(), tareas, asyncio.current_task()
    )
    window.permitir_cierre_definitivo()
    app.quit()

def on_quit():
    if not reservar_cierre(estado):
        return
    spawn(_shutdown_and_quit())

window.close_requested.connect(on_quit)

def marcar_salvaguarda():
    salvaguarda["disparada"] = True
    app.quit()

QTimer.singleShot(300, window.close)   # X real
QTimer.singleShot(900, window.close)   # X repetida: no debe duplicar
QTimer.singleShot(15000, marcar_salvaguarda)   # tope FINITO

with loop:
    loop.run_forever()

problemas = []
if salvaguarda["disparada"]:
    problemas.append("el loop no termino solo")
if limpiezas != [1]:
    problemas.append("limpiezas=%r (rebote)" % (limpiezas,))
if not controlador.cerrado:
    problemas.append("controlador no cerrado")
if recursos != {"scheduler": "cerrado", "db": "cerrada", "mutex": "liberado"}:
    problemas.append("recursos=%r" % (recursos,))
vivas = [t for t in tareas if not t.done()]
if vivas:
    problemas.append("tareas huerfanas=%d" % len(vivas))
if not window.cierre_definitivo_autorizado():
    problemas.append("sin permiso de cierre definitivo")
if problemas:
    print("PROBLEMAS:", "; ".join(problemas))
    sys.exit(2)
print("CIERRE_OK")
sys.exit(0)
"""
        entorno = {
            nombre: valor
            for nombre, valor in os.environ.items()
            if not nombre.startswith("ASUNA_")
        }
        entorno["QT_QPA_PLATFORM"] = "offscreen"
        resultado = subprocess.run(
            [sys.executable, "-c", guion],
            capture_output=True,
            text=True,
            timeout=180,
            env=entorno,
        )
        assert "CIERRE_OK" in resultado.stdout, (
            f"stdout={resultado.stdout!r} stderr={resultado.stderr[-800:]!r}"
        )
        # Lo que medía el smoke: el proceso sale con CERO.
        assert resultado.returncode == 0, resultado.stdout + resultado.stderr


# ---------------------------------------------------------------------------
# Coordinador de fin de sesión (F-3)
# ---------------------------------------------------------------------------


class TestSessionEndCoordinator:
    def test_sets_flag_and_schedules_close_once(self) -> None:
        calls: list[str] = []
        coord = SessionEndCoordinator(request_close=lambda: calls.append("close"))
        assert coord.session_end is False
        coord.on_session_end()
        assert coord.session_end is True
        # Idempotente: varios disparos ⇒ una sola programación de cierre.
        coord.on_session_end()
        coord.on_session_end()
        assert calls == ["close"]

    def test_returns_immediately_without_running_close(self) -> None:
        # `request_close` solo PROGRAMA; el coordinador no espera su resultado.
        state = {"scheduled": False, "completed": False}

        def schedule() -> None:
            state["scheduled"] = True  # el cierre real ocurriría luego

        coord = SessionEndCoordinator(request_close=schedule)
        coord.on_session_end()
        assert state["scheduled"] is True
        assert state["completed"] is False  # nunca se bloqueó a esperar el cierre

    def test_no_nested_loop_or_pumping(self) -> None:
        # Barrido estructural: el coordinador jamás bombea el loop de Qt.
        src = inspect.getsource(SessionEndCoordinator)
        for forbidden in ("processEvents", "QEventLoop", "exec_", ".exec(", "sleep"):
            assert forbidden not in src


class TestCloseDecisionDuringSessionEnd:
    def test_session_end_always_quits_never_hides(self) -> None:
        # Aunque haya bandeja y no estemos en Gate, un fin de sesión CIERRA.
        assert decide_window_close(
            gate_mode=False, tray_available=True, session_end=True
        ) == "quit"

    def test_normal_behavior_preserved_without_session_end(self) -> None:
        assert decide_window_close(gate_mode=False, tray_available=True) == "hide"
        assert decide_window_close(gate_mode=False, tray_available=False) == "quit"
        assert decide_window_close(gate_mode=True, tray_available=True) == "quit"


# ---------------------------------------------------------------------------
# Segunda instancia (R-6)
# ---------------------------------------------------------------------------


class TestSecondInstance:
    def test_message_text_is_exact(self) -> None:
        assert ALREADY_OPEN_MESSAGE == "Shoko ya está abierta."

    async def test_builds_nothing_when_already_running(self) -> None:
        # Una segunda instancia NO abre base, proveedor, scheduler ni fachada.
        registry: set[str] = set()
        settings = AsunaSettings(master_key=SecretStr(generate_master_key()))
        built = {"app": 0, "scheduler": 0}

        async def spy_app(_settings):
            built["app"] += 1
            raise AssertionError("no debe construirse AppContext")

        def spy_scheduler(_app, _settings):
            built["scheduler"] += 1
            raise AssertionError("no debe construirse scheduler")

        InMemoryGuard(registry).acquire()  # el candado ya está tomado
        second = DesktopLifecycle(
            settings,
            InMemoryGuard(registry),
            app_builder=spy_app,
            scheduler_builder=spy_scheduler,
        )
        result = await second.start()
        assert result.status == "already_running"
        assert result.facade is None
        assert built == {"app": 0, "scheduler": 0}


# ---------------------------------------------------------------------------
# Integridad ante terminación forzada (F-3)
# ---------------------------------------------------------------------------


_AUX_SCRIPT = '''\
import asyncio
import sys
from pathlib import Path

from asuna.storage.db import Database


async def main() -> None:
    db_path = Path(sys.argv[1])
    ready = Path(sys.argv[2])
    db = Database(db_path)
    await db.run(lambda c: c.execute("CREATE TABLE t (v TEXT)"))

    def commit_prior(c):
        c.execute("BEGIN")
        c.execute("INSERT INTO t VALUES ('prior')")
        c.execute("COMMIT")

    await db.run(commit_prior)

    def begin_partial(c):
        c.execute("BEGIN IMMEDIATE")
        c.execute("INSERT INTO t VALUES ('partial')")

    # Transaccion ABIERTA sin commit: queda viva en la conexion.
    await db.run(begin_partial)
    ready.write_text("ready", encoding="utf-8")
    while True:
        await asyncio.sleep(3600)


asyncio.run(main())
'''


async def _read_values(db_path: Path) -> list[str]:
    db = Database(db_path)
    try:
        rows = await db.run(lambda c: c.execute("SELECT v FROM t").fetchall())
        return [row[0] for row in rows]
    finally:
        await db.close()


def test_forced_termination_preserves_committed_discards_uncommitted(
    tmp_path: Path,
) -> None:
    """Un proceso auxiliar escribe datos COMMITEADOS y luego abre una
    transacción sin cerrar. Se le TERMINA de forma forzada a mitad. Al reabrir la
    base desechable: los datos previos sobreviven (WAL recuperado) y la
    transacción parcial no aparece. Mecanismo: TerminateProcess en Windows,
    SIGKILL en POSIX/WSL."""
    db_path = tmp_path / "disposable.db"
    ready = tmp_path / "ready.flag"
    script = tmp_path / "aux_writer.py"
    script.write_text(_AUX_SCRIPT, encoding="utf-8")

    env = dict(os.environ)
    src = Path(__file__).resolve().parents[1] / "src"
    env["PYTHONPATH"] = str(src) + os.pathsep + env.get("PYTHONPATH", "")

    proc = subprocess.Popen(
        [sys.executable, str(script), str(db_path), str(ready)], env=env
    )
    try:
        deadline = time.time() + 30
        while not ready.exists() and time.time() < deadline:
            if proc.poll() is not None:
                raise AssertionError(
                    f"el proceso auxiliar terminó antes de tiempo ({proc.returncode})"
                )
            time.sleep(0.05)
        assert ready.exists(), "el auxiliar no llegó a mitad de escritura"
        proc.kill()  # TerminateProcess (Windows) / SIGKILL (POSIX)
        proc.wait(timeout=30)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=10)

    values = asyncio.run(_read_values(db_path))
    assert "prior" in values  # commiteado antes del kill: sobrevive
    assert "partial" not in values  # transacción abierta: descartada
