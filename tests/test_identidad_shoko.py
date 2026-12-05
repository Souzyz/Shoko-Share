"""Checkpoint visible Shoko — identidad centralizada y croma Desktop.

Contrato C11 v1.2 I.1/I.4/I.6 (D9): toda la experiencia VISIBLE de escritorio
nombra a Shoko; ASUNA permanece como identidad técnica (paquete, ejecutables,
CLI, variables `ASUNA_*`, mutex, rutas, packaging, manifiestos). Regla
anti-mezcla: ninguna superficie visible mezcla casualmente ambos nombres; la
explicación dual vive solo como dato de Persona.
"""

from __future__ import annotations

import ast
import inspect
import re
from pathlib import Path
from typing import Final, get_type_hints

import pytest

from asuna import identidad
from asuna.identidad import NOMBRE_PERSONAJE, NOMBRE_TECNICO

REPO = Path(__file__).resolve().parent.parent
SRC = REPO / "src" / "asuna"
DESKTOP = SRC / "interfaces" / "desktop"

# «ASUNA» como NOMBRE (no como identificador técnico): excluye ASUNA_X,
# ASUNA.exe, ASUNA.lnk, ASUNA-Desktop, ASUNA-managed-v1 y rutas.
ASUNA_NOMBRE = re.compile(r"(?<![\w/\\])ASUNA(?![\w.\-])")

# Cadenas TÉCNICAS que legítimamente nombran ASUNA dentro del paquete Desktop:
# salida de consola de los ejecutables, autostart, errores de recursos/logs y
# la hoja de estilos (sus comentarios CSS jamás se muestran).
ARCHIVOS_TECNICOS = {"launcher.py", "autostart.py", "resources.py", "theme.py"}
CADENAS_TECNICAS = {
    "No se pudo determinar la ubicación de datos de ASUNA.",
}

EXPLICACION_DUAL = (
    "Me llamo Shoko. ASUNA es el nombre técnico de la aplicación; por eso "
    "puede aparecer en algunos archivos y herramientas."
)
PROHIBIDOS_INSPIRACION = ("makinohara", "aobuta", "seishun buta", "bunny girl", "rascal does not")


def _cadenas_visibles(ruta: Path) -> list[str]:
    """Constantes de texto del módulo, sin docstrings (los comentarios no
    están en el AST)."""
    arbol = ast.parse(ruta.read_text(encoding="utf-8"))
    docstrings: set[int] = set()
    for nodo in ast.walk(arbol):
        if isinstance(nodo, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            cuerpo = getattr(nodo, "body", [])
            if cuerpo and isinstance(cuerpo[0], ast.Expr) and isinstance(
                getattr(cuerpo[0], "value", None), ast.Constant
            ) and isinstance(cuerpo[0].value.value, str):
                docstrings.add(id(cuerpo[0].value))
    return [
        nodo.value
        for nodo in ast.walk(arbol)
        if isinstance(nodo, ast.Constant)
        and isinstance(nodo.value, str)
        and id(nodo) not in docstrings
    ]


# --- 1. Constantes ---------------------------------------------------------------


class TestConstantes:
    def test_valores_y_separacion(self) -> None:
        assert NOMBRE_TECNICO == "ASUNA"
        assert NOMBRE_PERSONAJE == "Shoko"
        assert NOMBRE_TECNICO != NOMBRE_PERSONAJE
        assert identidad.__all__ == ["NOMBRE_PERSONAJE", "NOMBRE_TECNICO"]

    def test_tipadas_e_inmutables(self) -> None:
        hints = get_type_hints(identidad, include_extras=True)
        for nombre in ("NOMBRE_TECNICO", "NOMBRE_PERSONAJE"):
            assert getattr(hints[nombre], "__origin__", None) is Final, nombre
        # Sin más superficie: dos constantes, sin funciones ni composición.
        publicos = {
            n for n in vars(identidad)
            if not n.startswith("_") and n not in {"Final", "annotations"}
        }
        assert publicos == {"NOMBRE_PERSONAJE", "NOMBRE_TECNICO"}

    def test_sin_dependencias_ni_branding(self) -> None:
        fuente = (SRC / "identidad.py").read_text(encoding="utf-8")
        assert "import" not in fuente.replace("from __future__ import annotations", "").replace(
            "from typing import Final", ""
        )
        for prohibido in ("def ", "class ", "format", "logging", "PySide6"):
            assert prohibido not in fuente, prohibido


# --- 2. Superficies visibles -------------------------------------------------------


@pytest.fixture
def qt():  # noqa: ANN201
    pytest.importorskip("PySide6")
    from PySide6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


class TestSuperficiesVisibles:
    def test_titulo_de_ventana_y_pagina_de_fallo(self, qtbot) -> None:
        from asuna.interfaces.desktop.main_window import MainWindow

        window = MainWindow()
        qtbot.addWidget(window)
        assert window.windowTitle() == "Shoko"
        from test_desktop_estados_v1 import _textos, _ventana

        fallida = _ventana(qtbot, "arranque_fallido")
        texto = _textos(fallida._top.currentWidget())
        assert "No pude abrir Shoko." in texto
        assert not ASUNA_NOMBRE.search(texto)

    def test_gate(self, qtbot) -> None:
        from PySide6.QtWidgets import QLabel

        from asuna.interfaces.desktop.gate import GateView

        gate = GateView()
        qtbot.addWidget(gate)
        textos = [w.text() for w in gate.findChildren(QLabel)]
        assert any(t == "Shoko está protegida." for t in textos)
        blob = "\n".join(textos)
        # La única indicación técnica legítima: las variables ASUNA_*; sin el
        # nombre técnico suelto junto al personaje.
        assert "ASUNA_MASTER_KEY" in blob
        assert not ASUNA_NOMBRE.search(blob)
        assert "Makinohara" not in blob

    def test_placeholder_de_conversacion(self, qtbot) -> None:
        from test_desktop_estados_v1 import _ventana

        window = _ventana(qtbot, "conversacion_vacia")
        assert window.conversation._input.placeholderText() == "Escribe a Shoko…"

    def test_bandeja_menu_tooltip_y_accesibilidad(self, qtbot) -> None:
        from PySide6.QtWidgets import QApplication

        from asuna import __version__
        from asuna.interfaces.desktop import app as app_module
        from asuna.interfaces.desktop.main_window import MainWindow

        window = MainWindow()
        qtbot.addWidget(window)
        state: dict[str, object] = {}
        tray = app_module._install_tray(QApplication.instance(), window, state, lambda: None)
        assert tray.toolTip() == f"Shoko {__version__} · clic derecho para cerrar"
        menu = tray.contextMenu()
        assert menu.accessibleName() == "Menú de Shoko"
        assert [a.text() for a in menu.actions() if not a.isSeparator()] == [
            "Abrir Shoko", "Reducir movimiento (esta sesión)", "Mostrar avatar",
            "Modo compañía · flotante", "Cerrar Shoko",
        ]
        assert menu.objectName() == "trayMenu"  # QSS oscuro de Brasa intacto

    def test_aviso_de_bandeja_y_segunda_instancia(self) -> None:
        from asuna.interfaces.desktop import app as app_module
        from asuna.interfaces.desktop.single_instance import ALREADY_OPEN_MESSAGE

        assert app_module.TRAY_HIDE_TITLE == "Shoko"
        assert "«Cerrar Shoko»" in app_module.TRAY_HIDE_TEXT
        assert app_module.TRAY_HIDE_TEXT.startswith("Sigo aquí en la bandeja.")
        assert not ASUNA_NOMBRE.search(app_module.TRAY_HIDE_TEXT)
        assert ALREADY_OPEN_MESSAGE == "Shoko ya está abierta."

    def test_estado_no_nombra_a_la_asistente_como_aplicacion(self) -> None:
        from asuna.interfaces.desktop.controllers import status as modulo

        textos = repr(modulo._VIGILANCIA_COPY) + repr(modulo._AVISOS_COPY)
        assert "Reinicia la aplicación para reanudarla." in textos
        assert "Tus recordatorios siguen visibles aquí." in textos
        assert "Reinicia Shoko" not in textos  # chocaría con el intent de presencia
        assert not ASUNA_NOMBRE.search(textos)


# --- 3. Inventario anti-mezcla ---------------------------------------------------------


class TestAntiMezcla:
    def test_ninguna_cadena_visible_del_desktop_nombra_asuna(self) -> None:
        ofensas: list[tuple[str, str]] = []
        for ruta in sorted(DESKTOP.rglob("*.py")):
            if ruta.name in ARCHIVOS_TECNICOS:
                continue
            for cadena in _cadenas_visibles(ruta):
                if ASUNA_NOMBRE.search(cadena) and cadena not in CADENAS_TECNICAS:
                    ofensas.append((ruta.name, cadena))
        assert ofensas == []

    def test_las_superficies_visibles_usan_la_constante(self) -> None:
        consumidores = {
            "main_window.py", "gate.py", "app.py", "single_instance.py",
            "views/conversation.py",
        }
        for relativo in consumidores:
            fuente = (DESKTOP / relativo).read_text(encoding="utf-8")
            assert "from asuna.identidad import NOMBRE_PERSONAJE" in fuente, relativo
            assert '"Shoko' not in fuente and "'Shoko" not in fuente, relativo  # sin literal duplicado

    def test_explicacion_dual_solo_en_persona_y_no_espontanea(self) -> None:
        for ruta in sorted((SRC / "interfaces").rglob("*.py")):
            fuente = ruta.read_text(encoding="utf-8")
            assert "nombre técnico de la aplicación" not in fuente, ruta
            assert "Me llamo Shoko" not in fuente, ruta
        assert "Me llamo Shoko" not in (SRC / "identidad.py").read_text(encoding="utf-8")
        for carpeta in (REPO / "persona", SRC / "persona" / "factory"):
            comunicacion = (carpeta / "comunicacion.md").read_text(encoding="utf-8")
            plano = " ".join(comunicacion.split())  # el markdown parte líneas
            assert EXPLICACION_DUAL in plano
            assert comunicacion.count("ASUNA") == 1
            assert "Si el usuario pregunta por mis dos nombres" in plano

    def test_sin_personaje_inspirador_ni_franquicia(self) -> None:
        for ruta in sorted(SRC.rglob("*.py")):
            if ruta.name == "scope_guard.py":  # el guard nombra lo que bloquea
                continue
            fuente = ruta.read_text(encoding="utf-8").lower()
            for prohibido in PROHIBIDOS_INSPIRACION:
                assert prohibido not in fuente, (ruta, prohibido)
        for carpeta in (REPO / "persona", SRC / "persona" / "factory"):
            for ruta in carpeta.glob("*"):
                fuente = ruta.read_text(encoding="utf-8").lower()
                for prohibido in PROHIBIDOS_INSPIRACION:
                    assert prohibido not in fuente, (ruta, prohibido)
        for ruta in (REPO / "docs" / "desktop_release.md", REPO / "README.md"):
            fuente = ruta.read_text(encoding="utf-8").lower()
            for prohibido in PROHIBIDOS_INSPIRACION:
                assert prohibido not in fuente, (ruta, prohibido)

    def test_la_conversacion_se_autorrefiere_como_shoko(self) -> None:
        from asuna.persona.loader import PersonaLoader

        block = PersonaLoader(REPO / "persona").load().system_block()
        assert "Soy Shoko" in block
        assert "Soy ASUNA" not in block
        # Además de la cabecera técnica del bloque («# Persona de ASUNA», que
        # el modelo no reproduce como nombre), solo la explicación dual.
        sin_cabecera = block.replace("# Persona de ASUNA", "", 1)
        assert sin_cabecera.count("ASUNA") == 1
        assert EXPLICACION_DUAL in " ".join(sin_cabecera.split())

    def test_identidad_no_entra_en_nucleo_persona_ni_guard(self) -> None:
        for ruta in (
            *sorted((SRC / "core" / "presence").glob("*.py")),
            SRC / "core" / "scope_guard.py",
            SRC / "core" / "conversation.py",
            SRC / "persona" / "loader.py",
        ):
            assert "asuna.identidad" not in ruta.read_text(encoding="utf-8"), ruta


# --- 4. Compatibilidad técnica -----------------------------------------------------------


class TestCompatibilidadTecnica:
    def test_ejecutables_autostart_y_mutex(self) -> None:
        from asuna.interfaces.desktop import autostart, single_instance

        assert autostart.GUI_EXE_NAME == "ASUNA.exe"
        assert autostart.SHORTCUT_NAME == "ASUNA.lnk"
        assert autostart.MARKER == "ASUNA-managed-v1"
        mutex = [
            cls for _n, cls in inspect.getmembers(single_instance, inspect.isclass)
            if "ASUNA-Desktop" in str(inspect.signature(cls.__init__))
        ]
        assert mutex, "el mutex por usuario sigue llamándose ASUNA-Desktop"
        spec = (REPO / "packaging" / "asuna.spec").read_text(encoding="utf-8")
        assert 'name="ASUNA"' in spec and "asuna-consola" in spec
        manifiesto = (REPO / "packaging" / "emitir_manifiesto.py").read_text(encoding="utf-8")
        assert '"ASUNA.exe"' in manifiesto and '"asuna-consola.exe"' in manifiesto

    def test_cli_version_y_launcher_siguen_siendo_asuna(self, capsys) -> None:
        from asuna import __version__
        from asuna.interfaces.cli.main import main as cli_main
        from asuna.interfaces.desktop.launcher import main_consola

        with pytest.raises(SystemExit) as salida:
            cli_main(["--version"])
        assert salida.value.code == 0
        assert f"ASUNA {__version__}" in capsys.readouterr().out
        with pytest.raises(SystemExit) as salida:
            main_consola(["--version"])  # delega en el CLI: argparse sale con 0
        assert salida.value.code == 0
        assert f"ASUNA {__version__}" in capsys.readouterr().out

    def test_variables_rutas_y_configuracion(self) -> None:
        from asuna.config.settings import AsunaSettings

        assert AsunaSettings.model_config["env_prefix"] == "ASUNA_"
        locations = (SRC / "config" / "locations.py").read_text(encoding="utf-8")
        assert '"ASUNA"' in locations  # %LOCALAPPDATA%\ASUNA
        assert "ASUNA_ENV_FILE" in locations
        assert (SRC / "config" / "defaults.yaml").exists()
        # Ningún identificador de configuración cambia de nombre.
        settings_src = (SRC / "config" / "settings.py").read_text(encoding="utf-8")
        assert 'env_prefix="ASUNA_"' in settings_src
        from asuna.config.simple_yaml import load_simple_yaml

        claves = set(load_simple_yaml(SRC / "config" / "defaults.yaml"))
        assert not [k for k in claves if "shoko" in k.lower()]  # ninguna clave migra
        assert "presence" in claves
        assert "Shoko" not in locations


# --- 5. Croma técnico y contratos que permanecen ------------------------------------------


class TestCromaTecnico:
    def test_readme_declara_la_dualidad_sin_mezcla_casual(self) -> None:
        readme = (REPO / "README.md").read_text(encoding="utf-8")
        assert readme.startswith("# ASUNA")
        assert "se presenta como **Shoko**" in readme
        assert "ASUNA es el nombre técnico del sistema" in readme

    def test_guia_de_release_describe_la_interfaz_con_shoko(self) -> None:
        guia = (REPO / "docs" / "desktop_release.md").read_text(encoding="utf-8")
        assert "«Abrir Shoko»" in guia and "«Cerrar Shoko»" in guia
        assert "«Cerrar ASUNA»" not in guia and "«Abrir ASUNA»" not in guia
        assert "ASUNA.exe" in guia  # el ejecutable conserva su nombre técnico

    def test_cierre_real_de_los_smokes_cita_el_menu_visible(self) -> None:
        from smoke_desktop_util import CIERRE_REAL

        assert "«Abrir Shoko»" in CIERRE_REAL and "«Cerrar Shoko»" in CIERRE_REAL
        assert not ASUNA_NOMBRE.search(CIERRE_REAL)

    def test_tema_y_recursos_conservan_nombres_tecnicos(self) -> None:
        theme = (DESKTOP / "theme.py").read_text(encoding="utf-8")
        assert "asunaThread" in theme
        resources = (DESKTOP / "resources.py").read_text(encoding="utf-8")
        assert 'ICON_ICO = "asuna.ico"' in resources
        assert "Shoko" not in resources and "Shoko" not in theme


# --- 6. Inventario de runtime ampliado (correctivo del checkpoint) ----------------


class TestInventarioRuntimeAmpliado:
    """Omisiones demostradas por Pixel sobre `706a54a`: las notificaciones del
    scheduler y la respuesta predeterminada del proveedor fake eran croma
    visible que aún nombraba ASUNA; el README y la guía conservaban frases
    experienciales. El inventario ya no se limita al paquete Desktop."""

    def test_notificaciones_del_scheduler_se_titulan_shoko(self) -> None:
        import itertools
        from datetime import datetime, timedelta, timezone
        from types import SimpleNamespace
        from zoneinfo import ZoneInfo

        from asuna.scheduler import service as modulo
        from asuna.security.crypto import FieldCrypto
        from asuna.security.secrets import generate_master_key

        crypto = FieldCrypto(generate_master_key().encode("ascii"))
        deliver = datetime(2026, 8, 1, 15, 0, tzinfo=timezone.utc)
        claim = SimpleNamespace(
            id="rec-1", content_ciphertext=crypto.encrypt(b"Comprar despensa")
        )
        for show_content, late in itertools.product((False, True), (False, True)):
            runner = modulo.SchedulerService.__new__(modulo.SchedulerService)
            runner._show_content = show_content
            runner._crypto = crypto
            runner._zone = ZoneInfo("America/Mexico_City")
            now = deliver + (timedelta(minutes=5) if late else timedelta(seconds=1))
            view = runner._build_view(claim, deliver, now)
            assert view.title == "Shoko", (show_content, late)
            assert not ASUNA_NOMBRE.search(view.body), view.body
            if show_content:
                assert "Comprar despensa" in view.body
                assert ("Atrasado" in view.body) is late
            else:
                assert view.body == (
                    "Tienes un recordatorio atrasado de Shoko."
                    if late
                    else "Tienes un recordatorio de Shoko."
                )
            assert view.reminder_id == "rec-1"  # identificadores intactos
        assert modulo.GENERIC_BODY == "Tienes un recordatorio de Shoko."
        assert modulo.GENERIC_LATE_BODY == "Tienes un recordatorio atrasado de Shoko."
        fuente = (SRC / "scheduler" / "service.py").read_text(encoding="utf-8")
        assert "from asuna.identidad import NOMBRE_PERSONAJE" in fuente

    async def test_respuesta_predeterminada_del_proveedor_fake_es_shoko(self) -> None:
        from asuna.llm.models import ChatMessage, LLMRequest
        from asuna.llm.providers.fake import DEFAULT_TEXT, FakeProvider

        respuesta = await FakeProvider().complete(
            LLMRequest(system="s", messages=(ChatMessage(role="user", content="hola"),))
        )
        assert respuesta.text == DEFAULT_TEXT
        assert respuesta.text == "Respuesta simulada de Shoko para pruebas."
        assert "Shoko" in respuesta.text and not ASUNA_NOMBRE.search(respuesta.text)
        assert respuesta.provider == "fake"  # el nombre técnico del proveedor no cambia

    def test_inventario_estatico_fuera_del_desktop(self) -> None:
        rutas = [
            *sorted((SRC / "scheduler").glob("*.py")),
            SRC / "llm" / "providers" / "fake.py",
            *sorted((SRC / "interfaces" / "presentation").glob("*.py")),
            *sorted((SRC / "interfaces" / "notifications").glob("*.py")),
        ]
        ofensas = [
            (ruta.name, cadena)
            for ruta in rutas
            for cadena in _cadenas_visibles(ruta)
            if ASUNA_NOMBRE.search(cadena)
        ]
        assert ofensas == []

    def test_cli_ejecutables_y_configuracion_siguen_asuna(self) -> None:
        launcher = (DESKTOP / "launcher.py").read_text(encoding="utf-8")
        assert 'print(f"ASUNA {__version__}")' in launcher
        cli = (SRC / "interfaces" / "cli" / "main.py").read_text(encoding="utf-8")
        assert 'version=f"ASUNA {__version__}"' in cli and 'prog="asuna"' in cli
        assert "Shoko" not in cli and "Shoko" not in launcher
        scheduler = (SRC / "scheduler" / "service.py").read_text(encoding="utf-8")
        # Solo el título y los dos cuerpos visibles usan el personaje (+ import).
        assert scheduler.count("NOMBRE_PERSONAJE") == 4
        # Sin literal duplicado en cadenas (los comentarios no cuentan).
        assert not any("Shoko" in c for c in _cadenas_visibles(SRC / "scheduler" / "service.py"))
        assert not any("Shoko" in c for c in _cadenas_visibles(SRC / "llm" / "providers" / "fake.py"))

    def test_documentacion_sin_mezclas_en_instrucciones_de_uso(self) -> None:
        readme = (REPO / "README.md").read_text(encoding="utf-8")
        assert "## Conversar con Shoko" in readme
        assert "## Conversar con ASUNA" not in readme
        assert "python -m asuna chat" in readme  # el comando técnico no cambia
        guia = (REPO / "docs" / "desktop_release.md").read_text(encoding="utf-8")
        for frase in (
            "icono de ASUNA", "ASUNA sigue viva", "ASUNA lo explica",
            "Cierra ASUNA de verdad", "«Cerrar ASUNA»", "«Abrir ASUNA»",
        ):
            assert frase not in guia, frase
        for frase in (
            "icono de Shoko", "Shoko sigue viva", "Shoko lo explica",
            "Cierra Shoko de verdad", "«Abrir Shoko»", "«Cerrar Shoko»",
        ):
            assert frase in guia, frase
        for tecnico in ("ASUNA.exe", "asuna-consola", "ASUNA_"):
            assert tecnico in guia, tecnico

    def test_documentacion_de_recordatorios_cita_la_notificacion_visible(self) -> None:
        # Guarda documental mínima (cierre del checkpoint Shoko): la cita del
        # cuerpo genérico de la notificación sigue al producto.
        doc = (REPO / "docs" / "recordatorios.md").read_text(encoding="utf-8")
        assert "Tienes un recordatorio de Shoko." in doc
        assert "recordatorio de ASUNA" not in doc
        assert "recordatorio atrasado de ASUNA" not in doc
