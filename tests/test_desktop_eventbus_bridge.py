"""C7.0 — Bus de eventos compartido y puente scheduler → UI.

Sin Qt, sin red, sin tráfico real. Verifica que la fachada, el runner del
scheduler y los controladores compartan EXACTAMENTE el mismo `EventBus`, y que
el puente emita `REMINDERS_CHANGED` solo tras una pasada que mutó.
"""

from __future__ import annotations

from types import SimpleNamespace

from asuna.interfaces.desktop.lifecycle import emit_reminders_if_changed
from asuna.interfaces.presentation.events import EventBus, EventKind
from asuna.interfaces.presentation.facade import PresentationFacade
from asuna.scheduler.service import SchedulerPassResult, pass_changed


def _fake_app() -> SimpleNamespace:
    return SimpleNamespace(
        provider=SimpleNamespace(name="nube"),
        conversation=object(),
        session=object(),
        budget=object(),
        memory_service=None,
        reminder_service=None,
        settings=SimpleNamespace(
            identity=SimpleNamespace(owner_id="max"),
            timezone="America/Mexico_City",
        ),
    )


def test_from_app_preserves_eventbus_identity() -> None:
    bus = EventBus()
    facade = PresentationFacade.from_app(_fake_app(), events=bus)
    assert facade.events is bus  # el bus pasado NO se ignora


def test_from_app_creates_bus_when_none() -> None:
    facade = PresentationFacade.from_app(_fake_app())
    assert isinstance(facade.events, EventBus)


def test_pass_changed_empty_is_false() -> None:
    assert pass_changed(SchedulerPassResult()) is False


def test_pass_changed_true_for_each_mutation() -> None:
    assert pass_changed(SchedulerPassResult(recovered_leases=1)) is True
    assert pass_changed(SchedulerPassResult(claimed=1)) is True
    assert pass_changed(SchedulerPassResult(submitted=1)) is True
    assert pass_changed(SchedulerPassResult(duplicates=1)) is True
    assert pass_changed(SchedulerPassResult(failed_attempts=1)) is True
    # next_fire_utc por sí solo NO es una mutación.
    assert pass_changed(SchedulerPassResult(next_fire_utc=None)) is False


def test_emit_reminders_if_changed_emits_once() -> None:
    bus = EventBus()
    hits: list[object] = []
    bus.subscribe(EventKind.REMINDERS_CHANGED, lambda p: hits.append(p))
    emit_reminders_if_changed(bus, SchedulerPassResult(submitted=1))
    assert len(hits) == 1


def test_emit_reminders_if_changed_silent_on_empty() -> None:
    bus = EventBus()
    hits: list[object] = []
    bus.subscribe(EventKind.REMINDERS_CHANGED, lambda p: hits.append(p))
    emit_reminders_if_changed(bus, SchedulerPassResult())
    assert hits == []


def test_emit_reminders_if_changed_none_bus_is_noop() -> None:
    # No revienta si aún no hay bus (arranque temprano).
    emit_reminders_if_changed(None, SchedulerPassResult(claimed=1))


def test_emit_isolates_subscriber_error() -> None:
    bus = EventBus()
    hits: list[object] = []

    def boom(_p: object) -> None:
        raise RuntimeError("subscriber roto")

    bus.subscribe(EventKind.REMINDERS_CHANGED, boom)
    bus.subscribe(EventKind.REMINDERS_CHANGED, lambda p: hits.append(p))
    # Un subscriber roto NO impide notificar a los demás ni propaga excepción.
    emit_reminders_if_changed(bus, SchedulerPassResult(submitted=1))
    assert len(hits) == 1
