"""Entregas 2–3 con dobles: organizar y deshacer, pruebas, app levantada con
comprobación HTTP, corrección de código con planificador y verificación
independiente (volver a ejecutar las pruebas)."""

from __future__ import annotations

import asyncio
import json

from cryptography.fernet import Fernet

from asuna.config.hands import HandsSettings
from asuna.hands.capability import HandsCapability
from asuna.hands.journal import HandsJournal
from asuna.hands.models import StepStatus, TaskState
from asuna.hands.planner import ModelPlanner
from asuna.hands.policy import HandsPolicy
from asuna.hands.ports import CommandResult
from asuna.hands.service import HandsPorts, HandsService
from asuna.llm.gateway import LLMGateway
from asuna.llm.models import LLMResponse, UsageMetadata
from asuna.llm.providers.fake import FakeProvider
from asuna.security.crypto import FieldCrypto
from asuna.storage.repos.hands import HandsRepo
from asuna.storage.repos.proposal_reservations import ProposalReservationsRepo

from hands_fakes import FakeDesktop, FakeFiles, FakeTerminal
from test_hands_service import db  # noqa: F401 - fixture compartido



import os

import pytest

# Manos solo se compone en Windows (rutas ntpath, carpetas conocidas del
# perfil); fuera de Windows no se ofrece y estas recetas no tienen sentido.
pytestmark = pytest.mark.skipif(os.name != "nt", reason="Manos solo existe en Windows")


@pytest.fixture
def ROOT(tmp_path):
    folder = tmp_path / "demo"
    folder.mkdir()
    return str(folder)


def build(db, *, files=None, terminal=None, planner_script=None, tmp_root=None):
    planner = None
    if planner_script is not None:
        planner = ModelPlanner(LLMGateway(FakeProvider(script=planner_script)))
    service = HandsService(
        journal=HandsJournal(HandsRepo(db), FieldCrypto(Fernet.generate_key()), owner_id="max"),
        policy=HandsPolicy(), settings=HandsSettings(),
        ports=HandsPorts(desktop=FakeDesktop(), files=files, terminal=terminal),
        owner_id="max", reservations=ProposalReservationsRepo(db), planner=planner)
    cap = HandsCapability(service)
    return service, cap


async def run_request(cap, service, text, session="s1"):
    request = cap.detect(text)
    reply = await cap.handle_request(session, request, "es")
    assert reply.task_id, reply.text
    await service.accept(reply.task_id)
    for _ in range(600):
        snap = await service.snapshot(reply.task_id)
        if snap.state in (TaskState.COMPLETED, TaskState.FAILED, TaskState.UNCERTAIN, TaskState.STOPPED):
            return snap, reply
        if snap.state is TaskState.NEEDS_INTERVENTION:
            return snap, reply
        await asyncio.sleep(0.01)
    raise AssertionError("sin terminar")


def _plan(tool, **params):
    return LLMResponse(text=json.dumps({"tool": tool, "params": params, "thought": "t"}), provider="fake",
                       usage=UsageMetadata(), latency_ms=1)


async def test_organize_files_then_undo_restores_by_identity(db, tmp_path):
    root = str(tmp_path)
    files = FakeFiles()
    for name in ("foto.jpg", "tarea.pdf", "notas.txt", "cancion.mp3", "raro.xyz"):
        files.add(root, name, "x")
    files.add(root, "Documentos", is_dir=True)
    files.add(root, "Documentos/notas.txt", "otra")  # colisión: no se sobrescribe
    service, cap = build(db, files=files)
    snap, reply = await run_request(cap, service, rf"organiza los archivos de {root}")
    assert "Carpeta autorizada" in reply.text
    tree = files.tree(root)
    assert "Imágenes/foto.jpg" in tree and "Documentos/tarea.pdf" in tree and "Audio/cancion.mp3" in tree
    assert "notas.txt" in tree and tree["Documentos/notas.txt"]["data"] == b"otra"
    assert snap.state is TaskState.COMPLETED, snap.report
    assert "no sobrescribí nada" in snap.report
    moves = [s for s in snap.steps if s.tool == "files.move" and s.status is StepStatus.VERIFIED]
    assert moves and all(s.reversal and s.reversal["file_id"] for s in moves)
    # Deshacer: vuelve todo a su lugar comprobando identidad.
    undo, _ = await run_request(cap, service, "deshaz lo que hiciste")
    assert undo.state is TaskState.COMPLETED, undo.report
    assert {"foto.jpg", "tarea.pdf", "cancion.mp3", "raro.xyz"} <= set(files.tree(root))


async def test_undo_skips_objects_that_changed_since(db, tmp_path):
    root = str(tmp_path)
    files = FakeFiles()
    files.add(root, "a.pdf", "1")
    service, cap = build(db, files=files)
    await run_request(cap, service, rf"organiza los archivos de {root}")
    tree = files.tree(root)
    node = tree.pop("Documentos/a.pdf")
    files.add(root, "Documentos/a.pdf", "reemplazo del usuario")  # otro objeto, mismo nombre
    undo, _ = await run_request(cap, service, "deshaz lo que hiciste")
    assert "Documentos/a.pdf" in files.tree(root) and "a.pdf" not in files.tree(root)
    assert "No toqué 1 cambio(s)" in undo.report and "Deshice" not in undo.report
    assert node["id"] != files.tree(root)["Documentos/a.pdf"]["id"]


async def test_run_tests_detects_command_and_reports_result(db, ROOT):
    files = FakeFiles()
    files.add(ROOT, "pyproject.toml", "[project]")
    files.add(ROOT, "tests", is_dir=True)
    terminal = FakeTerminal()
    terminal.results.append(CommandResult(1, False, False, 2.0, "FAILED tests/test_x.py::t\n1 failed, 3 passed",
                                          "", False, 1))
    service, cap = build(db, files=files, terminal=terminal)
    snap, _ = await run_request(cap, service, rf"corre las pruebas en {ROOT}")
    assert terminal.runs[0] == ("python -m pytest -q", ROOT)
    # La tarea era ejecutarlas y leer el resultado: completada, y el informe
    # dice con claridad que NO pasaron (sin afirmar lo contrario).
    assert snap.state is TaskState.COMPLETED
    assert "NO pasaron: terminaron con código 1 (1 fallaron, 3 pasaron)" in snap.report
    # La salida del programa es dato: al informe solo llegan números.
    assert "failed" not in snap.report


async def test_missing_test_tool_is_not_reported_as_failing_tests(db, ROOT):
    files = FakeFiles()
    files.add(ROOT, "pyproject.toml", "[project]")
    terminal = FakeTerminal()
    terminal.results.append(CommandResult(1, False, False, 0.2, "", "No module named pytest", False, 1))
    service, cap = build(db, files=files, terminal=terminal)
    snap, _ = await run_request(cap, service, rf"corre las pruebas en {ROOT}")
    assert snap.state is TaskState.FAILED
    assert "no está disponible o no arrancó" in snap.report and "NO pasaron" not in snap.report


@pytest.mark.parametrize("stdout,stderr,code", [
    ("", "Python was not found; run without arguments to install from the Microsoft Store", 9009),
    ("", "npm error Missing script: \"test\"", 1),
    ("", "No .NET SDKs were found.", 145),
    ("", "", 9009),
])
async def test_missing_runner_variants_are_not_failing_tests(db, ROOT, stdout, stderr, code):
    files = FakeFiles()
    files.add(ROOT, "pyproject.toml", "[project]")
    terminal = FakeTerminal()
    terminal.results.append(CommandResult(code, False, False, 0.2, stdout, stderr, False, 1))
    service, cap = build(db, files=files, terminal=terminal)
    snap, _ = await run_request(cap, service, rf"corre las pruebas en {ROOT}")
    assert snap.state is TaskState.FAILED and "NO pasaron" not in snap.report


async def test_unittest_is_used_without_pytest_configuration(db, ROOT):
    files = FakeFiles()
    files.add(ROOT, "tests", is_dir=True)
    files.add(ROOT, "calc.py", "x = 1")
    terminal = FakeTerminal()
    service, cap = build(db, files=files, terminal=terminal)
    await run_request(cap, service, rf"corre las pruebas en {ROOT}")
    assert terminal.runs[0][0] == "python -m unittest discover -s tests -v"


async def test_start_app_checks_http_and_leaves_service_running(db, ROOT):
    files = FakeFiles()
    files.add(ROOT, "package.json", json.dumps({"scripts": {"dev": "vite"}}))
    files.add(ROOT, "node_modules", is_dir=True)
    terminal = FakeTerminal()

    async def start_service(command, *, cwd, ready, timeout_s, shell="powershell", owner="", label=""):
        from asuna.hands.ports import ServiceInfo

        info = ServiceInfo("svc1", 777, True, True, None, None, "  ➜  Local:   http://127.0.0.1:5173/\n", None, label,
                           listening_ports=(5173,), ports_observed=True)
        terminal.services_["svc1"] = (owner, info)
        return info

    terminal.start_service = start_service
    service, cap = build(db, files=files, terminal=terminal)
    snap, _ = await run_request(cap, service, rf"levanta la app de {ROOT} y comprueba que funciona")
    assert snap.state is TaskState.COMPLETED, snap.report
    assert "responde en http://127.0.0.1:5173/ (HTTP 200) y ese puerto es de su proceso" in snap.report
    assert "Quedó en marcha al terminar" in snap.report  # servidor pertenece a la tarea y queda activo
    assert [s["service"] for s in snap.services] == ["svc1"]
    # Tras terminar, «para» en el chat (o el botón) lo detiene: solo el suyo.
    assert await service.stop_services(snap.task_id) == 1
    after = await service.snapshot(snap.task_id)
    assert after.services == () and terminal.stopped_owners == [snap.task_id]


@pytest.mark.parametrize("ports,observed,expected", [
    ((), True, "no lo sirve el proceso que inicié"),  # otro programa ya tenía el puerto
    ((), False, "no pude comprobar que ese puerto sea del proceso"),
])
async def test_start_app_answered_by_another_process_is_not_completed(db, ROOT, ports, observed, expected):
    files = FakeFiles()
    files.add(ROOT, "manage.py", "")
    terminal = FakeTerminal()

    async def start_service(command, *, cwd, ready, timeout_s, shell="powershell", owner="", label=""):
        from asuna.hands.ports import ServiceInfo

        info = ServiceInfo("svc1", 777, True, True, None, None,
                           "Starting development server at http://127.0.0.1:8000/\n", None, label,
                           listening_ports=ports, ports_observed=observed)
        terminal.services_["svc1"] = (owner, info)
        return info

    terminal.start_service = start_service
    service, cap = build(db, files=files, terminal=terminal)
    snap, _ = await run_request(cap, service, rf"levanta la app de {ROOT}")
    assert snap.state is not TaskState.COMPLETED and expected in snap.report
    assert terminal.stopped_owners == [snap.task_id]  # no completada: su servidor se detiene


async def test_start_app_without_node_modules_escalates_install(db, ROOT):
    files = FakeFiles()
    files.add(ROOT, "package.json", json.dumps({"scripts": {"dev": "vite"}}))
    terminal = FakeTerminal()
    service, cap = build(db, files=files, terminal=terminal)
    snap, _ = await run_request(cap, service, rf"levanta la app de {ROOT}")
    if not __import__("importlib").util.find_spec("asuna.hands.commands"):
        return  # el clasificador lo aporta la ruta de terminal
    assert snap.state is TaskState.NEEDS_INTERVENTION
    assert snap.escalation.risk.value == "install"
    await service.decide(snap.task_id, False)
    for _ in range(300):
        final = await service.snapshot(snap.task_id)
        if final.state not in (TaskState.NEEDS_INTERVENTION, TaskState.WORKING):
            break
        await asyncio.sleep(0.01)
    assert terminal.runs == []  # sin permiso, no se instaló nada


async def test_fix_project_with_planner_requires_tests_to_pass_again(db, ROOT):
    files = FakeFiles()
    files.add(ROOT, "pyproject.toml", "[project]")
    files.add(ROOT, "tests", is_dir=True)
    files.add(ROOT, "calc.py", "def suma(a, b):\n    return a + b + 1\n")
    terminal = FakeTerminal()
    terminal.results.extend([
        CommandResult(1, False, False, 1.0, "FAILED tests/test_calc.py::test_suma - assert 3 == 4", "", False, 1),
        CommandResult(0, False, False, 1.0, "4 passed", "", False, 2),
    ])
    script = [
        _plan("files.read", workspace=1, path="calc.py"),
        _plan("code.edit", workspace=1, path="calc.py", old="return a + b + 1", new="return a + b"),
        _plan("task.done", summary="arreglado"),
    ]
    service, cap = build(db, files=files, terminal=terminal, planner_script=script)
    snap, _ = await run_request(cap, service, rf"en {ROOT} investiga por qué fallan las pruebas y arréglalo")
    assert snap.state is TaskState.COMPLETED, snap.report
    assert files.tree(ROOT)["calc.py"]["data"] == b"def suma(a, b):\n    return a + b\n"
    assert len(terminal.runs) == 2  # reproducir + comprobar de forma independiente
    edit = next(s for s in snap.steps if s.tool == "code.edit")
    assert edit.decided_by == "model" and "-    return a + b + 1" in edit.detail["diff"]
    assert edit.reversal["original"].endswith("+ 1\n")


async def test_fix_project_focused_edit_is_applied_and_verified_by_rerunning_tests(db, ROOT):
    files = FakeFiles()
    files.add(ROOT, "pyproject.toml", "[project]")
    files.add(ROOT, "tests", is_dir=True)
    files.add(ROOT, "tests/test_calc.py", "assert suma(2, 2) == 4\n")
    files.add(ROOT, "calc.py", "def suma(a, b):\n    return a + b + 1\n")
    terminal = FakeTerminal()
    terminal.results.extend([
        CommandResult(1, False, False, 1.0, f'  File "{ROOT}\\calc.py", line 2, in suma\nAssertionError: 5 != 4',
                      "", False, 1),
        CommandResult(0, False, False, 1.0, "1 passed", "", False, 2),
    ])
    edit = LLMResponse(text=json.dumps({"path": "calc.py", "old": "return a + b + 1", "new": "return a + b"}),
                       provider="fake", usage=UsageMetadata(), latency_ms=1)
    service, cap = build(db, files=files, terminal=terminal, planner_script=[edit])
    snap, _ = await run_request(cap, service, rf"en {ROOT} investiga por qué fallan las pruebas y arréglalo")
    assert snap.state is TaskState.COMPLETED, snap.report
    assert files.tree(ROOT)["calc.py"]["data"] == b"def suma(a, b):\n    return a + b\n"
    assert [s.tool for s in snap.steps if s.decided_by == "model"] == ["code.edit"]
    assert "Volví a ejecutar las pruebas por mi cuenta" in snap.report


def test_trace_paths_are_resolved_inside_the_workspace_only():
    from asuna.hands.recipes_more import _relative_to_workspace

    assert _relative_to_workspace(r"C:\P\demo\src\calc.py", r"C:\P\demo") == "src/calc.py"
    assert _relative_to_workspace(r"C:\Python\Lib\unittest\case.py", r"C:\P\demo") is None
    assert _relative_to_workspace("./calc.py", r"C:\P\demo") == "calc.py"


async def test_fix_project_done_is_rejected_when_tests_still_fail(db, ROOT):
    files = FakeFiles()
    files.add(ROOT, "pyproject.toml", "[project]")
    files.add(ROOT, "calc.py", "x = 1\n")
    terminal = FakeTerminal()
    terminal.results.extend([CommandResult(1, False, False, 1, "1 failed", "", False, 1)] * 5)
    # Reproducir (1 fallo) + dos «terminado» rechazados (2 fallos): por debajo
    # del límite de fallos seguidos (4), así que después pregunta.
    script = [_plan("task.done", summary="listo")] * 2 + [_plan("task.need_help", question="no sé")]
    service, cap = build(db, files=files, terminal=terminal, planner_script=script)
    snap, _ = await run_request(cap, service, rf"en {ROOT} investiga por qué fallan las pruebas y arréglalo")
    assert snap.state is TaskState.NEEDS_INTERVENTION  # no aceptó su «terminado»
    assert "El planificador pregunta" in snap.escalation.question
    await service.stop(snap.task_id)


async def test_protected_or_missing_folders_are_refused_at_proposal(db, tmp_path):
    service, cap = build(db, files=FakeFiles())
    reply = await cap.handle_request("s1", cap.detect(r"organiza los archivos de C:\no\existe"), "es")
    assert reply.task_id is None and "No encuentro esa carpeta" in reply.text
    service._policy = HandsPolicy(protected_roots=(str(tmp_path),))
    reply = await cap.handle_request("s1", cap.detect(rf"organiza los archivos de {tmp_path}"), "es")
    assert reply.task_id is None and "mis propios datos" in reply.text
