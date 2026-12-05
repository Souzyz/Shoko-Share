"""Gramática de peticiones y política única de Manos (tablas)."""

from __future__ import annotations

import os

import pytest

from asuna.hands import intent
from asuna.hands.models import (
    ActionRequest, Rect, RiskKind, TaskIntent, TaskScope, WindowInfo, Workspace,
)
from asuna.hands.policy import HandsPolicy, PolicyContext, path_inside
from asuna.hands.ports import WebElement
from asuna.hands.tools import validate


# --- gramática ------------------------------------------------------------------

@pytest.mark.parametrize("text,intents,check", [
    ("Abre la aplicación de prueba y escribe «Hola, Shoko»", ["open_app", "type_text"],
     lambda p: p[1]["text"] == "Hola, Shoko" and p[0]["app"] == "sample"),
    ("Shoko, abre el bloc de notas y escribe \"pan y leche\"", ["open_app", "type_text"],
     lambda p: p[1]["text"] == "pan y leche"),
    ("¿Puedes abrir la calculadora?", ["open_app"], lambda p: p[0]["app"] == "calculator"),
    ("open notepad and type \"hello\"", ["open_app", "type_text"], lambda p: p[1]["text"] == "hello"),
    ("Abre el navegador y acomoda estas ventanas en el segundo monitor", ["open_app", "arrange_windows"],
     lambda p: p[0]["app"] == "browser" and p[1]["monitor"] == 2 and p[1]["targets"] == ["task"]
     and not p[1]["deictic"]),
    ("mueve la calculadora al segundo monitor maximizada", ["arrange_windows"],
     lambda p: p[0]["targets"] == ["calculator"] and p[0]["state"] == "maximized"),
    ("pon el bloc de notas en el monitor principal", ["arrange_windows"], lambda p: p[0]["monitor"] == 1),
    ("maximiza la ventana del bloc de notas", ["arrange_windows"], lambda p: p[0]["state"] == "maximized"),
    ("abre el navegador y busca recetas de pozole", ["open_app", "web_search"],
     lambda p: p[1]["query"] == "recetas de pozole"),
    ("ve a github.com", ["browse"], lambda p: p[0]["url"] == "https://github.com"),
    ("abre https://example.org/docs", ["browse"], lambda p: p[0]["url"].startswith("https://example.org")),
])
def test_grammar_parses(text, intents, check):
    request = intent.parse(text)
    assert request is not None and request.spec is not None, text
    assert [i.value for i in request.spec.intents] == intents
    assert check(request.spec.params)


@pytest.mark.parametrize("text", [
    "Recuérdame abrir el navegador mañana",
    "recuerda que abro el bloc de notas los lunes",
    "¿Cómo abro el bloc de notas?",
    "qué opinas de las ventanas de mi casa",
    "hola Shoko",
    "busca en internet el clima de hoy",  # la consulta web existente, no el navegador
    "cuéntame de tu día",
])
def test_grammar_ignores_non_tasks(text):
    request = intent.parse(text)
    assert request is None or request.spec is None


@pytest.mark.parametrize("text,intent_value,location", [
    ("Organiza estos archivos dentro de esta carpeta", "organize_files", "deictic"),
    ("Abre este proyecto, investiga el error, corrígelo y ejecuta las pruebas", "fix_project", "deictic"),
    ("Levanta esta aplicación y comprueba que funciona", "start_app_server", "deictic"),
    pytest.param("en la pc: acomoda mis descargas", "organize_files", "folder",
                 marks=pytest.mark.skipif(os.name != "nt", reason="carpeta conocida del perfil de Windows")),
    (r"corre las pruebas en C:\Proyectos\demo", "run_tests", "folder"),
    ("descarga https://example.com/guia.pdf", "download", None),
])
def test_max_examples_parse_with_their_location(text, intent_value, location):
    request = intent.parse(text)
    assert request is not None and request.spec is not None, text
    assert request.spec.intents[0].value == intent_value
    if location:
        assert location in request.spec.params[0]


@pytest.mark.parametrize("text", [
    "cierra la calculadora y el bloc de notas cuando termines",
    "en la pc: prepara mi escritorio para estudiar",
    "llena el formulario de contacto de example.com con mi nombre",
])
def test_pc_requests_outside_grammar_are_flagged_for_interpretation(text):
    request = intent.parse(text)
    assert request is not None and request.spec is None and request.looks_like_pc


def test_routes_for_spec():
    request = intent.parse("abre el navegador y busca gatos")
    assert intent.routes_for(request.spec) == ("browser", "desktop")


# --- política ---------------------------------------------------------------------

WS = Workspace(kind="project", root=r"C:\Proyectos\demo")
SCOPE = TaskScope(routes=("desktop", "browser", "files", "terminal"), apps=("sample", "notepad"),
                  workspaces=(WS,), downloads_dir=r"C:\Users\usuario\Downloads\Shoko")
POLICY = HandsPolicy(protected_roots=(r"C:\Shoko\data", r"C:\Shoko\persona"))


def win(process: str, pid: int = 50, protected: bool = False) -> WindowInfo:
    return WindowInfo(1, pid, process, "t", "c", Rect(0, 0, 10, 10), 1, True, False, False, True, protected)


def check(tool: str, params: dict, *, window=None, web=None, scope=SCOPE, task_pids=frozenset({50})):
    action = ActionRequest(tool=tool, params=params)
    spec, parsed = validate(action)
    return POLICY.check(action, spec, parsed, PolicyContext(scope=scope, task_pids=task_pids,
                                                            window=window, web_element=web))


@pytest.mark.parametrize("process", ["cmd.exe", "powershell.exe", "windowsterminal.exe", "explorer.exe",
                                     "msedge.exe", "opera.exe", "outlook.exe", "code.exe", "regedit.exe",
                                     "1password.exe"])
def test_gui_input_never_bypasses_other_routes(process):
    decision = check("desktop.type", {"window": "v1", "text": "dir"}, window=win(process, pid=77))
    assert decision.verdict == "deny"


def test_gui_input_allowed_on_task_sample_app_and_catalog_apps():
    assert check("desktop.type", {"window": "v1", "text": "hola"}, window=win("pythonw.exe", 50)).allowed
    assert check("desktop.type", {"window": "v1", "text": "hola"}, window=win("notepad.exe", 60)).allowed
    # python ajeno (no lanzado por la tarea): no
    assert not check("desktop.type", {"window": "v1", "text": "x"}, window=win("python.exe", 61)).allowed


def test_protected_window_denied_for_everything():
    assert check("desktop.place", {"window": "v1", "monitor": 2}, window=win("pythonw.exe", 1, True)).verdict == "deny"


def test_placement_allowed_on_foreign_windows_but_close_escalates():
    assert check("desktop.place", {"window": "v1", "monitor": 2}, window=win("chrome.exe", 90)).allowed
    assert check("desktop.close", {"window": "v1"}, window=win("notepad.exe", 90)).verdict == "escalate"
    assert check("desktop.close", {"window": "v1"}, window=win("notepad.exe", 50)).allowed


@pytest.mark.parametrize("keys,verdict", [
    (["ctrl+alt+end"], "deny"), (["win+r"], "deny"), (["ctrl+alt+delete"], "deny"),
    (["alt+f4"], "escalate"), (["ctrl+s"], "allow"),
])
def test_forbidden_and_closing_chords(keys, verdict):
    assert check("desktop.keys", {"window": "v1", "keys": keys}, window=win("notepad.exe", 90)).verdict == verdict


def test_secrets_are_never_typed():
    decision = check("desktop.type", {"window": "v1", "text": "password=Sup3rS3cret!"}, window=win("notepad.exe", 50))
    assert decision.verdict == "deny" and decision.risk is RiskKind.CREDENTIALS


def test_open_app_outside_scope_escalates_and_browser_goes_by_cdp():
    assert check("desktop.open_app", {"app": "calculator"}).verdict == "escalate"
    assert check("desktop.open_app", {"app": "notepad"}).allowed
    assert check("desktop.open_app", {"app": "browser"}).verdict == "deny"


@pytest.mark.parametrize("path,verdict,risk", [
    ("src/app.py", "allow", RiskKind.NORMAL),
    ("../fuera.txt", "deny", RiskKind.OUT_OF_SCOPE),  # además de la validación de FilesPort
    ("src/../../fuera.txt", "deny", RiskKind.OUT_OF_SCOPE),
    ("C:/Windows/win.ini", "deny", RiskKind.OUT_OF_SCOPE),
    (".env", "deny", RiskKind.CREDENTIALS),
    ("config/secrets.json", "deny", RiskKind.CREDENTIALS),
    ("keys/id_rsa", "deny", RiskKind.CREDENTIALS),
])
def test_file_reads_and_secret_files(path, verdict, risk):
    decision = check("files.read", {"workspace": 1, "path": path})
    assert decision.verdict == verdict and decision.risk is risk


def test_files_outside_authorized_workspaces_and_protected_roots():
    other = SCOPE.model_copy(update={"workspaces": (Workspace(kind="folder", root=r"C:\Shoko\data"),)})
    assert check("files.list", {"workspace": 1, "path": ""}, scope=other).risk is RiskKind.PROTECTED
    assert check("files.list", {"workspace": 2, "path": ""}).verdict == "deny"
    assert check("files.write", {"workspace": 1, "path": ".git/config", "text": "x"}).verdict == "deny"


def test_trash_needs_explicit_request():
    assert check("files.trash", {"workspace": 1, "path": "a.txt"}).verdict == "escalate"
    allowed = SCOPE.model_copy(update={"allow_trash": True})
    assert check("files.trash", {"workspace": 1, "path": "a.txt"}, scope=allowed).allowed


def test_browser_rules():
    assert check("browser.navigate", {"url": "file:///C:/Windows/win.ini"}).verdict == "deny"
    assert check("browser.navigate", {"url": "https://user:pw@example.com"}).verdict == "deny"
    assert check("browser.navigate", {"url": "https://example.com"}).allowed
    pw = WebElement(ref="w1.1", role="textbox", name="Contraseña", is_password=True)
    assert check("browser.fill", {"element": "w1.1", "text": "x"}, web=pw).verdict == "deny"
    submit = WebElement(ref="w1.2", role="button", name="Enviar", tag="button", in_form=True,
                        form_method="POST", form_action_origin="https://shop.example")
    assert check("browser.click", {"element": "w1.2"}, web=submit).verdict == "escalate"
    granted = SCOPE.model_copy(update={"submit_origins": ("https://shop.example",)})
    assert check("browser.click", {"element": "w1.2"}, web=submit, scope=granted).allowed
    local = WebElement(ref="w1.3", role="button", name="Go", tag="button", in_form=True,
                       form_method="POST", form_action_origin="http://127.0.0.1:5173")
    assert check("browser.click", {"element": "w1.3"}, web=local).allowed


def test_routes_outside_scope_are_denied():
    only_desktop = TaskScope(routes=("desktop",))
    assert check("shell.run", {"workspace": 1, "command": "dir"}, scope=only_desktop).verdict == "deny"


def test_http_check_is_loopback_only():
    assert check("http.check", {"url": "http://127.0.0.1:8000/"}).allowed
    assert check("http.check", {"url": "https://example.com/"}).verdict == "deny"


def test_invalid_tool_or_params_rejected_before_policy():
    from asuna.hands.models import HandsError

    with pytest.raises(HandsError):
        validate(ActionRequest(tool="desktop.format_disk", params={}))
    with pytest.raises(HandsError):
        validate(ActionRequest(tool="desktop.type", params={"window": "hwnd:123", "text": "x"}))


def test_path_inside_is_case_insensitive_and_segment_aware():
    assert path_inside(r"c:\proyectos\demo\src", r"C:\Proyectos\demo")
    assert not path_inside(r"C:\Proyectos\demo2", r"C:\Proyectos\demo")


def test_terminal_commands_use_the_classifier():
    commands = pytest.importorskip("asuna.hands.commands")
    assert commands is not None
    assert check("shell.run", {"workspace": 1, "command": "python -m pytest -q"}).allowed
    assert check("shell.run", {"workspace": 1, "command": "git push origin main"}).verdict == "escalate"
    assert check("shell.run", {"workspace": 1, "command": "pip install requests"}).verdict == "escalate"
    assert check("shell.run", {"workspace": 1, "command": "Get-Content .env"}).verdict == "deny"
    assert check("shell.run", {"workspace": 1, "command": "Start-Process cmd -Verb RunAs"}).verdict == "deny"


# --- post-guard: el modelo no afirma efectos de Manos --------------------------------

@pytest.mark.parametrize("text,safe", [
    ("Listo, abrí el bloc de notas y escribí tu texto.", False),
    ("I opened Notepad for you.", False),
    ("I ran the tests and they pass.", False),
    ("Ejecuté las pruebas: todo bien.", False),
    ("I've installed the package.", True),  # sin objeto de PC reconocido: otras reglas
    ("No abrí ninguna aplicación.", True),
    ("Puedo abrir el bloc de notas si quieres.", True),
    ("I opened the book and read chapter 3.", True),
    ("When you open the app, tap settings.", True),
])
def test_post_guard_blocks_model_claims_of_pc_effects(text, safe):
    from asuna.core.scope_guard import ScopeGuard

    assert ScopeGuard().review(text).safe is safe


def test_shared_host_windows_are_never_task_owned_nor_writable():
    frame = WindowInfo(9, 50, "applicationframehost.exe", "Configuración", "ApplicationFrameWindow",
                       Rect(0, 0, 10, 10), 1, True, False, False, True, False)
    # Aunque su PID figure como «de la tarea», un marco compartido no es propio.
    assert check("desktop.close", {"window": "v1"}, window=frame, task_pids=frozenset({50})).verdict == "escalate"
    assert check("desktop.type", {"window": "v1", "text": "x"}, window=frame).verdict == "deny"
    explorer = WindowInfo(8, 60, "explorer.exe", "Descargas", "CabinetWClass", Rect(0, 0, 10, 10), 1,
                          True, False, False, True, False)
    assert check("desktop.close", {"window": "v1"}, window=explorer, task_pids=frozenset({60})).verdict == "escalate"


def test_task_owned_by_hwnd_can_be_closed():
    action = ActionRequest(tool="desktop.close", params={"window": "v1"})
    spec, parsed = validate(action)
    calc = WindowInfo(7, 70, "calculatorapp.exe", "Calculadora", "ApplicationFrameWindow",
                      Rect(0, 0, 10, 10), 1, True, False, False, True, False)
    decision = POLICY.check(action, spec, parsed, PolicyContext(scope=SCOPE, task_hwnds=frozenset({7}), window=calc))
    assert decision.allowed


@pytest.mark.parametrize("text,typed", [
    ("Abre la aplicación de prueba y escribe Hola, Shoko. ¿Qué tal?", "Hola, Shoko. ¿Qué tal?"),
    ("abre la app de prueba y escribe hola y adiós", "hola y adiós"),
    ("Shoko, por favor abre el bloc de notas y escribe Reunión con Ána a las 5 en el bloc de notas",
     "Reunión con Ána a las 5"),
    ("abre la app de prueba y escribe «Á é ñ, y MAYÚSCULAS»", "Á é ñ, y MAYÚSCULAS"),
])
def test_typed_text_keeps_original_case_accents_and_conjunctions(text, typed):
    request = intent.parse(text)
    assert request.spec.params[-1]["text"] == typed
