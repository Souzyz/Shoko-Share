"""Regresiones de la revisión de Manos: servicio real, datos ficticios."""
from __future__ import annotations

import os
import json
from datetime import datetime, timedelta, timezone

import pytest

from asuna.hands.files import Listing
from asuna.hands.models import HandsError, TaskState
from hands_fakes import FakeDesktop, FakeFiles
from hands_fakes import FakeTerminal
from asuna.hands.ports import CommandResult
from asuna.llm.models import LLMResponse, UsageMetadata
from test_hands_service import db, make_service, scope_for, spec_of, wait_final, wait_state  # noqa: F401
from test_hands_tasks import build, run_request

pytestmark = pytest.mark.skipif(os.name != "nt", reason="rutas Windows")


async def test_open_calculator_does_not_require_a_spanish_window_title(db):
    from dataclasses import replace

    class EnglishDesktop(FakeDesktop):
        async def wait_window(self, match, timeout_s):
            candidate = await super().wait_window(match, timeout_s)
            if candidate is None:
                return None
            candidate = replace(candidate, title="Calculator")
            if match.title_contains and match.title_contains.casefold() not in candidate.title.casefold():
                return None
            return candidate

    service, _ = make_service(db, desktop=EnglishDesktop())
    try:
        spec = spec_of("Abre la calculadora")
        task = await service.propose("calculator-english", spec, scope_for(spec), "Abrir calculadora")
        await service.accept(task.task_id)
        snap = await wait_final(service, task.task_id)
        assert snap.state is TaskState.COMPLETED
        assert snap.steps[0].status.value == "verified"
    finally:
        await service.aclose()


async def test_existing_store_app_is_found_by_its_content_process(db):
    from dataclasses import replace

    service, cap = build(db)
    desktop = service.ports.desktop
    calculator = desktop.add_foreign("applicationframehost.exe", "Calculator")
    desktop.wins[calculator.hwnd].info = replace(calculator, app_pid=8000, app_process="calculatorapp.exe")
    unrelated = desktop.add_foreign("applicationframehost.exe", "Fotos")
    desktop.wins[unrelated.hwnd].info = replace(unrelated, app_pid=9000, app_process="photos.exe")
    try:
        snap, _ = await run_request(cap, service, "Pon la calculadora en el primer monitor maximizada")
        assert snap.state is TaskState.COMPLETED, snap.report
        assert desktop.wins[calculator.hwnd].info.maximized
        assert not desktop.wins[unrelated.hwnd].info.maximized
    finally:
        await service.aclose()


async def test_incomplete_directory_is_not_reported_as_fully_organized(db, tmp_path):
    class PartialFiles(FakeFiles):
        async def list_dir(self, *args, **kwargs):
            return Listing((await super().list_dir(*args, **kwargs))[:1], truncated=True)

    files = PartialFiles()
    root = str(tmp_path)
    files.add(root, "a.txt", "uno")
    files.add(root, "b.txt", "dos")
    service, cap = build(db, files=files)
    try:
        snap, _ = await run_request(cap, service, f"organiza los archivos de {root}")
        assert snap.state is not TaskState.COMPLETED
        assert "a.txt" in files.tree(root) and "b.txt" in files.tree(root)
        assert not any(s.tool == "files.move" for s in snap.steps)
    finally:
        await service.aclose()


async def test_fix_discovers_source_in_nested_package_without_traceback_path(db, tmp_path):
    files = FakeFiles()
    root = str(tmp_path)
    files.add(root, "pyproject.toml", "[project]")
    files.add(root, "tests/test_calc.py", "assert suma(2, 2) == 4")
    files.add(root, "src/demo/calc.py", "def suma(a, b):\n    return a + b + 1\n")
    files.add(root, "node_modules/foreign.js", "do_not_send_to_model = 1")
    terminal = FakeTerminal()
    terminal.results.extend([
        CommandResult(1, False, False, 1, "FAILED tests/test_calc.py::test_suma - assert 5 == 4", "", False, 1),
        CommandResult(0, False, False, 1, "1 passed", "", False, 2),
    ])
    edit = LLMResponse(text=json.dumps({"path": "src/demo/calc.py", "old": "return a + b + 1", "new": "return a + b"}),
                       provider="fake", usage=UsageMetadata(), latency_ms=1)
    service, cap = build(db, files=files, terminal=terminal, planner_script=[edit])
    try:
        snap, _ = await run_request(cap, service, f"en {root} investiga por qué fallan las pruebas y arréglalo")
        assert snap.state is TaskState.COMPLETED, snap.report
        assert files.tree(root)["src/demo/calc.py"]["data"] == b"def suma(a, b):\n    return a + b\n"
        assert files.tree(root)["tests/test_calc.py"]["data"] == b"assert suma(2, 2) == 4"
        assert not any(s.params.get("path", "").startswith("node_modules") for s in snap.steps)
        assert len(terminal.runs) == 2
    finally:
        await service.aclose()


async def test_history_expires_old_proposals_without_authorizing_them(db):
    now = datetime(2026, 9, 23, tzinfo=timezone.utc)
    clock = [now]
    service, _ = make_service(db, clock=lambda: clock[0])
    spec = spec_of("Abre la calculadora")
    try:
        task = await service.propose("s1", spec, scope_for(spec), "Calculadora")
        clock[0] += timedelta(minutes=11)
        history = await service.history()
        assert len(history) == 1 and history[0].state is TaskState.EXPIRED
        assert history[0].goal == spec.goal and history[0].plan
        assert service.ports.desktop.calls == []
        assert await service.pending("s1") is None
        assert (await service.snapshot(task.task_id)).state is TaskState.EXPIRED
    finally:
        await service.aclose()


async def test_large_organization_checks_budget_before_moving_any_files(db, tmp_path):
    files = FakeFiles()
    for i in range(70):
        files.add(str(tmp_path), f"archivo-{i}.txt", "dato")
    service, cap = build(db, files=files)
    try:
        snap, _ = await run_request(cap, service, f"organiza los archivos de {tmp_path}")
        assert snap.state is TaskState.FAILED
        assert "límite" in snap.report
        assert not files.calls
    finally:
        await service.aclose()


@pytest.mark.parametrize("verb", ["corre las pruebas en", "investiga por qué fallan las pruebas y arréglalo en el proyecto"])
async def test_zero_discovered_tests_do_not_prove_a_project_is_working(db, tmp_path, verb):
    files = FakeFiles()
    files.add(str(tmp_path), "tests", is_dir=True)
    terminal = FakeTerminal()
    terminal.results.append(CommandResult(0, False, False, 0.1, "", "Ran 0 tests in 0.000s\n\nOK", False, 1))
    service, cap = build(db, files=files, terminal=terminal)
    try:
        snap, _ = await run_request(cap, service, f"{verb} {tmp_path}")
        assert snap.state is not TaskState.COMPLETED
        assert "ninguna prueba" in snap.report or "no encontró pruebas" in snap.report
        assert not files.calls
    finally:
        await service.aclose()


async def test_typing_requires_a_readable_baseline_before_first_keystroke(db):
    class UnreadableFirst(FakeDesktop):
        reads = 0

        async def read_text(self, *args, **kwargs):
            self.reads += 1
            if self.reads == 1:
                raise HandsError("pattern_unsupported", "No se puede leer el campo")
            return await super().read_text(*args, **kwargs)

    desktop = UnreadableFirst()
    service, _ = make_service(db, desktop=desktop)
    spec = spec_of("Abre la aplicación de prueba y escribe «Hola»")
    try:
        proposal = await service.propose("s1", spec, scope_for(spec), "Escribir")
        await service.accept(proposal.task_id)
        snap = await wait_final(service, proposal.task_id)
        assert not any(s.tool == "desktop.type" for s in snap.steps)
        assert snap.state is not TaskState.COMPLETED
    finally:
        await service.aclose()


async def test_focus_change_pauses_and_resumes_only_the_unwritten_suffix(db):
    class LostFocus(FakeDesktop):
        interrupted = False

        async def type_text(self, hwnd, expect_pid, text, **kwargs):
            if not self.interrupted:
                self.interrupted = True
                self.wins[hwnd].value += text[:3]
                raise HandsError("target_changed", "el foco cambió", attempted=True,
                                 detail={"sent": 3, "reason": "focus_changed"})
            return await super().type_text(hwnd, expect_pid, text, **kwargs)

    desktop = LostFocus()
    service, _ = make_service(db, desktop=desktop)
    spec = spec_of("Abre la aplicación de prueba y escribe «Hola Shoko»")
    try:
        proposal = await service.propose("s1", spec, scope_for(spec), "Escribir")
        await service.accept(proposal.task_id)
        paused = await wait_state(service, proposal.task_id, TaskState.PAUSED)
        assert "foco" in paused.reason
        assert next(iter(desktop.wins.values())).value == "Hol"
        await service.resume(proposal.task_id)
        final = await wait_final(service, proposal.task_id)
        assert final.state is TaskState.COMPLETED, final.report
        assert next(iter(desktop.wins.values())).value == "Hola Shoko"
    finally:
        await service.aclose()
