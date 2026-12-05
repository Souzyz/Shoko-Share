"""Correctivo de la revisión adversarial del núcleo de Manos (2026-09-22).

Cada prueba reproduce un hallazgo confirmado:
- Un «sí» del usuario se guardaba como RIESGO concedido y valía para cualquier
  acción de ese riesgo en cualquier ruta (cerrar otra ventana, enviar a otro
  origen, otro comando). Ahora vale solo para la huella de la acción exacta.
- La terminal solo miraba el riesgo más grave del comando y no recibía las
  rutas protegidas de Shoko ni el directorio de trabajo.
- Un elemento observado en OTRA ventana heredaba la aprobación de la ventana
  indicada en la acción.
- La búsqueda de archivos devolvía líneas de archivos de credenciales.
- Atajos globales (tecla Windows, Alt+Tab, Impr Pant…) no estaban vetados.
- El intérprete con modelo aceptaba un comando que el usuario no escribió.
"""

from __future__ import annotations

import asyncio

import pytest

from asuna.hands import runner as runner_mod
from asuna.hands.executor import Executor
from asuna.hands.models import (
    ActionRequest, Rect, RiskKind, StepStatus, TaskScope, TaskState, WindowInfo, Workspace,
)
from asuna.hands.policy import HandsPolicy, PolicyContext, submit_origins
from asuna.hands.ports import WebElement
from asuna.hands.runner import TaskControl, TaskRunner
from asuna.hands.sensitive import is_secret_file
from asuna.hands.tools import validate

from hands_fakes import FakeDesktop, FakeFiles, FakeTerminal
from test_hands_service import db  # noqa: F401 - fixture compartido

WS = Workspace(kind="project", root=r"C:\Proyectos\demo")
SCOPE = TaskScope(routes=("desktop", "browser", "files", "terminal"), apps=("sample",),
                  workspaces=(WS,), downloads_dir=r"C:\Users\usuario\Downloads\Shoko")
POLICY = HandsPolicy(protected_roots=(r"C:\Shoko\data", r"C:\Shoko\persona"))


def win(hwnd: int, pid: int, process: str = "notepad.exe") -> WindowInfo:
    return WindowInfo(hwnd, pid, process, "t", "c", Rect(0, 0, 10, 10), 1, True, False, False, True, False)


def check(tool, params, *, window=None, web=None, scope=SCOPE, task_pids=frozenset(), task_hwnds=frozenset()):
    action = ActionRequest(tool=tool, params=params)
    spec, parsed = validate(action)
    return POLICY.check(action, spec, parsed, PolicyContext(scope=scope, task_pids=task_pids,
                                                            task_hwnds=task_hwnds, window=window,
                                                            web_element=web))


def approve(scope: TaskScope, decision) -> TaskScope:
    assert decision.verdict == "escalate" and decision.grant
    return scope.model_copy(update={"approvals": (*scope.approvals, decision.grant)})


# --- aprobación ligada a la acción exacta -------------------------------------------------

def test_closing_one_foreign_window_does_not_approve_closing_another():
    first = check("desktop.close", {"window": "v1"}, window=win(11, 90))
    scope = approve(SCOPE, first)
    assert check("desktop.close", {"window": "v1"}, window=win(11, 90), scope=scope).allowed
    assert check("desktop.close", {"window": "v1"}, window=win(12, 91), scope=scope).verdict == "escalate"
    # Misma ventana, otro proceso (HWND reciclado): no hereda.
    assert check("desktop.close", {"window": "v1"}, window=win(11, 92), scope=scope).verdict == "escalate"


def test_close_approval_never_becomes_a_route_wide_or_risk_wide_grant():
    scope = approve(SCOPE, check("desktop.close", {"window": "v1"}, window=win(11, 90)))
    # Antes: OUT_OF_SCOPE concedido ⇒ abrir apps fuera del alcance y comandos fuera del espacio pasaban.
    assert check("desktop.open_app", {"app": "calculator"}, scope=scope).verdict == "escalate"
    assert check("shell.run", {"workspace": 1, "command": r"Copy-Item a.txt C:\Windows\a.txt"},
                 scope=scope).verdict == "deny"
    assert "granted" not in TaskScope.model_fields and scope.approvals == ("close:11:90",)


def test_submit_approval_is_per_origin():
    form = lambda origin: WebElement(ref="w1.2", role="button", name="Enviar", tag="button", in_form=True,  # noqa: E731
                                     form_method="POST", form_action_origin=origin)
    scope = approve(SCOPE, check("browser.click", {"element": "w1.2"}, web=form("https://a.example")))
    assert check("browser.click", {"element": "w1.2"}, web=form("https://a.example"), scope=scope).allowed
    assert check("browser.click", {"element": "w1.2"}, web=form("https://b.example"),
                 scope=scope).verdict == "escalate"
    # El guardián de red del navegador recibe exactamente esos orígenes.
    assert submit_origins(scope) == ("https://a.example",)


def test_terminal_approval_is_per_command_and_directory():
    push = check("shell.run", {"workspace": 1, "command": "git push origin main"})
    scope = approve(SCOPE, push)
    assert push.risk is RiskKind.PUBLISH
    assert check("shell.run", {"workspace": 1, "command": "git push origin main"}, scope=scope).allowed
    assert check("shell.run", {"workspace": 1, "command": "git push origin main --force"},
                 scope=scope).verdict == "escalate"
    assert check("shell.run", {"workspace": 1, "command": "git push origin main", "subdir": "sub"},
                 scope=scope).verdict == "escalate"
    assert check("shell.run", {"workspace": 1, "command": "npm publish"}, scope=scope).verdict == "escalate"


def test_trash_approval_is_per_file():
    scope = approve(SCOPE, check("files.trash", {"workspace": 1, "path": "a.txt"}))
    assert check("files.trash", {"workspace": 1, "path": "a.txt"}, scope=scope).allowed
    assert check("files.trash", {"workspace": 1, "path": "b.txt"}, scope=scope).verdict == "escalate"


def test_legacy_granted_risks_are_dropped_when_reading_an_old_journal():
    old = TaskScope.model_validate({"routes": ["terminal"], "workspaces": [WS.model_dump()],
                                    "granted": ["publish", "out_of_scope"]})
    assert old.approvals == ()
    assert check("shell.run", {"workspace": 1, "command": "git push"}, scope=old).verdict == "escalate"


# --- terminal: todos los riesgos, rutas protegidas y directorio -----------------------------

def test_terminal_requires_every_risk_not_only_the_worst():
    # PUBLISH + fuera del espacio: el más grave no basta; OUT_OF_SCOPE nunca se concede.
    decision = check("shell.run", {"workspace": 1, "command": r"git push; Remove-Item C:\Users\usuario\x.txt"})
    assert decision.verdict == "deny" and decision.risk is RiskKind.OUT_OF_SCOPE


def test_terminal_sees_shoko_protected_roots_and_the_real_cwd():
    decision = check("shell.run", {"workspace": 1, "command": r"Get-ChildItem C:\Shoko\data"})
    assert decision.verdict == "deny" and decision.risk is RiskKind.PROTECTED
    inside = TaskScope(routes=("terminal",), workspaces=(Workspace(kind="folder", root=r"C:\Shoko"),))
    decision = check("shell.run", {"workspace": 1, "command": "Set-Content notas.txt hola", "subdir": "data"},
                     scope=inside)
    assert decision.verdict == "deny"


def test_escalation_question_names_the_command():
    from asuna.hands.runner import _question
    from asuna.hands.tools import REGISTRY

    action = ActionRequest(tool="shell.run", params={"workspace": 1, "command": "git push origin main"})
    spec, parsed = validate(action)
    decision = POLICY.check(action, spec, parsed, PolicyContext(scope=SCOPE))
    assert "git push origin main" in _question(decision, spec, parsed)
    assert REGISTRY  # el registro sigue cargado


# --- escritorio: observar y escribir solo en ventanas de la tarea ------------------------------

def test_reading_or_typing_into_a_foreign_window_needs_max():
    foreign = win(20, 300, "notepad.exe")  # Bloc de notas del usuario; la tarea no lo abrió ni lo autorizó
    assert check("desktop.snapshot", {"window": "v1"}, window=foreign).verdict == "escalate"
    assert check("desktop.type", {"window": "v1", "text": "x"}, window=foreign).verdict == "escalate"
    scope = SCOPE.model_copy(update={"apps": ("sample", "notepad")})
    assert check("desktop.snapshot", {"window": "v1"}, window=foreign, scope=scope).allowed
    assert check("desktop.place", {"window": "v1", "monitor": 2}, window=foreign).allowed


def test_store_app_frame_is_judged_by_its_content_process():
    frame = WindowInfo(30, 400, "applicationframehost.exe", "Calculadora", "ApplicationFrameWindow",
                       Rect(0, 0, 10, 10), 1, True, False, False, True, False,
                       app_pid=401, app_process="calculatorapp.exe")
    assert check("desktop.type", {"window": "v1", "text": "2+2"}, window=frame,
                 task_hwnds=frozenset({30})).allowed
    unresolved = WindowInfo(31, 400, "applicationframehost.exe", "Algo", "ApplicationFrameWindow",
                            Rect(0, 0, 10, 10), 1, True, False, False, True, False)
    assert check("desktop.type", {"window": "v1", "text": "x"}, window=unresolved,
                 task_hwnds=frozenset({31})).verdict == "deny"


@pytest.mark.parametrize("chord", [
    "win+r", "Win+E", "lwin+d", "windows", "meta+l", "super+x", "alt+tab", "alt+shift+tab", "ctrl+esc",
    "ctrl+shift+esc", "alt+esc", "alt+space", "ctrl+alt+tab", "ctrl+alt+del", "ctrl+alt+decimal",
    "printscreen", "alt+prtsc", "volumemute", "mediaplaypause", "Ctrl + Alt + End",
])
def test_global_chords_are_never_sent(chord):
    decision = check("desktop.keys", {"window": "v1", "keys": [chord]}, window=win(1, 50, "pythonw.exe"),
                     task_pids=frozenset({50}))
    assert decision.verdict == "deny", chord


@pytest.mark.parametrize("chord", ["ctrl+s", "enter", "ctrl+end", "shift+tab", "f5", "ctrl+alt+2"])
def test_ordinary_chords_still_work(chord):
    assert check("desktop.keys", {"window": "v1", "keys": [chord]}, window=win(1, 50, "pythonw.exe"),
                 task_pids=frozenset({50})).allowed


# --- ejecutor: elementos atados a su ventana y búsqueda sin credenciales -----------------------

def _runner(desktop=None, files=None, terminal=None, scope=SCOPE, answers=()):
    control = TaskControl()
    answers = list(answers)
    asked: list[str] = []

    async def record_step(record):
        return None

    async def set_state(state, message, escalation):
        if state is TaskState.NEEDS_INTERVENTION and escalation is not None:
            asked.append(escalation.question)
            asyncio.get_running_loop().call_soon(control.decide, answers.pop(0) if answers else False)

    async def persist_scope(scope):
        return None

    runner = TaskRunner(task_id="t" * 32, scope=scope,
                        executor=Executor(desktop=desktop, files=files, terminal=terminal),
                        policy=POLICY, control=control, record_step=record_step, set_state=set_state,
                        set_current=lambda _: None, persist_scope=persist_scope)
    return runner, asked


@pytest.fixture(autouse=True)
def _no_grace(monkeypatch):
    monkeypatch.setattr(runner_mod, "GUARD_GRACE_S", 0.0)


async def test_element_from_another_window_is_rejected_before_any_effect():
    desktop = FakeDesktop()
    runner, _ = _runner(desktop)
    await runner.act(ActionRequest(tool="desktop.open_app", params={"app": "sample"}))
    await runner.act(ActionRequest(tool="desktop.open_app", params={"app": "sample"}))
    snap_a = await runner.act(ActionRequest(tool="desktop.snapshot", params={"window": "v1"}))
    ref_a = next(e["ref"] for e in snap_a.observation["elements"] if e["role"] == "edit")
    await runner.act(ActionRequest(tool="desktop.snapshot", params={"window": "v2"}))
    before = list(desktop.calls)
    out = await runner.act(ActionRequest(tool="desktop.set_value",
                                         params={"window": "v2", "element": ref_a, "text": "x"}))
    assert out.status is StepStatus.FAILED and out.error_code == "target_changed" and not out.attempted
    assert desktop.calls == before  # ni set_value ni nada con efecto
    ok = await runner.act(ActionRequest(tool="desktop.set_value",
                                        params={"window": "v1", "element": ref_a, "text": "hola"}))
    assert ok.status is StepStatus.VERIFIED


async def test_runner_stores_the_exact_grant_and_asks_again_for_another_window():
    desktop = FakeDesktop()
    a, b = desktop.add_foreign("notepad.exe"), desktop.add_foreign("notepad.exe")
    runner, asked = _runner(desktop, answers=[True, False])
    runner.ctx.windows.update({"v1": a, "v2": b})
    first = await runner.act(ActionRequest(tool="desktop.close", params={"window": "v1"}))
    assert first.status is StepStatus.VERIFIED and runner.scope.approvals == (f"close:{a.hwnd}:{a.pid}",)
    second = await runner.act(ActionRequest(tool="desktop.close", params={"window": "v2"}))
    assert second.status is StepStatus.BLOCKED and len(asked) == 2
    assert b.hwnd in desktop.wins


async def test_browser_element_missing_from_last_observation_is_not_acted_on():
    runner, _ = _runner()
    out = await runner.act(ActionRequest(tool="browser.click", params={"element": "w9.1"}))
    assert out.status is StepStatus.FAILED and out.error_code == "target_changed"


async def test_search_never_returns_lines_from_credential_files():
    files = FakeFiles()
    files.add(WS.root, ".env", "TOKEN=abc123")
    files.add(WS.root, "config/secrets.json", '{"TOKEN": "x"}')
    files.add(WS.root, "src/app.py", "TOKEN = os.environ['TOKEN']")
    runner, _ = _runner(files=files)
    out = await runner.act(ActionRequest(tool="files.search", params={"workspace": 1, "pattern": "TOKEN"}))
    rels = [h["rel"] for h in out.observation["matches"]]
    assert rels == ["src/app.py"]


def test_secret_file_rule_is_shared():
    for rel in (".env", "a/.env.local", "certs/server.pem", "id_ed25519", ".aws/credentials",
                "keys.kdbx", ".ssh/config", r"sub\secrets.yaml"):
        assert is_secret_file(rel), rel
    for rel in ("src/env.py", "environment.md", "keyboard.txt", "monkey.py"):
        assert not is_secret_file(rel), rel


# --- intérprete con modelo: el comando tiene que venir del usuario ----------------------------------

def test_model_interpretation_cannot_invent_a_command():
    from asuna.hands.planner import validate_interpretation

    text = r"En C:\Proyectos\demo corre las pruebas"
    invented = {"steps": [{"intent": "run_command", "project": r"C:\Proyectos\demo",
                           "command": "Remove-Item -Recurse -Force ."}]}
    assert validate_interpretation(text, invented, ()) is None
    written = {"steps": [{"intent": "run_command", "project": r"C:\Proyectos\demo", "command": "npm test"}]}
    assert validate_interpretation(r"En C:\Proyectos\demo ejecuta npm test", written, ()) is not None


async def test_browser_guard_is_armed_with_the_task_origins_only():
    from hands_fakes import FakeBrowser

    browser = FakeBrowser()
    scope = SCOPE.model_copy(update={"submit_origins": ("https://a.example",),
                                     "approvals": ("submit:https://b.example", "close:1:2")})
    control = TaskControl()

    async def noop(*_a, **_k):
        return None

    runner = TaskRunner(task_id="t" * 32, scope=scope, executor=Executor(browser=browser), policy=POLICY,
                        control=control, record_step=noop, set_state=noop, set_current=lambda _: None,
                        persist_scope=noop)
    await runner.act(ActionRequest(tool="browser.navigate", params={"url": "https://a.example/"}))
    assert browser.policies[-1] == ("https://a.example", "https://b.example")


async def test_browser_guard_is_reset_when_the_task_ends(db):  # noqa: F811 - fixture compartido
    from cryptography.fernet import Fernet

    from asuna.config.hands import HandsSettings
    from asuna.hands.capability import HandsCapability
    from asuna.hands.journal import HandsJournal
    from asuna.hands.service import HandsPorts, HandsService
    from asuna.security.crypto import FieldCrypto
    from asuna.storage.repos.hands import HandsRepo
    from asuna.storage.repos.proposal_reservations import ProposalReservationsRepo
    from hands_fakes import FakeBrowser

    browser = FakeBrowser()
    service = HandsService(
        journal=HandsJournal(HandsRepo(db), FieldCrypto(Fernet.generate_key()), owner_id="max"),
        policy=HandsPolicy(), settings=HandsSettings(),
        ports=HandsPorts(desktop=FakeDesktop(), browser=browser), owner_id="max",
        reservations=ProposalReservationsRepo(db))
    cap = HandsCapability(service)
    reply = await cap.handle_request("s1", cap.detect("ve a example.com"), "es")
    await service.accept(reply.task_id)
    for _ in range(300):
        snap = await service.snapshot(reply.task_id)
        if snap.state in (TaskState.COMPLETED, TaskState.FAILED, TaskState.UNCERTAIN):
            break
        await asyncio.sleep(0.01)
    assert browser.calls and browser.policies[-1] == ()
    await service.aclose()


async def test_terminal_escalation_then_approval_runs_only_that_command():
    terminal = FakeTerminal()
    runner, asked = _runner(terminal=terminal, answers=[True, False])
    await runner.act(ActionRequest(tool="shell.run", params={"workspace": 1, "command": "git push origin main"}))
    await runner.act(ActionRequest(tool="shell.run", params={"workspace": 1, "command": "git push origin dev"}))
    assert [c for c, _ in terminal.runs] == ["git push origin main"]
    assert len(asked) == 2 and "git push origin main" in asked[0]
