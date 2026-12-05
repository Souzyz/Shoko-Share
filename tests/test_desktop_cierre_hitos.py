"""Hitos diagnósticos del cierre coordinado (C10.7, instrumentación).

La matriz real sobre RC3 demostró que «Cerrar ASUNA» no termina el proceso
congelado y la suite no reproduce el atasco (la integración de MC-A usa
dobles). Estos hitos NO corrigen nada: dejan constancia persistente de qué
etapa del cierre comenzó y cuál no terminó, para atrapar el `await` exacto.

Contratos probados aquí:
- orden COMPLETO de hitos en un cierre exitoso real (lifecycle real,
  AppContext real, Database real, scheduler falso despertable);
- el marcador anterior a un `await` bloqueado queda PERSISTIDO en el archivo
  y el posterior no (vaciado real antes del siguiente `await`);
- los hitos son constantes cerradas sin contenido, rutas, claves ni objetos;
- fallos y cancelaciones conservan la semántica actual del cierre;
- los hitos sobreviven en `asuna.log` con el logging real y nivel por defecto.
"""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import SecretStr

from asuna.app import AppContext
from asuna.config.settings import AsunaSettings, PathsSettings
from asuna.interfaces.desktop.app import close_ui_and_lifecycle
from asuna.interfaces.desktop.lifecycle import DesktopLifecycle
from asuna.interfaces.desktop.single_instance import InMemoryGuard
from asuna.logging_setup import _MANAGED_TAG, setup_logging
from asuna.security.secrets import generate_master_key
from asuna.shutdown_trace import hito
from asuna.storage.db import Database

PREFIJO = "shutdown.stage="

# Conjunto CERRADO de identificadores válidos (el único vocabulario que los
# hitos pueden emitir; cualquier otro marcador es una regresión).
ETAPAS_VALIDAS = frozenset({
    "ui.entrada",
    "controlador.status.inicio", "controlador.status.fin",
    "controlador.memory.inicio", "controlador.memory.fin",
    "controlador.reminders.inicio", "controlador.reminders.fin",
    "controlador.conversation.inicio", "controlador.conversation.fin",
    "controlador.otro.inicio", "controlador.otro.fin",
    "lifecycle.shutdown.entrada", "lifecycle.shutdown.salida",
    "fachada.begin_closing.inicio", "fachada.begin_closing.fin",
    "fachada.purge.inicio", "fachada.purge.fin",
    "scheduler.stop_set.inicio", "scheduler.stop_set.fin",
    "scheduler.espera_tarea.inicio", "scheduler.espera_tarea.fin",
    "scheduler.adapter.inicio", "scheduler.adapter.fin",
    "chat.cancelacion.inicio", "chat.cancelacion.fin",
    "appcontext.close.inicio", "appcontext.close.fin",
    "appcontext.proveedor.inicio", "appcontext.proveedor.fin",
    "appcontext.db.inicio", "appcontext.db.fin",
    "db.executor.envio", "db.executor.retorno", "db.executor.shutdown_fin",
    "mutex.liberacion.inicio", "mutex.liberacion.fin",
    "drain.inicio", "drain.fin",
    "permiso_definitivo.inicio", "permiso_definitivo.fin",
    "app_quit.inicio", "app_quit.fin",
})

ORDEN_ESPERADO_CIERRE_EXITOSO = [
    "controlador.status.inicio", "controlador.status.fin",
    "controlador.memory.inicio", "controlador.memory.fin",
    "controlador.reminders.inicio", "controlador.reminders.fin",
    "controlador.conversation.inicio", "controlador.conversation.fin",
    "lifecycle.shutdown.entrada",
    "fachada.begin_closing.inicio", "fachada.begin_closing.fin",
    "fachada.purge.inicio", "fachada.purge.fin",
    "scheduler.stop_set.inicio", "scheduler.stop_set.fin",
    "scheduler.espera_tarea.inicio", "scheduler.espera_tarea.fin",
    "scheduler.adapter.inicio", "scheduler.adapter.fin",
    "chat.cancelacion.inicio", "chat.cancelacion.fin",
    "appcontext.close.inicio",
    "appcontext.proveedor.inicio", "appcontext.proveedor.fin",
    "appcontext.db.inicio",
    "db.executor.envio", "db.executor.retorno", "db.executor.shutdown_fin",
    "appcontext.db.fin",
    "appcontext.close.fin",
    "mutex.liberacion.inicio", "mutex.liberacion.fin",
    "lifecycle.shutdown.salida",
    "drain.inicio", "drain.fin",
]


class ProveedorFalso:
    name = "fake"

    async def close(self) -> None:
        return None


class SchedulerFalso:
    """Runner despertable por `stop` (como el real) con aclose trivial."""

    async def run_forever(self, stop: asyncio.Event) -> None:
        await stop.wait()

    async def aclose(self) -> None:
        return None

    def avisos_backend(self):  # noqa: ANN201 - declaración explícita (C9)
        from asuna.interfaces.presentation.runtime import AvisosBackend

        return AvisosBackend.CONFIGURADO


class ControladorFalso:
    def __init__(self) -> None:
        self.cerrado = False

    async def aclose(self) -> None:
        self.cerrado = True


class ControladorBloqueado:
    """aclose que NO despierta hasta que se libere el evento (el escenario
    real del atasco: un await que no vuelve)."""

    def __init__(self) -> None:
        self.libera = asyncio.Event()

    async def aclose(self) -> None:
        await self.libera.wait()


class ControladorQueFalla:
    async def aclose(self) -> None:
        raise RuntimeError("fallo sintético")


def _settings(tmp_path: Path | None = None) -> AsunaSettings:
    key = SecretStr(generate_master_key())
    if tmp_path is None:
        return AsunaSettings(master_key=key)
    return AsunaSettings(
        master_key=key,
        paths=PathsSettings(
            data_dir=tmp_path / "data", persona_dir=tmp_path / "persona"
        ),
    )


def _app_real(settings: AsunaSettings, tmp_path: Path) -> AppContext:
    """AppContext REAL (su `close` es el instrumentado) con Database real y
    proveedor falso; los servicios ajenos al cierre son objetos inertes."""
    return AppContext(
        settings=settings,
        db=Database(tmp_path / "hitos.db"),
        provider=ProveedorFalso(),
        budget=object(),
        conversation=object(),
        session=None,
        memory_service=None,
        reminder_service=None,
    )


@pytest.fixture()
def hitos() -> list[str]:
    """Captura de hitos DIRECTA en el logger `asuna.shutdown` (inmune a la
    configuración global de handlers/propagación de otras pruebas)."""
    mensajes: list[str] = []

    class _Captura(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            mensajes.append(record.getMessage())

    logger = logging.getLogger("asuna.shutdown")
    captura = _Captura(level=logging.INFO)
    nivel_previo = logger.level
    logger.addHandler(captura)
    logger.setLevel(logging.INFO)
    try:
        yield mensajes
    finally:
        logger.removeHandler(captura)
        logger.setLevel(nivel_previo)


@pytest.fixture()
def log_real(tmp_path: Path):
    """Logging REAL (setup_logging con settings por defecto) escribiendo en un
    perfil temporal; al salir retira y cierra los handlers instalados."""
    settings = _settings(tmp_path)
    setup_logging(settings)
    archivo = settings.paths.log_dir / "asuna.log"
    try:
        yield archivo
    finally:
        logger = logging.getLogger("asuna")
        for handler in list(logger.handlers):
            if getattr(handler, _MANAGED_TAG, False):
                logger.removeHandler(handler)
                handler.close()


def _etapas(mensajes: list[str]) -> list[str]:
    for mensaje in mensajes:
        assert mensaje.startswith(PREFIJO), mensaje
    return [mensaje[len(PREFIJO):] for mensaje in mensajes]


async def _lifecycle_real(settings: AsunaSettings, tmp_path: Path):
    app = _app_real(settings, tmp_path)

    async def builder(_s):  # noqa: ANN001, ANN202
        return app

    life = DesktopLifecycle(
        settings,
        InMemoryGuard(set()),
        app_builder=builder,
        scheduler_builder=lambda a, s: SchedulerFalso(),
    )
    resultado = await life.start()
    assert resultado.status == "ready"
    # La base se usa de verdad: el cierre consolida una conexión REAL.
    await app.db.fetch_one("SELECT 1")
    return life


class TestOrdenCompleto:
    async def test_cierre_exitoso_emite_todos_los_hitos_en_orden(
        self, hitos: list[str], tmp_path: Path
    ) -> None:
        settings = _settings()
        life = await _lifecycle_real(settings, tmp_path)
        controladores = [
            ControladorFalso(), ControladorFalso(),
            ControladorFalso(), ControladorFalso(),
        ]
        tareas: set[asyncio.Task] = set()
        pendiente = asyncio.ensure_future(asyncio.sleep(3600))
        tareas.add(pendiente)
        await close_ui_and_lifecycle(
            controladores, life, tareas, asyncio.current_task(),
            nombres=("status", "memory", "reminders", "conversation"),
        )
        assert _etapas(hitos) == ORDEN_ESPERADO_CIERRE_EXITOSO
        assert all(c.cerrado for c in controladores)
        assert pendiente.done()

    async def test_sin_nombres_usa_identificador_cerrado_otro(
        self, hitos: list[str], tmp_path: Path
    ) -> None:
        settings = _settings()
        life = await _lifecycle_real(settings, tmp_path)
        await close_ui_and_lifecycle(
            [ControladorFalso()], life, set(), asyncio.current_task()
        )
        etapas = _etapas(hitos)
        assert etapas[0] == "controlador.otro.inicio"
        assert etapas[1] == "controlador.otro.fin"


class TestPersistenciaAnteElBloqueo:
    async def test_hito_previo_persistido_y_posterior_ausente(
        self, log_real: Path, tmp_path: Path
    ) -> None:
        """El contrato central del diagnóstico: si un `await` no vuelve, el
        archivo YA contiene el hito anterior (vaciado real) y no el posterior."""
        bloqueado = ControladorBloqueado()

        class LifecycleInerte:
            async def shutdown(self) -> None:
                return None

        tarea = asyncio.ensure_future(
            close_ui_and_lifecycle(
                [bloqueado], LifecycleInerte(), set(), None,
                nombres=("status",),
            )
        )
        for _ in range(20):
            await asyncio.sleep(0)
        contenido = log_real.read_text(encoding="utf-8")
        assert f"{PREFIJO}controlador.status.inicio" in contenido
        assert f"{PREFIJO}controlador.status.fin" not in contenido
        assert not tarea.done()

        bloqueado.libera.set()
        await tarea
        contenido = log_real.read_text(encoding="utf-8")
        assert f"{PREFIJO}controlador.status.fin" in contenido
        assert f"{PREFIJO}drain.fin" in contenido

    async def test_hitos_sobreviven_en_asuna_log_real(
        self, log_real: Path, tmp_path: Path
    ) -> None:
        """Con el logging real y nivel por defecto (INFO), un cierre completo
        deja TODOS los hitos como líneas JSON en `asuna.log`."""
        settings = _settings()
        life = await _lifecycle_real(settings, tmp_path)
        await close_ui_and_lifecycle(
            [ControladorFalso()], life, set(), asyncio.current_task(),
            nombres=("status",),
        )
        lineas = [
            json.loads(linea)
            for linea in log_real.read_text(encoding="utf-8").splitlines()
            if PREFIJO in linea
        ]
        assert lineas, "ningún hito llegó al archivo"
        etapas = [linea["message"][len(PREFIJO):] for linea in lineas]
        assert "controlador.status.inicio" in etapas
        assert "db.executor.shutdown_fin" in etapas
        assert "mutex.liberacion.fin" in etapas
        for linea in lineas:
            assert linea["logger"] == "asuna.shutdown"
            assert linea["level"] == "INFO"
            assert "exception" not in linea


class TestSinContenido:
    async def test_solo_constantes_cerradas(
        self, hitos: list[str], tmp_path: Path
    ) -> None:
        settings = _settings()
        life = await _lifecycle_real(settings, tmp_path)
        await close_ui_and_lifecycle(
            [ControladorQueFalla(), ControladorFalso()], life, set(),
            asyncio.current_task(),
            nombres=("status", "memory"),
        )
        import re

        for etapa in _etapas(hitos):
            assert re.fullmatch(r"[a-z_.]+", etapa), etapa
            assert etapa in ETAPAS_VALIDAS, etapa

    def test_el_helper_no_admite_contenido_dinamico(self) -> None:
        """Los puntos de emisión del producto solo usan literales del conjunto
        cerrado: ninguna llamada `hito(` interpola valores del dominio."""
        import asuna.app as modulo_app
        import asuna.interfaces.desktop.app as modulo_desktop
        import asuna.interfaces.desktop.lifecycle as modulo_lifecycle
        import asuna.storage.db as modulo_db
        import re

        patron = re.compile(r"hito\((.+?)\)")
        for modulo in (
            modulo_app, modulo_desktop, modulo_lifecycle, modulo_db
        ):
            fuente = Path(modulo.__file__).read_text(encoding="utf-8")
            for llamada in patron.findall(fuente):
                assert (
                    llamada.startswith('"') and llamada.endswith('"')
                ) or llamada == 'f"controlador.{etiqueta}.inicio"' \
                    or llamada == 'f"controlador.{etiqueta}.fin"', llamada

    def test_el_helper_jamas_rompe_el_cierre(self) -> None:
        logger = logging.getLogger("asuna")

        class HandlerRoto(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                return None

            def flush(self) -> None:
                raise OSError("disco roto sintético")

        roto = HandlerRoto()
        logger.addHandler(roto)
        try:
            hito("drain.inicio")  # no debe propagar el OSError del flush
        finally:
            logger.removeHandler(roto)


class TestSemanticaIntacta:
    async def test_fallo_de_controlador_no_impide_el_cierre(
        self, hitos: list[str], tmp_path: Path
    ) -> None:
        settings = _settings()
        life = await _lifecycle_real(settings, tmp_path)
        segundo = ControladorFalso()
        await close_ui_and_lifecycle(
            [ControladorQueFalla(), segundo], life, set(),
            asyncio.current_task(),
            nombres=("status", "memory"),
        )
        etapas = _etapas(hitos)
        # El que falla registra inicio Y fin; el siguiente se cierra igual;
        # el lifecycle llega hasta liberar el mutex.
        assert "controlador.status.inicio" in etapas
        assert "controlador.status.fin" in etapas
        assert segundo.cerrado
        assert etapas.index("mutex.liberacion.fin") < etapas.index("drain.fin")

    async def test_cancelacion_conserva_la_limpieza(
        self, hitos: list[str], tmp_path: Path
    ) -> None:
        """La semántica MC-A/lifecycle no cambia: cancelar el cierre mientras
        un controlador está bloqueado NO omite el lifecycle ni el drenaje."""
        settings = _settings()
        life = await _lifecycle_real(settings, tmp_path)
        bloqueado = ControladorBloqueado()
        tarea = asyncio.ensure_future(
            close_ui_and_lifecycle(
                [bloqueado], life, set(), None, nombres=("status",)
            )
        )
        for _ in range(10):
            await asyncio.sleep(0)
        tarea.cancel()
        await asyncio.wait_for(asyncio.wait({tarea}), timeout=30)
        etapas = _etapas(hitos)
        assert "mutex.liberacion.fin" in etapas
        assert "drain.fin" in etapas


class TestEstructuralRunDesktop:
    def test_hitos_del_closure_en_posiciones_correctas(self) -> None:
        """`_shutdown_and_quit` vive dentro de `run_desktop` (no importable):
        se verifica por fuente que sus hitos existen y en el orden exacto, sin
        alterar las posiciones que MC-A fijó (permiso ANTES de quit)."""
        import asuna.interfaces.desktop.app as modulo

        fuente = Path(modulo.__file__).read_text(encoding="utf-8")
        pos_def = fuente.index("async def _shutdown_and_quit")
        pos_entrada = fuente.index('hito("ui.entrada")', pos_def)
        pos_nombres = fuente.index(
            # Primero se detiene el observador de actualizaciones; después,
            # Manos y el cierre coordinado de los flujos existentes.
            'nombres=("updates", "hands", "initiative", "study", "notes", "routine", "agenda", "voice", "status", "memory", "reminders", "conversation")',
            pos_entrada,
        )
        pos_control = pos_entrada
        for nombre in ("updates", "hands", "initiative", "study", "notes", "routine", "agenda",
                       "voice", "status", "memory", "reminders", "conversation"):
            pos_control = fuente.index(f'state.get("{nombre}")', pos_control + 1)
        assert pos_control < pos_nombres
        pos_permiso_i = fuente.index(
            'hito("permiso_definitivo.inicio")', pos_nombres
        )
        pos_permiso = fuente.index(
            "window.permitir_cierre_definitivo()", pos_permiso_i
        )
        pos_permiso_f = fuente.index(
            'hito("permiso_definitivo.fin")', pos_permiso
        )
        pos_quit_i = fuente.index('hito("app_quit.inicio")', pos_permiso_f)
        pos_quit = fuente.index("app.quit()", pos_quit_i)
        fuente.index('hito("app_quit.fin")', pos_quit)
