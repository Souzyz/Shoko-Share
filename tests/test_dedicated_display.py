"""Dedicated presentation: real Qt/facade attachment, synthetic screen inventory.

These tests do not claim an ARZOPA is physically connected. Unity rendering and
Win32 embedding are checked by the separate native probe.
"""
from pathlib import Path
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QObject, QRect, QSettings, Signal, Qt

from asuna.interfaces.desktop.avatar import AvatarCompanion, attach_avatar
from asuna.interfaces.desktop.avatar_host import AvatarHost
from asuna.interfaces.desktop.dedicated_display import (
    AUTO_ARZOPA, DedicatedAvatarHost, DisplayController, DisplayDialog,
    DisplayWindow, resolve_screen, screen_key, screen_label, supports_dedicated,
    supports_camera, CameraControl, CAMERA_MESSAGE,
)
from asuna.interfaces.desktop.main_window import MainWindow


class Screen:
    def __init__(self, name, *, model="", serial="", manufacturer="", rect=None):
        self._name, self._model, self._serial, self._manufacturer = name, model, serial, manufacturer
        self.rect = rect or QRect(0, 0, 1920, 1080)
    def name(self): return self._name
    def model(self): return self._model
    def serialNumber(self): return self._serial
    def manufacturer(self): return self._manufacturer
    def geometry(self): return self.rect
    def availableGeometry(self): return self.rect


class Screens(QObject):
    changed = Signal()
    def __init__(self, screens, primary):
        super().__init__()
        self.items, self.main = list(screens), primary
    def screens(self): return self.items
    def primary(self): return self.main
    def update(self, screens, primary=None):
        self.items = list(screens)
        if primary is not None: self.main = primary
        self.changed.emit()


@pytest.fixture
def display(qtbot, tmp_path, monkeypatch):
    main = MainWindow(); qtbot.addWidget(main)
    primary = Screen("Primary")
    arzopa = Screen("Secondary", model="ARZOPA Z1FC", serial="synthetic-01", rect=QRect(1920, 0, 1080, 1920))
    source = Screens([primary, arzopa], primary)
    settings = QSettings(str(tmp_path / "display.ini"), QSettings.Format.IniFormat)
    companion = AvatarCompanion(Path("unused.exe"), lambda: None, main, host=main.avatar_host)
    controller = DisplayController(main, companion, settings=settings, source=source)
    companion._display_controller = controller
    qtbot.addWidget(controller.window)
    starts, switches, visible_targets = [], [], []
    monkeypatch.setattr(companion, "start", lambda: starts.append(companion.host))
    monkeypatch.setattr(companion, "set_host", switches.append)
    # The synthetic screen is not a QScreen. All selection and lifecycle above
    # this OS boundary stay real; native QScreen positioning has its own probe.
    def present(screen):
        visible_targets.append(screen)
        controller.window.setGeometry(screen.geometry())
        controller.window.show()
    monkeypatch.setattr(controller.window, "present", present)
    yield SimpleNamespace(c=controller, main=main, companion=companion, source=source,
        primary=primary, arzopa=arzopa, settings=settings, switches=switches,
        starts=starts, visible_targets=visible_targets)
    controller.close()
    main.permitir_cierre_definitivo()


def test_exact_build_capability_required(tmp_path):
    executable = tmp_path / "Shoko.exe"
    marker = tmp_path / "shoko-display-v1.json"
    assert not supports_dedicated(executable)
    for raw in ('{"version":true}', '{"version":2}', '{"version":1,"extra":0}', 'x' * 200):
        marker.write_text(raw)
        assert not supports_dedicated(executable)
    marker.write_text('{"version":1}')
    assert supports_dedicated(executable)


def test_camera_capability_is_explicit_and_separate_from_display(tmp_path):
    executable = tmp_path / "Shoko.exe"
    (tmp_path / "shoko-display-v1.json").write_text('{"version":1}')
    assert supports_dedicated(executable) and not supports_camera(executable)
    marker = tmp_path / "shoko-camera-v1.json"
    for value in ('{"version":true}', '{"version":2}', '{"version":1,"extra":0}', 'x'*200):
        marker.write_text(value)
        assert not supports_camera(executable)
    marker.write_text('{"version":1}')
    assert supports_camera(executable)


@pytest.mark.parametrize("width,height", [(1920,1080),(1080,1920),(1280,720),(720,1280)])
def test_framing_controls_expand_fit_and_emit_closed_actions(qtbot, width, height):
    window = DisplayWindow(); qtbot.addWidget(window)
    window.resize(width, height)
    window.host.show(); window.show()
    assert window.camera_panel.isHidden()
    window.framing.setEnabled(True)
    window.framing.click()
    assert window.camera_panel.isVisible()
    assert window.width() == width
    events = []; window.camera_requested.connect(events.append)
    for control, button in window.camera_buttons.items():
        assert button.width() >= button.sizeHint().width()
        assert button.height() >= 36 and button.accessibleName() and button.toolTip()
        assert window.rect().contains(button.mapTo(window, button.rect().bottomRight()))
        button.click()
    assert events == list(window.camera_buttons)
    assert set(events) == set(CameraControl)
    window.framing.click()
    assert window.camera_panel.isHidden()
    window.hide()


def test_camera_dispatch_targets_only_owned_embedded_child(qapp, monkeypatch):
    class Function:
        def __init__(self, function): self.function = function
        def __call__(self, *args): return self.function(*args)
    host = DedicatedAvatarHost()
    host._hwnd, host._pid = 100, 200
    monkeypatch.setattr(host, "supported", lambda:True)
    owned, parent, sent = [True], [int(host.winId())], []
    monkeypatch.setattr(host, "_owned", lambda hwnd,pid:owned[0] and (hwnd,pid)==(100,200))
    api = SimpleNamespace(GetParent=lambda hwnd:parent[0],
        PostMessageW=Function(lambda *args:sent.append(args) or True))
    monkeypatch.setattr(host, "_user32", lambda:api)
    for control in CameraControl:
        assert host.adjust_camera(control)
    assert sent == [(100, CAMERA_MESSAGE, int(control), 0) for control in CameraControl]
    count = len(sent)
    for invalid in (1, True, "ZOOM_IN", 99, None):
        assert not host.adjust_camera(invalid)
    owned[0] = False
    assert not host.adjust_camera(CameraControl.CENTER)
    owned[0] = True; parent[0] = 999
    assert not host.adjust_camera(CameraControl.CENTER)
    assert len(sent) == count
    host._hwnd = host._pid = 0


def test_camera_controller_does_not_send_from_integrated_old_or_stopping_player(display, monkeypatch):
    d = display
    got = []
    monkeypatch.setattr(d.c.window.host, "adjust_camera", lambda control:got.append(control) or True)
    monkeypatch.setattr(type(d.companion), "running", property(lambda _:True))
    d.c.adjust_camera(CameraControl.ZOOM_IN)
    assert not got
    d.c._camera_supported = True
    d.c.adjust_camera(CameraControl.ZOOM_IN)
    assert not got  # integrated host
    d.companion.host = d.c.window.host
    d.companion._stopping = True
    d.c.adjust_camera(CameraControl.ZOOM_IN)
    assert not got
    d.companion._stopping = False
    d.c.window.camera_buttons[CameraControl.ZOOM_IN].click()
    assert got == [CameraControl.ZOOM_IN]
    d.c.close()
    d.c.adjust_camera(CameraControl.CENTER)
    assert got == [CameraControl.ZOOM_IN]


def test_auto_never_chooses_an_unrelated_or_primary_display():
    primary = Screen("ARZOPA", model="Z1FC")
    unrelated = Screen("Dell", model="Other")
    assert resolve_screen([primary, unrelated], primary, AUTO_ARZOPA) is None
    assert resolve_screen([primary, unrelated], primary, screen_key(primary)) is None
    assert resolve_screen([primary, unrelated], primary, screen_key(unrelated)) is unrelated


def test_identity_survives_display_number_when_serial_is_available():
    before = Screen("DISPLAY2", model="ARZOPA", serial="test-serial")
    after = Screen("DISPLAY5", model="ARZOPA", serial="test-serial")
    primary = Screen("Primary")
    assert screen_key(before) == screen_key(after)
    assert resolve_screen([primary, after], primary, screen_key(before)) is after
    assert resolve_screen([primary, before, after], primary, AUTO_ARZOPA) is None
    assert resolve_screen([primary, before, after], primary, screen_key(before)) is None


@pytest.mark.parametrize("width,height,orientation", [(1920,1080,"horizontal"),(1080,1920,"vertical"),(1280,720,"horizontal"),(720,1280,"vertical")])
def test_qt_host_uses_all_available_width_and_orientation(qtbot, width, height, orientation):
    window = DisplayWindow(); qtbot.addWidget(window)
    window.resize(width, height)
    window.host.show()
    window.show()
    assert window.host.width() == width
    assert window.host.height() < height and window.host.height() > height - 100
    assert orientation in screen_label(Screen("Test", rect=QRect(0,0,width,height)))
    assert all(button.height() >= 36 and button.visibleRegion().boundingRect().width() >= button.sizeHint().width()
               for button in (window.chat, window.pause, window.leave))
    events = []; window.leave_requested.connect(lambda: events.append(True))
    window.activateWindow()
    window.leave.setFocus()
    from PySide6.QtWidgets import QApplication
    QApplication.processEvents()
    qtbot.keyClick(window.leave, Qt.Key.Key_Escape)
    assert events == [True]


def test_host_launch_uses_owned_parent_and_clean_display_flag(qapp, monkeypatch):
    host = DedicatedAvatarHost()
    monkeypatch.setattr(host, "supported", lambda: True)
    args = host.launch_arguments()
    assert args == ["-parentHWND", str(int(host.winId())), "delayed", "--dedicated-display"]
    assert "--floating" not in args


def test_native_qscreen_placement_uses_fullscreen_so_taskbar_cannot_cover_exit(qtbot, qapp):
    window = DisplayWindow(); qtbot.addWidget(window)
    screen = qapp.primaryScreen()  # offscreen fixture, never a physical display
    window.present(screen)
    assert window.isFullScreen()
    assert window.windowHandle().screen() is screen
    assert window.geometry() == screen.geometry()


def test_prepare_without_monitor_keeps_integrated_and_writes_only_on_user_choice(display):
    d = display
    d.source.update([d.primary])
    assert not d.settings.contains("enabled")
    d.c.configure(True, AUTO_ARZOPA)
    assert d.c.enabled and not d.c.window.isVisible() and d.switches == []
    assert d.settings.value("enabled", type=bool) is True
    d.c.prepare_start()
    assert d.companion.host is d.main.avatar_host and not d.starts
    assert "Preparada para conectarse" in d.c.description()


def test_disconnect_rotation_reconnect_and_primary_change(display):
    d = display
    d.c.configure(True, AUTO_ARZOPA)
    assert d.visible_targets == [d.arzopa] and d.switches == [d.c.window.host]
    d.companion.host = d.c.window.host
    d.arzopa.rect = QRect(-1920, 0, 1920, 1080)
    d.source.changed.emit()
    assert d.c.window.geometry() == d.arzopa.rect
    d.source.update([d.primary])
    assert not d.c.window.isVisible() and d.switches[-1] is d.main.avatar_host
    assert d.c.enabled  # keep the preference, not a stale screen object
    d.companion.host = d.main.avatar_host
    d.source.update([d.primary, d.arzopa])
    assert d.c.window.isVisible() and d.switches[-1] is d.c.window.host
    d.companion.host = d.c.window.host
    d.source.update([d.primary, d.arzopa], primary=d.arzopa)
    assert not d.c.window.isVisible() and d.switches[-1] is d.main.avatar_host


def test_user_hide_does_not_reopen_avatar_when_screen_returns(display):
    d = display
    d.c.configure(True, AUTO_ARZOPA)
    d.companion.running_changed.emit(False)
    count = len(d.switches)
    d.source.update([d.primary]); d.source.update([d.primary, d.arzopa])
    assert not d.c.window.isVisible() and len(d.switches) == count
    d.c.prepare_start()
    assert d.companion.host is d.c.window.host


def test_escape_routes_back_to_chat_and_disables_persistent_dedicated(display, qtbot):
    d = display
    d.c.configure(True, AUTO_ARZOPA)
    d.main._on_area("memoria")
    d.c.window.leave.click()
    assert d.main.current_area() == "conversacion" and d.main.isVisible()
    assert not d.c.enabled and d.switches[-1] is d.main.avatar_host
    assert d.settings.value("enabled", type=bool) is False
    assert not d.c.window.isVisible()


def test_closed_controller_ignores_monitor_changes(display):
    d = display
    d.c.configure(True, AUTO_ARZOPA)
    d.c.close()
    count = len(d.switches)
    d.source.update([d.primary]); d.source.update([d.primary,d.arzopa])
    assert len(d.switches) == count and not d.c.window.isVisible()


def test_dialog_never_offers_primary_and_remembers_selection(display, qtbot):
    d = display
    dialog = DisplayDialog(d.c, d.main); qtbot.addWidget(dialog)
    assert dialog.screens.count() == 2
    assert dialog.screens.findData(screen_key(d.primary)) == -1
    dialog.screens.setCurrentIndex(1)
    dialog.use.click()
    assert d.c.target == screen_key(d.arzopa) and d.c.enabled
    d.c.leave_for_other_mode()
    assert d.c.enabled is False and not d.c.window.isVisible()


def test_production_attach_connects_action_and_prepared_launcher_without_setting_user_preferences(qtbot, tmp_path, monkeypatch):
    monkeypatch.setenv("ASUNA_AVATAR_DISPLAY", "arzopa")
    monkeypatch.setattr(AvatarHost, "supported", staticmethod(lambda: True))
    starts = []
    monkeypatch.setattr(AvatarCompanion, "start", lambda self: starts.append(self.host))
    primary = Screen("Primary")
    # No external screen yet: tomorrow's launcher must start the normal chat.
    source = Screens([primary], primary)
    settings = QSettings(str(tmp_path/"isolated.ini"), QSettings.Format.IniFormat)
    executable = tmp_path/"avatar.exe"; executable.touch()
    (tmp_path/"shoko-display-v1.json").write_text('{"version":1}')
    window = MainWindow(); qtbot.addWidget(window)
    bound, integrated = [], []
    facade = SimpleNamespace(get_presence=lambda:None, bind_avatar=bound.append,
        set_avatar_integrated=integrated.append)
    child = attach_avatar(window, facade, executable=executable,
        display_settings=settings, screen_source=source)
    try:
        assert bound == [child] and starts == [window.avatar_host]
        assert child._display_controller.enabled
        assert window.display_action.isEnabled() and not settings.contains("enabled")
        window.display_action.trigger()
        assert child._display_controller.dialog.isVisible()
        child._display_controller.window.host.embedded_changed.emit(True)
        assert integrated == [True]
        assert window.conversation._companion_visible
        from asuna.core.avatar import AvatarActivity
        from asuna.interfaces.desktop.controllers.conversation import ConversationState
        from test_avatar_compania import snapshot
        window.show()
        window.show_conversation_view()
        window.conversation.render(snapshot(estado=ConversationState.SENDING, pensando=True))
        child._display_controller.window.host.embedded_changed.emit(False)
        assert child._activity is AvatarActivity.PROCESSING
        assert not window.conversation._companion_visible
    finally:
        child._display_controller.close()
        window.permitir_cierre_definitivo()


def test_sequential_host_switch_uses_same_process_and_coalesces_without_starting_a_second(qapp, monkeypatch):
    child = AvatarCompanion(Path("unused.exe"), lambda:None, host=object())
    process = child.process
    dedicated, starts = object(), []
    running = [True]
    monkeypatch.setattr(type(child), "running", property(lambda _: running[0]))
    monkeypatch.setattr(child, "invalidate_context", lambda:None)
    monkeypatch.setattr(child, "_send", lambda packet:None)
    monkeypatch.setattr(child, "start", lambda:starts.append(child.host))
    child.set_host(dedicated)
    assert child.process is process and not starts
    child.set_host(child._dock_host)
    child.set_host(dedicated)
    assert not starts
    running[0] = False
    child._restart_presentation()
    assert starts == [dedicated] and child.process is process
    child.stop()
