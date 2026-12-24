"""Servicio de Manos con dobles de los puertos y SQLite real.

Recorre el ciclo completo sin tocar el escritorio: propuesta con reserva
global, autorización, receta (abrir + escribir + comprobar), pausa por
intervención del usuario sin duplicar lo ya escrito, parada a mitad de un paso,
escaladas, límites, reconciliación tras caída y diario cifrado.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from cryptography.fernet import Fernet

from asuna.config.hands import HandsSettings
from asuna.hands import intent, recipes
from asuna.hands.capability import HandsCapability
from asuna.hands.journal import HandsJournal
from asuna.hands.models import (
    StepRecord, StepStatus, TaskIntent, TaskLimits, TaskScope, TaskSpec, TaskState,
)
from asuna.hands.policy import HandsPolicy
from asuna.hands.service import HandsPorts, HandsService, ProposalBusy, TaskBusy
from asuna.llm.budget import BudgetExceededError
from asuna.security.crypto import FieldCrypto
from asuna.storage.db import Database
from asuna.storage.migrations_runner import apply_migrations
from asuna.storage.repos.hands import HandsRepo
from asuna.storage.repos.proposal_reservations import ProposalReservationsRepo

from hands_fakes import FakeDesktop, FakeTerminal

SESSION = "sesion-1"


@pytest.fixture
async def db(tmp_path):
    database = Database(tmp_path / "asuna.db")
    await apply_migrations(database)
    yield database
    await database.close()


def make_service(db, *, desktop=None, terminal=None, settings=None, clock=None, reservations=True):
    key = Fernet.generate_key()
    journal = HandsJournal(HandsRepo(db), FieldCrypto(key), owner_id="max",
                           **({"clock": clock} if clock else {}))
    ports = HandsPorts(desktop=desktop or FakeDesktop(), terminal=terminal)
    service = HandsService(journal=journal, policy=HandsPolicy(protected_roots=(r"C:\Shoko\data",)),
                           settings=settings or HandsSettings(), ports=ports, owner_id="max",
                           reservations=ProposalReservationsRepo(db) if reservations else None,
                           **({"clock": clock} if clock else {}))
    return service, key


def spec_of(text: str) -> TaskSpec:
    request = intent.parse(text)
    assert request is not None and request.spec is not None
    return request.spec


def scope_for(spec: TaskSpec, **kw) -> TaskScope:
    return TaskScope(routes=intent.routes_for(spec), apps=tuple(p["app"] for p in spec.params if p.get("app")),
                     **kw)


async def wait_final(service: HandsService, task_id: str, timeout: float = 5.0):
    for _ in range(int(timeout / 0.01)):
        snap = await service.snapshot(task_id)
        if snap is not None and snap.state not in (TaskState.WORKING, TaskState.PAUSED,
                                                     TaskState.NEEDS_INTERVENTION, TaskState.PROPOSED):
            return snap
        await asyncio.sleep(0.01)
    raise AssertionError("la tarea no terminó")


async def wait_state(service, task_id, state, timeout=3.0):
    for _ in range(int(timeout / 0.01)):
        snap = service.active_snapshot() or await service.snapshot(task_id)
        if snap is not None and snap.state is state:
            return snap
        await asyncio.sleep(0.01)
    raise AssertionError(f"no llegó a {state}")


async def test_first_run_open_type_verify_completes_with_verified_claims(db):
    desktop = FakeDesktop()
    service, _ = make_service(db, desktop=desktop)
    spec = spec_of("Abre la aplicación de prueba y escribe «Hola, Shoko»")
    proposal = await service.propose(SESSION, spec, scope_for(spec), "Abrir y escribir")
    assert proposal.state is TaskState.PROPOSED
    await service.accept(proposal.task_id)
    final = await wait_final(service, proposal.task_id)
    assert final.state is TaskState.COMPLETED, final.report
    win = next(w for w in desktop.wins.values() if w.app == "sample")
    assert win.value == "Hola, Shoko"
    assert "Comprobado: Escribí el texto y lo comprobé leyendo el campo." in final.report
    tools = [s.tool for s in final.steps]
    assert tools[0] == "desktop.open_app" and "desktop.type" in tools
    assert all(s.status in (StepStatus.VERIFIED, StepStatus.OBSERVED) for s in final.steps)
    assert desktop.guard["watch_input"] is True  # pausa ante intervención armada


async def test_spending_limit_is_explained_instead_of_an_internal_failure(db, monkeypatch):
    async def out_of_money(*_):
        raise BudgetExceededError("agotado")

    monkeypatch.setattr(recipes, "run_spec", out_of_money)
    service, _ = make_service(db)
    spec = spec_of("Abre la aplicación de prueba y escribe «Hola, Shoko»")
    proposal = await service.propose(SESSION, spec, scope_for(spec), "Abrir y escribir")
    await service.accept(proposal.task_id)
    final = await wait_final(service, proposal.task_id)
    assert final.state is TaskState.FAILED
    assert "freno de gastos" in final.report


async def test_user_intervention_pauses_and_resume_types_only_the_rest(db):
    desktop = FakeDesktop()
    desktop.interrupt_after = 4  # el usuario mueve el mouse tras 4 caracteres
    service, _ = make_service(db, desktop=desktop)
    spec = spec_of("abre la app de prueba y escribe «abcdefghij»")
    proposal = await service.propose(SESSION, spec, scope_for(spec), "t")
    await service.accept(proposal.task_id)
    paused = await wait_state(service, proposal.task_id, TaskState.PAUSED)
    assert "mouse" in paused.reason
    win = next(w for w in desktop.wins.values() if w.app == "sample")
    assert win.value == "abcd"
    await service.resume(proposal.task_id)
    final = await wait_final(service, proposal.task_id)
    assert final.state is TaskState.COMPLETED
    assert win.value == "abcdefghij"  # nada duplicado tras reanudar
    statuses = [s.status for s in final.steps if s.tool == "desktop.type"]
    assert statuses[0] is StepStatus.UNCERTAIN and statuses[-1] is StepStatus.VERIFIED


async def test_stop_mid_step_is_stopped_uncertain_and_not_undone(db):
    desktop = FakeDesktop()
    desktop.type_gate = asyncio.Event()  # el paso de escribir queda en curso
    terminal = FakeTerminal()
    service, _ = make_service(db, desktop=desktop, terminal=terminal)
    spec = spec_of("abre la aplicación de prueba y escribe «hola»")
    proposal = await service.propose(SESSION, spec, scope_for(spec), "t")
    await service.accept(proposal.task_id)
    for _ in range(300):
        if "type_text" in desktop.calls:
            break
        await asyncio.sleep(0.01)
    stopped = await service.stop(proposal.task_id)
    assert stopped is not None
    final = await wait_final(service, proposal.task_id)
    assert final.state is TaskState.STOPPED
    assert desktop.stopped is True  # interruptor del anfitrión activado
    assert proposal.task_id in terminal.stopped_owners  # solo procesos de la tarea
    assert "no se deshizo nada" in final.report
    last = final.steps[-1]
    assert last.tool == "desktop.type" and last.status is StepStatus.UNCERTAIN
    # Tras detener: nada más se ejecuta.
    calls = list(desktop.calls)
    await asyncio.sleep(0.05)
    assert desktop.calls == calls


async def test_escalation_denied_blocks_the_step_and_task_continues(db):
    desktop = FakeDesktop()
    foreign = desktop.add_foreign("notepad.exe", "Notas del usuario")
    service, _ = make_service(db, desktop=desktop)
    # Plan directo: cerrar una ventana que la tarea NO abrió → escalada.
    spec = TaskSpec(goal="cierra el bloc de notas", intents=(TaskIntent.GENERAL,), params=({},))
    scope = TaskScope(routes=("desktop",))
    proposal = await service.propose(SESSION, spec, scope, "cerrar")

    from asuna.hands import recipes_more
    from asuna.hands.models import ActionRequest

    async def fake_general(r, intent_, p, claims, planner):
        await r.act(ActionRequest(tool="desktop.windows"))
        label = next(l for l, w in r.ctx.windows.items() if w.hwnd == foreign.hwnd)
        out = await r.act(ActionRequest(tool="desktop.close", params={"window": label}))
        claims.append(("Cerrar la ventana", out.status is StepStatus.VERIFIED))
        return out.status is StepStatus.VERIFIED

    original = recipes_more.run
    recipes_more.run = fake_general
    try:
        await service.accept(proposal.task_id)
        needs = await wait_state(service, proposal.task_id, TaskState.NEEDS_INTERVENTION)
        assert needs.escalation is not None and needs.escalation.kind == "permission"
        assert await service.decide(proposal.task_id, False)
        final = await wait_final(service, proposal.task_id)
    finally:
        recipes_more.run = original
    assert foreign.hwnd in desktop.wins  # la ventana ajena sigue abierta
    assert any(s.status is StepStatus.BLOCKED for s in final.steps)
    assert final.state is TaskState.FAILED


async def test_gui_input_to_terminal_or_explorer_is_denied_not_escalated(db):
    desktop = FakeDesktop()
    cmd = desktop.add_foreign("cmd.exe", "Símbolo del sistema")
    service, _ = make_service(db, desktop=desktop)
    spec = TaskSpec(goal="escribe en la consola", intents=(TaskIntent.GENERAL,), params=({},))
    proposal = await service.propose(SESSION, spec, TaskScope(routes=("desktop",)), "t")
    from asuna.hands import recipes_more
    from asuna.hands.models import ActionRequest

    async def bypass(r, intent_, p, claims, planner):
        await r.act(ActionRequest(tool="desktop.windows"))
        label = next(l for l, w in r.ctx.windows.items() if w.hwnd == cmd.hwnd)
        out = await r.act(ActionRequest(tool="desktop.type", params={"window": label, "text": "del /s /q C:\\"}))
        claims.append(("escribir", out.status is StepStatus.VERIFIED))
        return False

    original = recipes_more.run
    recipes_more.run = bypass
    try:
        await service.accept(proposal.task_id)
        final = await wait_final(service, proposal.task_id)
    finally:
        recipes_more.run = original
    assert "type_text" not in desktop.calls
    blocked = [s for s in final.steps if s.tool == "desktop.type"]
    assert blocked and blocked[0].status is StepStatus.BLOCKED


async def test_step_limit_stops_the_loop(db):
    desktop = FakeDesktop()
    settings = HandsSettings(max_steps=2)
    service, _ = make_service(db, desktop=desktop, settings=settings)
    spec = spec_of("abre la aplicación de prueba y escribe «hola»")
    scope = scope_for(spec, limits=TaskLimits(max_steps=2))
    proposal = await service.propose(SESSION, spec, scope, "t")
    await service.accept(proposal.task_id)
    final = await wait_final(service, proposal.task_id)
    assert final.state is TaskState.FAILED
    assert "máximo de pasos" in final.report
    assert final.step_count == 2


async def test_proposal_uses_global_reservation_and_expires(db):
    now = [datetime(2026, 9, 22, 12, 0, tzinfo=timezone.utc)]
    service, _ = make_service(db, clock=lambda: now[0])
    spec = spec_of("abre la aplicación de prueba")
    first = await service.propose(SESSION, spec, scope_for(spec), "t")
    with pytest.raises(ProposalBusy):
        await service.propose(SESSION, spec, scope_for(spec), "t")
    reservations = ProposalReservationsRepo(db)
    assert await reservations.active_domain("max", SESSION, now[0]) == "hands"
    now[0] += timedelta(seconds=HandsSettings().proposal_ttl_s + 1)
    assert await service.pending(SESSION) is None
    expired = await service.snapshot(first.task_id)
    assert expired.state is TaskState.EXPIRED


async def test_reject_releases_the_reservation(db):
    service, _ = make_service(db)
    spec = spec_of("abre la aplicación de prueba")
    proposal = await service.propose(SESSION, spec, scope_for(spec), "t")
    rejected = await service.reject(proposal.task_id)
    assert rejected.state is TaskState.REJECTED
    again = await service.propose(SESSION, spec, scope_for(spec), "t")
    assert again.state is TaskState.PROPOSED


async def test_only_one_active_task(db):
    desktop = FakeDesktop()
    desktop.type_gate = asyncio.Event()
    service, _ = make_service(db, desktop=desktop)
    spec = spec_of("abre la aplicación de prueba y escribe «x»")
    proposal = await service.propose(SESSION, spec, scope_for(spec), "t")
    await service.accept(proposal.task_id)
    with pytest.raises(TaskBusy):
        await service.propose("otra-sesion", spec, scope_for(spec), "t")
    await service.stop(proposal.task_id)


async def test_journal_is_encrypted_at_rest(db, tmp_path):
    desktop = FakeDesktop()
    service, _ = make_service(db, desktop=desktop)
    spec = spec_of("abre la aplicación de prueba y escribe «SECRETO-VISIBLE-123»")
    proposal = await service.propose(SESSION, spec, scope_for(spec), "t")
    await service.accept(proposal.task_id)
    await wait_final(service, proposal.task_id)
    rows = await db.fetch_all("SELECT payload_ciphertext FROM hands_tasks")
    rows += await db.fetch_all("SELECT payload_ciphertext FROM hands_steps")
    assert rows
    for row in rows:
        assert b"SECRETO-VISIBLE-123" not in bytes(row["payload_ciphertext"])
        assert b"prueba" not in bytes(row["payload_ciphertext"])


async def test_reconcile_after_crash_marks_uncertain_without_repeating(db):
    desktop = FakeDesktop()
    service, key = make_service(db, desktop=desktop)
    spec = spec_of("abre la aplicación de prueba y escribe «hola»")
    proposal = await service.propose(SESSION, spec, scope_for(spec), "t")
    # Simula una caída: tarea en WORKING con un paso «en curso» persistido.
    journal = HandsJournal(HandsRepo(db), FieldCrypto(key), owner_id="max")
    record = await journal.get(proposal.task_id)
    record = await journal.update(record, TaskState.WORKING, {**record.data, "started_at": record.data["expires_at"]})
    await journal.put_step(proposal.task_id, StepRecord(
        seq=1, tool="desktop.type", route="desktop", status=StepStatus.RUNNING, decided_by="recipe",
        started_at=datetime.now(timezone.utc), params={"window": "v1", "text": "hola"}))
    fresh, _ = make_service(db, desktop=FakeDesktop())
    fresh._journal = HandsJournal(HandsRepo(db), FieldCrypto(key), owner_id="max")
    fixed = await fresh.reconcile()
    assert fixed == 1
    snap = await fresh.snapshot(proposal.task_id)
    assert snap.state is TaskState.UNCERTAIN
    assert snap.steps[0].status is StepStatus.UNCERTAIN
    assert "no repetí nada" in snap.reason
    assert fresh.ports.desktop.calls == []  # comprobar no repite efectos


async def test_capability_proposal_yes_and_status(db):
    desktop = FakeDesktop()
    service, _ = make_service(db, desktop=desktop)
    cap = HandsCapability(service)
    request = cap.detect("Abre la aplicación de prueba y escribe «holal usuario»")
    reply = await cap.handle_request(SESSION, request, "es")
    assert "¿Empiezo? (sí / no)" in reply.text and "escribir «holal usuario»" in reply.text
    assert reply.evidence[0].action_kind == "task_proposed"
    started = await cap.handle_control(SESSION, "sí", "es")
    assert started.evidence[0].action_kind == "task_started"
    final = await wait_final(service, started.task_id)
    assert final.state is TaskState.COMPLETED
    status = await cap.handle_control(SESSION, "¿cómo va la tarea?", "es")
    assert status is not None and "Completada" in status.text


async def test_capability_does_not_capture_unrelated_text(db):
    service, _ = make_service(db)
    cap = HandsCapability(service)
    for text in ("¿Cómo estás hoy?", "Recuérdame abrir el navegador mañana", "cuéntame un chiste"):
        assert cap.detect(text) is None or cap.detect(text).spec is None
    assert await cap.handle_control(SESSION, "sí", "es") is None  # sin propuesta: no captura


async def test_window_disappearing_mid_task_fails_fast_without_blind_retries(db):
    desktop = FakeDesktop()
    desktop.type_gate = asyncio.Event()
    service, _ = make_service(db, desktop=desktop)
    spec = spec_of("abre la aplicación de prueba y escribe «hola»")
    proposal = await service.propose(SESSION, spec, scope_for(spec), "t")
    await service.accept(proposal.task_id)
    for _ in range(300):
        if "type_text" in desktop.calls:
            break
        await asyncio.sleep(0.01)
    hwnd = next(h for h, w in desktop.wins.items() if w.app == "sample")
    del desktop.wins[hwnd]  # el usuario (u otra app) cerró la ventana
    desktop.type_gate.set()
    final = await wait_final(service, proposal.task_id)
    assert final.state is TaskState.FAILED
    assert "no seguí escribiendo a ciegas" in final.report
    assert desktop.calls.count("type_text") == 1


async def test_display_change_invalidates_observed_monitors(db):
    from asuna.hands.runner import TaskControl, TaskRunner
    from asuna.hands.executor import Executor
    from hands_fakes import MON1

    runner = TaskRunner(task_id="t" * 32, scope=TaskScope(routes=("desktop",)), executor=Executor(desktop=FakeDesktop()),
                        policy=HandsPolicy(), control=TaskControl(), record_step=None, set_state=None,
                        set_current=lambda t: None, persist_scope=None)
    runner.ctx.monitors = (MON1,)
    runner.on_host_event("display_changed", {})
    assert runner.ctx.monitors == ()


async def test_arrange_to_missing_monitor_fails_with_clear_reason(db):
    from hands_fakes import MON1

    desktop = FakeDesktop(monitors=(MON1,))
    service, _ = make_service(db, desktop=desktop)
    spec = spec_of("abre la aplicación de prueba y acomoda estas ventanas en el segundo monitor")
    proposal = await service.propose(SESSION, spec, scope_for(spec), "t")
    await service.accept(proposal.task_id)
    final = await wait_final(service, proposal.task_id)
    assert final.state is TaskState.FAILED
    assert "solo hay 1" in final.report
    assert "place" not in desktop.calls


async def test_arrange_moves_task_window_to_second_monitor(db):
    desktop = FakeDesktop()
    service, _ = make_service(db, desktop=desktop)
    spec = spec_of("abre la aplicación de prueba y acomoda estas ventanas en el segundo monitor")
    proposal = await service.propose(SESSION, spec, scope_for(spec), "t")
    await service.accept(proposal.task_id)
    final = await wait_final(service, proposal.task_id)
    assert final.state is TaskState.COMPLETED, final.report
    win = next(w for w in desktop.wins.values() if w.app == "sample")
    assert win.info.monitor == 2 and win.info.maximized
