"""Interfaz Qt de Manos: tarjeta, indicador, bandeja, brasa y órdenes.

Offscreen: la geometría y las fuentes no se juzgan aquí (se revisan en
capturas nativas). El atajo global no se registra de verdad en la suite.
"""

from __future__ import annotations

import asyncio

import pytest

from asuna.interfaces.presentation.events import EventBus, EventKind
from asuna.interfaces.presentation.hands_dtos import HandsStepDTO, HandsTaskDTO

pytest.importorskip("PySide6")


class FakeHandsFacade:
    def __init__(self) -> None:
        self.events = EventBus()
        self.dto: HandsTaskDTO | None = None
        self.commands: list[tuple[str, str | None]] = []
        self.emergency = 0
        self.ui_hotkey: list[bool] = []
        self.escalations: list[str | None] = []
        self.hands_available = True

    async def hands_task(self, task_id=None, session_id=None):
        return self.dto

    async def hands_command(self, command, task_id=None, escalation_id=None, response_text=None):
        self.commands.append((command, task_id))
        self.escalations.append(escalation_id)
        self.response_text = response_text
        return "ok"

    def hands_emergency_stop(self):
        self.emergency += 1

    def hands_ui_hotkey(self, active):
        self.ui_hotkey.append(active)


def dto(estado: str, **kw) -> HandsTaskDTO:
    base = dict(tarea_id="a" * 32, estado=estado, titulo="Abrir y escribir", escritorio=True)
    base.update(kw)
    return HandsTaskDTO(**base)


@pytest.fixture
def window(qtbot, monkeypatch):
    from asuna.interfaces.desktop import hands as hands_mod
    from asuna.interfaces.desktop.main_window import MainWindow

    registered = []
    monkeypatch.setattr(hands_mod.GlobalHotkey, "register",
                        lambda self: registered.append(1) or setattr(self, "registered", True) or True)
    monkeypatch.setattr(hands_mod.GlobalHotkey, "unregister",
                        lambda self: setattr(self, "registered", False))
    w = MainWindow()
    qtbot.addWidget(w)
    w.registered = registered
    return w


def make(window):
    from asuna.interfaces.desktop.hands import HandsController

    facade = FakeHandsFacade()
    tasks = []
    controller = HandsController(window, facade, lambda coro: tasks.append(asyncio.ensure_future(coro)))
    controller.start()
    return controller, facade, tasks


async def settle(qtbot, tasks):
    qtbot.wait(120)
    await asyncio.sleep(0.02)
    await asyncio.gather(*tasks, return_exceptions=True)


async def test_prompt_answer_flows_through_visible_card_and_clears_on_next_question(qtbot, window):
    controller, facade, tasks = make(window)
    await settle(qtbot, tasks)
    facade.dto = dto("needs_intervention", tipo_pregunta="dialog", respuesta_texto=True,
                     pregunta="Texto de la página: nombre", pregunta_id="question-1")
    controller.apply(facade.dto)
    panel = controller.panel
    assert not panel.dialog_answer.isHidden()
    panel.dialog_answer.setText("Delta 81")
    controller.apply(facade.dto)
    assert panel.dialog_answer.text() == "Delta 81"  # routine refresh preserves draft
    panel.primary.click()
    await settle(qtbot, tasks)
    assert facade.commands[-1] == ("allow", "a" * 32)
    assert facade.escalations[-1] == "question-1"
    assert facade.response_text == "Delta 81"
    facade.dto = facade.dto.model_copy(update={"pregunta_id": "question-2"})
    controller.apply(facade.dto)
    assert panel.dialog_answer.text() == ""
    panel.secondary.click()
    await settle(qtbot, tasks)
    assert facade.commands[-1][0] == "deny" and facade.escalations[-1] == "question-2"
    assert facade.response_text is None
    await controller.aclose()


async def test_panel_hidden_without_task_and_shows_proposal(qtbot, window):
    controller, facade, tasks = make(window)
    await settle(qtbot, tasks)
    assert controller.panel.isHidden()
    facade.dto = dto("proposed")
    facade.events.emit(EventKind.HANDS_TASK_CHANGED, "a" * 32)
    await settle(qtbot, tasks)
    panel = controller.panel
    assert (not panel.isHidden())
    assert panel.primary.text() == "Empezar" and panel.secondary.text() == "No"
    assert "Nada ocurre sin tu «sí»" in panel.question.text()
    panel.primary.click()
    await settle(qtbot, tasks)
    assert ("accept", "a" * 32) in facade.commands


async def test_observed_reference_is_visible_and_clears_on_next_task(qtbot, window):
    controller, facade, tasks = make(window)
    facade.dto = dto("completed", referencia="«Documento ficticio» · monitor 2", referencia_hora="12:34:56")
    controller.refresh()
    await settle(qtbot, tasks)
    reference = controller.panel.reference
    assert not reference.isHidden() and reference.accessibleName()
    assert "Documento ficticio" in reference.text() and "12:34:56" in reference.text()
    assert "no es una vista en directo" in reference.toolTip()
    facade.dto = dto("proposed", tarea_id="b" * 32)
    controller.refresh()
    await settle(qtbot, tasks)
    assert reference.isHidden() and not reference.text()


async def test_working_task_shows_stop_overlay_tray_and_ember(qtbot, window):
    controller, facade, tasks = make(window)
    facade.dto = dto("working", actual="Escribiendo", pasos_total=3)
    controller.refresh()
    await settle(qtbot, tasks)
    panel = controller.panel
    assert (not panel.stop.isHidden()) and (not panel.pause.isHidden())
    assert "Trabajando" in panel.state.text() and "paso 3" in panel.state.text()
    assert controller.overlay.isVisible()  # el escritorio está en uso
    assert "Ctrl+Alt+Fin" in controller.overlay.text.text()
    assert controller.stop_action.isEnabled()
    assert window.registered and facade.ui_hotkey[-1] is True
    assert window.conversation._estado_brasa == "pensando"  # la tarea manda sobre «serena»
    panel.stop.click()
    await settle(qtbot, tasks)
    assert facade.emergency == 1 and ("stop", "a" * 32) in facade.commands


async def test_decision_and_help_buttons_map_to_allow_deny_and_resume(qtbot, window):
    controller, facade, tasks = make(window)
    facade.dto = dto("needs_intervention", pregunta="Eso enviaría datos a https://x. ¿Lo permito?",
                     tipo_pregunta="permission")
    controller.refresh()
    await settle(qtbot, tasks)
    assert controller.panel.primary.text() == "Permitir esta vez"
    controller.panel.secondary.click()
    await settle(qtbot, tasks)
    assert ("deny", "a" * 32) in facade.commands
    facade.dto = dto("needs_intervention", pregunta="Revisa el campo", tipo_pregunta="help")
    controller.refresh()
    await settle(qtbot, tasks)
    assert controller.panel.primary.text() == "Continuar"
    controller.panel.primary.click()
    await settle(qtbot, tasks)
    assert ("resume", "a" * 32) in facade.commands


async def test_final_report_steps_and_dismiss(qtbot, window):
    controller, facade, tasks = make(window)
    steps = (HandsStepDTO(seq=1, herramienta="desktop.open_app", estado="verified", resumen="Abierta"),
             HandsStepDTO(seq=2, herramienta="code.edit", estado="verified", resumen="Edité a.py",
                          diff="--- a/a.py\n+++ b/a.py\n"))
    facade.dto = dto("completed", informe="Completada: el objetivo quedó comprobado.", pasos=steps,
                     pasos_total=2, escritorio=False)
    controller.refresh()
    await settle(qtbot, tasks)
    panel = controller.panel
    assert "Completada" in panel.report.text()
    assert not controller.overlay.isVisible() and not controller.stop_action.isEnabled()
    assert (not panel.changes.isHidden())
    panel.toggle_steps.click()
    assert "1. Comprobado — Abierta" in panel.steps.text()
    panel.dismiss.click()
    await settle(qtbot, tasks)
    assert panel.isHidden()


async def test_finished_read_does_not_claim_background_work_is_still_running(qtbot, window):
    controller, facade, tasks = make(window)
    facade.dto = dto("working", escritorio=False)
    controller.refresh()
    await settle(qtbot, tasks)
    assert controller.panel.summary.text() == "Trabaja en segundo plano"
    facade.dto = dto("completed", escritorio=False,
        pasos=(HandsStepDTO(seq=1, herramienta="files.describe", estado="observed"),))
    controller.refresh()
    await settle(qtbot, tasks)
    assert controller.panel.summary.text() == "1 lectura"
    assert not controller.stop_action.isEnabled()
    facade.dto = dto("stopped", escritorio=False)
    controller.refresh()
    await settle(qtbot, tasks)
    assert "en curso" in controller.panel.summary.text() and "Sin acciones" in controller.panel.summary.text()


async def test_repr_of_dtos_has_no_content():
    d = dto("working", titulo="Escribe «mi secreto»", actual="«mi secreto»")
    assert "secreto" not in repr(d) and "secreto" not in str(d)


async def test_aclose_releases_hotkey_and_hides_overlay(qtbot, window):
    controller, facade, tasks = make(window)
    facade.dto = dto("working")
    controller.refresh()
    await settle(qtbot, tasks)
    await controller.aclose()
    assert not controller.hotkey.registered
    assert not controller.overlay.isVisible()


async def test_permission_buttons_answer_only_the_question_on_screen(qtbot, window):
    controller, facade, tasks = make(window)
    facade.dto = dto("needs_intervention", pregunta="¿Cierro esa ventana?", tipo_pregunta="permission",
                     pregunta_id="q-1")
    controller.refresh()
    await settle(qtbot, tasks)
    controller.panel.primary.click()
    await settle(qtbot, tasks)
    assert ("allow", "a" * 32) in facade.commands and facade.escalations[-1] == "q-1"


async def test_finished_task_with_a_running_server_offers_to_stop_it(qtbot, window):
    controller, facade, tasks = make(window)
    facade.dto = dto("completed", informe="Completada.", servicios=("npm run dev · puerto 5173",),
                     escritorio=False)
    controller.refresh()
    await settle(qtbot, tasks)
    panel = controller.panel
    assert not panel.stop_services.isHidden() and panel.stop.isHidden()
    panel.stop_services.click()
    await settle(qtbot, tasks)
    assert ("stop_services", "a" * 32) in facade.commands


async def test_overlay_only_announces_the_hotkey_when_it_was_registered(qtbot, window, monkeypatch):
    from asuna.interfaces.desktop import hands as hands_mod

    monkeypatch.setattr(hands_mod.GlobalHotkey, "register",
                        lambda self: setattr(self, "failed", True) or False)
    controller, facade, tasks = make(window)
    facade.dto = dto("working", actual="Escribiendo")
    controller.refresh()
    await settle(qtbot, tasks)
    assert "Ctrl+Alt+Fin" not in controller.overlay.text.text()
    assert "«Detener»" in controller.overlay.text.text()


async def test_a_finished_task_from_another_chat_is_not_shown(qtbot, window):
    controller, facade, tasks = make(window)
    controller._session = "chat-b"
    facade.dto = dto("completed", informe="Completada.", sesion="chat-a")
    controller.refresh()
    await settle(qtbot, tasks)
    assert controller.panel.isHidden()
    facade.dto = dto("working", sesion="chat-a")  # una tarea ACTIVA sí (su Detener tiene que verse)
    controller.refresh()
    await settle(qtbot, tasks)
    assert not controller.panel.isHidden()


def test_pending_decision_wins_the_ember_over_thinking(qtbot, window, monkeypatch):
    shown: list[str] = []
    monkeypatch.setattr(window.rail.ember, "set_state", lambda state: shown.append(state))
    window.set_hands_ember("atencion")
    window.set_ember("pensando")  # la conversación piensa, pero el usuario tiene que decidir
    assert shown[-1] == "atencion"
    window.set_hands_ember("pensando")
    window.set_ember("sin_conexion")
    assert shown[-1] == "sin_conexion"  # sin decisión pendiente, manda la conversación


def test_chord_parsing():
    from asuna.interfaces.desktop.hands import chord_label, parse_chord

    assert parse_chord("ctrl+alt+end") == (0x0003, 0x23)
    assert parse_chord("ctrl+shift+f12") == (0x0006, 0x7B)
    assert parse_chord("hyper+x") is None
    assert chord_label("ctrl+alt+end") == "Ctrl+Alt+Fin"
