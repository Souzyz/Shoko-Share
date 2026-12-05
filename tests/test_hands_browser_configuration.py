"""Connection setup through Qt, facade, service and persistent browser adapter."""
import asyncio
import json
from types import MethodType

import pytest

from asuna.hands.models import HandsError
from asuna.hands.personal_browser.adapter import PersonalBrowser
from asuna.hands.personal_browser.configuration import (
    browser_port_file, read_configuration, save_configuration,
)
from asuna.interfaces.presentation.facade import PresentationFacade
from test_hands_desktop import make, settle, window  # noqa: F401
from test_hands_service import db, make_service, scope_for, spec_of  # noqa: F401


@pytest.fixture
def connection(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "roaming"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    path = tmp_path / "link" / "connection.json"
    return PersonalBrowser(connection_path=path), path


def prepare(browser="opera_gx"):
    port = browser_port_file(browser)
    port.parent.mkdir(parents=True, exist_ok=True)
    port.write_text("54321\n/devtools/browser/fixture")
    return port


def test_only_explicit_browser_is_saved_and_restart_preserves_disconnect(connection):
    adapter, path = connection
    prepare("chrome")
    assert adapter.popup_connection_info()["state"] == "not_configured"
    # A ready different browser is not silently selected.
    with pytest.raises(HandsError, match="Activa primero"):
        adapter.configure_popup_connection("opera_gx")
    assert not path.with_name("popup-connection.json").exists()
    target = prepare()
    assert adapter.configure_popup_connection("opera_gx")["state"] == "prepared"
    reopened = PersonalBrowser(connection_path=path)
    assert reopened._debugging_port_file == target
    assert reopened.popup_connection_info()["state"] == "prepared"
    reopened.configure_popup_connection(None)
    assert not PersonalBrowser(connection_path=path, debugging_port_file=target).popup_control
    assert list(path.parent.glob("*.tmp")) == []


@pytest.mark.parametrize("raw", ["{", "[]", '{"version":true}',
    '{"version":1,"browser":[]}', '{"version":1,"browser":{},"port_file":"x"}',
    '{"version":1,"browser":"opera_gx","port_file":"relative/DevToolsActivePort"}',
    " " * 8193])
def test_invalid_saved_configuration_does_not_crash_startup(tmp_path, raw):
    saved = tmp_path / "popup-connection.json"
    saved.write_text(raw)
    assert read_configuration(saved) is None
    assert PersonalBrowser(connection_path=tmp_path / "connection.json").popup_connection_info()["state"] == "not_configured"


def test_invalid_endpoint_does_not_replace_previous_connection(connection):
    adapter, path = connection
    port = prepare()
    adapter.configure_popup_connection("opera_gx")
    saved = path.with_name("popup-connection.json").read_bytes()
    port.write_text("54321\nws://outside.test/endpoint")
    with pytest.raises(HandsError): adapter.configure_popup_connection("opera_gx")
    assert path.with_name("popup-connection.json").read_bytes() == saved
    assert adapter.popup_connection_info()["state"] == "needs_setup"
    with pytest.raises(HandsError): save_configuration(path, "")
    assert not path.exists()


async def test_visible_setup_buttons_persist_via_facade_service_and_adapter(qtbot, window, db, connection):
    adapter, path = connection
    service, _ = make_service(db)
    service.ports.browser = adapter
    controller, facade, tasks = make(window)
    facade._hands = service
    facade.hands_popup_connection = MethodType(PresentationFacade.hands_popup_connection, facade)
    try:
        controller.open_center()
        await settle(qtbot, tasks)
        center = controller._center
        center.popup_save.click()
        await settle(qtbot, tasks)
        assert "Activa primero" in center.notice.text()
        assert not path.with_name("popup-connection.json").exists()
        prepare()
        center.popup_save.click()
        await settle(qtbot, tasks)
        assert "se comprobará" in center.popup_status.text()
        assert PersonalBrowser(connection_path=path).popup_control
        center.popup_forget.click()
        await settle(qtbot, tasks)
        assert not PersonalBrowser(connection_path=path).popup_control
        assert "sin preparar" in center.popup_status.text()
    finally:
        await controller.aclose()
        await service.aclose()


async def test_configuration_cannot_change_during_an_actual_active_task(db, connection):
    adapter, path = connection
    prepare()
    service, _ = make_service(db)
    service.ports.browser = adapter
    service.ports.desktop.type_gate = asyncio.Event()
    spec = spec_of('Abre la aplicación de prueba y escribe «prueba»')
    task = await service.propose("setup-test", spec, scope_for(spec), "Tarea ficticia")
    try:
        await service.accept(task.task_id)
        with pytest.raises(HandsError, match="Termina o detén"):
            service.configure_popup_connection("opera_gx")
        assert not path.with_name("popup-connection.json").exists()
    finally:
        service.ports.desktop.type_gate.set()
        await service.aclose()
    assert service.configure_popup_connection("opera_gx")["state"] == "prepared"


async def test_duplicate_setup_signal_does_not_queue_a_second_change(qtbot, window):
    controller, facade, tasks = make(window)
    entered, finish, calls = asyncio.Event(), asyncio.Event(), []
    async def delayed(*, browser=None, save=False):
        if save:
            calls.append(browser); entered.set(); await finish.wait()
        return {"state": "prepared", "browser": "opera_gx"}
    facade.hands_popup_connection = delayed
    try:
        controller.open_center()
        await settle(qtbot, tasks)
        center = controller._center
        center.popup_connection_requested.emit("opera_gx")
        await asyncio.wait_for(entered.wait(), 1)
        assert not center.popup_forget.isEnabled()
        assert not center.popup_browser.isEnabled()
        center.popup_connection_requested.emit(None)
        await asyncio.sleep(0)
        finish.set()
        await settle(qtbot, tasks)
        assert calls == ["opera_gx"]
        assert center.popup_forget.isEnabled() and center.popup_browser.isEnabled()
    finally:
        finish.set()
        await controller.aclose()
