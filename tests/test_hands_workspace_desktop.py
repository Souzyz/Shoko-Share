"""Carpeta exacta por chat; una ventana con título parecido no prueba el destino."""
from dataclasses import replace
import ntpath

import pytest

from asuna.hands import intent
from asuna.hands.models import (ActionRequest, Rect, StepStatus, TaskIntent, TaskState,
                               TaskScope, UiElement, UiSnapshot, Workspace)
from asuna.hands.policy import HandsPolicy, PolicyContext
from asuna.hands.tools import validate
from asuna.hands.workspace_desktop import editor_shows_folder
from hands_fakes import FakeDesktop, FakeFiles
from test_hands_conversation import compose, wait_done
from test_conversation import NOW, db, persona_dir  # noqa: F401


def editor_snapshot(window, folder):
    def node(ref, role, name, parent=None):
        return UiElement(ref, window.hwnd, role, name, "", "", Rect(0, 0, 400, 300),
                         True, False, False, False, (), parent=parent)
    return UiSnapshot(window.hwnd, 1, (
        node("e1.1", "tree", "Files Explorer"), node("e1.2", "treeitem", "prueba.txt", "e1.1"),
        node("e1.3", "group", ntpath.join(folder, "prueba.txt"), "e1.2")))


class WorkspaceDesktop(FakeDesktop):
    def __init__(self, folder, *, wrong=False):
        super().__init__()
        self.folder = folder
        self.wrong = wrong
        self.args = ()
    async def launch(self, path, args=(), cwd=None):
        self.args = args
        pid = await super().launch(path, args, cwd)
        win = next(w for w in self.wins.values() if w.info.pid == pid)
        app = "code.exe" if "code.exe" in path.casefold() else "explorer.exe"
        win.info = replace(win.info, process=app, class_name="CabinetWClass" if app == "explorer.exe" else "Code",
                           title=ntpath.basename(self.folder))
        return pid
    async def folder_path(self, hwnd, expect_pid):
        self._check(hwnd, expect_pid)
        return self.folder if not self.wrong else ntpath.join(ntpath.dirname(self.folder), "otra", ntpath.basename(self.folder))
    async def snapshot(self, hwnd, expect_pid, **kwargs):
        return editor_snapshot(self._check(hwnd, expect_pid).info,
                               self.folder if not self.wrong else ntpath.join(self.folder, "otra"))


@pytest.mark.parametrize("text,kind", [
    (r'Abre la carpeta "C:\Mi carpeta\prueba"', TaskIntent.OPEN_FOLDER),
    (r'Open the folder "C:\My folder\test"', TaskIntent.OPEN_FOLDER),
    (r'Abre el proyecto "C:\Mi carpeta\prueba"', TaskIntent.OPEN_PROJECT),
])
def test_quoted_folder_path_keeps_spaces(text, kind):
    spec = intent.parse(text).spec
    assert spec.intents == (kind,)
    assert spec.params[0]["folder"] == text.split('"')[1]
    assert intent.routes_for(spec) == ("desktop", "files")


@pytest.mark.parametrize("app,noun", [("explorer", "carpeta"), ("vscode", "proyecto")])
@pytest.mark.parametrize("wrong", [False, True])
async def test_chat_verifies_the_folder_not_just_a_window(db, persona_dir, tmp_path, monkeypatch, app, noun, wrong):
    from asuna.hands import executor as executor_mod
    monkeypatch.setattr("asuna.hands.runner.GUARD_GRACE_S", 0)
    # Advance only the verification clock, without replacing asyncio's clock.
    import itertools
    monkeypatch.setattr(executor_mod, "time", type("Clock", (), {"monotonic": lambda: next(ticks)}))
    ticks = itertools.count(step=10)
    folder = tmp_path / "Carpeta con espacios"
    folder.mkdir()
    conversation, provider, service, _ = compose(db, persona_dir)
    desktop = WorkspaceDesktop(str(folder), wrong=wrong)
    files = FakeFiles()
    files.add(str(folder), "", is_dir=True)
    service.ports.desktop = desktop
    service.ports.files = files
    monkeypatch.setattr("asuna.hands.catalog.AppEntry.resolve", lambda self: (rf"C:\Apps\{'Code' if self.app_id == 'vscode' else 'explorer'}.exe", ()))
    article = "la" if noun == "carpeta" else "el"
    proposal = await conversation.handle("s1", f'Abre {article} {noun} "{folder}"', now=NOW)
    assert proposal.hands_task_id and not desktop.calls
    await conversation.handle("s1", "sí", now=NOW)
    final = await wait_done(service, proposal.hands_task_id)
    assert (final.state is TaskState.COMPLETED) is (not wrong), final.report
    assert desktop.args[-1] == str(folder)
    if app == "vscode":
        assert "--new-window" in desktop.args
    check = next(s for s in final.steps if s.tool == "desktop.check_folder")
    assert (check.status is StepStatus.VERIFIED) is (not wrong)
    assert provider.call_count == 0


def test_editor_text_outside_the_explorer_tree_is_not_folder_evidence():
    desktop = FakeDesktop()
    window = desktop.add_foreign("code.exe")
    snapshot = editor_snapshot(window, r"C:\wanted")
    assert editor_shows_folder(snapshot, r"C:\wanted")
    assert not editor_shows_folder(snapshot, r"D:\wanted")
    elements = tuple(replace(e, parent=None) if e.role == "group" else e for e in snapshot.elements)
    assert not editor_shows_folder(replace(snapshot, elements=elements), r"C:\wanted")


@pytest.mark.parametrize("app,folder,routes", [
    ("spotify", r"C:\allowed", ("desktop", "files")),
    ("explorer", r"C:\allowed", ("desktop",)),
    ("vscode", r"C:\outside", ("desktop", "files")),
    ("explorer", r"C:\allowed\protected", ("desktop", "files")),
])
def test_open_folder_cannot_bypass_the_file_policy(app, folder, routes):
    scope = TaskScope(routes=routes, apps=(app,), workspaces=(Workspace(kind="folder", root=r"C:\allowed"),))
    action = ActionRequest(tool="desktop.open_app", params={"app": app, "folder": folder})
    spec, params = validate(action)
    result = HandsPolicy(protected_roots=(r"C:\allowed\protected",)).check(action, spec, params, PolicyContext(scope=scope))
    assert result.verdict == "deny"


async def test_new_editor_window_does_not_claim_existing_windows_in_its_process(monkeypatch):
    from asuna.hands.executor import Executor, TaskContext
    desktop = FakeDesktop()
    previous = desktop.add_foreign("code.exe", "Trabajo del usuario")
    async def launch(*args, **kwargs):
        created = desktop.add_foreign("code.exe", "Proyecto nuevo")
        desktop.wins[created.hwnd].info = replace(created, pid=previous.pid)
        return previous.pid
    monkeypatch.setattr(desktop, "launch", launch)
    monkeypatch.setattr("asuna.hands.catalog.AppEntry.resolve", lambda self: (r"C:\Apps\Code.exe", ()))
    ctx = TaskContext("t", TaskScope(routes=("desktop",), apps=("vscode",)))
    action = ActionRequest(tool="desktop.open_app", params={"app": "vscode"})
    spec, params = validate(action)
    out = await Executor(desktop=desktop).execute(ctx, spec, params)
    assert out.status is StepStatus.VERIFIED and ctx.task_hwnds
    assert previous.hwnd not in ctx.task_hwnds and previous.pid not in ctx.task_pids
    close = ActionRequest(tool="desktop.close", params={"window": ctx.label_for(previous)})
    spec, params = validate(close)
    result = HandsPolicy().check(close, spec, params, PolicyContext(scope=ctx.scope, window=previous,
        task_pids=ctx.task_pids, task_hwnds=ctx.task_hwnds))
    assert result.verdict == "escalate"


@pytest.mark.parametrize("count,active,expected", [(1, None, 0), (2, None, None), (2, 1, 1)])
async def test_this_folder_requires_one_explorer_or_the_foreground_one(db, persona_dir, tmp_path, monkeypatch, count, active, expected):
    from asuna.hands.capability import HandsCapability
    _, _, service, desktop = compose(db, persona_dir)
    folders = []
    reads = []
    by_window = {}
    for i in range(count):
        folder = tmp_path / str(i)
        folder.mkdir()
        folders.append(str(folder))
        w = desktop.add_foreign("explorer.exe", str(i))
        desktop.wins[w.hwnd].info = replace(w, class_name="CabinetWClass", foreground=i == active)
        by_window[w.hwnd] = str(folder)
    async def path(hwnd, pid):
        reads.append(hwnd)
        return by_window[hwnd]
    monkeypatch.setattr(desktop, "folder_path", path)
    found = await HandsCapability(service).explorer_folder()
    assert found == (None if expected is None else folders[expected])
    assert len(reads) == (0 if expected is None else 1)


@pytest.mark.parametrize("change", ["title", "pid", "none"])
async def test_explorer_path_revalidates_its_window_after_shell_read(monkeypatch, change):
    from asuna.hands.windows.host_client import WindowsHost
    from asuna.hands.models import HandsError
    desktop = FakeDesktop()
    original = replace(desktop.add_foreign("explorer.exe", "Carpeta"), class_name="CabinetWClass")
    fresh = replace(original, title="Nueva") if change == "title" else replace(original, pid=999) if change == "pid" else original
    answers = iter((original, fresh))
    host = WindowsHost()
    async def info(_hwnd):
        return next(answers)
    monkeypatch.setattr(host, "window_info", info)
    monkeypatch.setattr("asuna.hands.windows.explorer.folder_of", lambda hwnd, title: r"C:\prueba")
    if change == "pid":
        with pytest.raises(HandsError):
            await host.folder_path(original.hwnd, original.pid)
    else:
        result = await host.folder_path(original.hwnd, original.pid)
        assert result == (None if change == "title" else r"C:\prueba")


async def test_folder_reparse_never_reaches_application_launch(monkeypatch):
    from asuna.hands.executor import Executor, TaskContext
    from asuna.hands.files import WorkspaceEntry
    from asuna.hands.models import HandsError
    files = FakeFiles()
    async def stat(*args):
        return WorkspaceEntry("", "link", True, 0, 0, "1:3", reparse=True)
    monkeypatch.setattr(files, "stat", stat)
    monkeypatch.setattr("asuna.hands.catalog.AppEntry.resolve", lambda self: (r"C:\Windows\explorer.exe", ()))
    desktop = FakeDesktop()
    scope = TaskScope(routes=("desktop", "files"), apps=("explorer",),
                      workspaces=(Workspace(kind="folder", root=r"C:\prueba"),))
    spec, params = validate(ActionRequest(tool="desktop.open_app", params={"app": "explorer", "folder": r"C:\prueba"}))
    with pytest.raises(HandsError):
        await Executor(desktop=desktop, files=files).execute(TaskContext("t", scope), spec, params)
    assert not desktop.calls
