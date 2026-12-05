"""Real floating panel/menu with synthetic monitors and an owned Win32 seam."""
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QObject, QRect, Signal

from asuna.interfaces.desktop.dedicated_display import screen_key
from asuna.interfaces.desktop.floating_avatar import FloatingAvatarHost


class Screen:
    def __init__(self, name, rect): self.label, self.rect = name, rect
    def name(self): return self.label
    def model(self): return self.label
    def manufacturer(self): return self.label
    def serialNumber(self): return self.label
    def geometry(self): return self.rect
    def availableGeometry(self): return self.rect


class Screens(QObject):
    changed = Signal()
    def __init__(self):
        super().__init__()
        self.main = Screen('Primary', QRect(0, 0, 1280, 720))
        self.external = Screen('ARZOPA', QRect(-1920, -200, 1920, 1080))
        self.items = [self.main, self.external]
    def screens(self): return tuple(self.items)
    def primary(self): return self.main


class Function:
    def __init__(self, callback): self.callback = callback
    def __call__(self, *args): return self.callback(*args)


@pytest.fixture
def floating(qtbot, monkeypatch):
    source = Screens()
    host = FloatingAvatarHost(screen_source=source)
    qtbot.addWidget(host); qtbot.addWidget(host.panel)
    host._hwnd, host._pid = 11, 22
    monkeypatch.setattr(host, '_owned', lambda hwnd,pid:(hwnd,pid)==(11,22))
    placements, visibility = [], []
    def rectangle(hwnd, target):
        assert hwnd == int(host.panel.winId())
        rect = target._obj
        rect.left, rect.top = host.panel.x(), host.panel.y()
        rect.right, rect.bottom = rect.left+host.panel.width(), rect.top+host.panel.height()
        return True
    api = SimpleNamespace(GetWindowRect=Function(rectangle),
        SetWindowPos=Function(lambda *args:placements.append(args) or True),
        ShowWindow=lambda *args:visibility.append(args))
    monkeypatch.setattr(host, '_user32', lambda:api)
    yield SimpleNamespace(host=host, source=source, placements=placements, visibility=visibility, api=api)
    host.reset()


def assert_accessible(floating, screen):
    host = floating.host
    available = screen.availableGeometry()
    assert available.contains(host.panel.frameGeometry())
    args = floating.placements[-1]
    assert args[0] == 11 and args[1] == -1
    assert args[2] >= available.left()
    assert args[3] >= available.top()
    assert args[2]+args[4] <= available.right()+1
    assert args[3]+args[5] <= available.bottom()+1


def test_initial_floating_target_follows_selected_display_instead_of_primary(floating):
    f = floating
    assert f.host.target_screen() is f.source.external
    f.host.place_on_screen(f.host.target_screen(), remember=False)
    assert_accessible(f, f.source.external)
    f.host.preferred_target = lambda:screen_key(f.source.main)
    # Explicit primary selection uses the floating menu (dedicated excludes it).
    f.host.place_on_screen(f.source.main)
    assert f.host.target_screen() is f.source.main
    assert_accessible(f, f.source.main)


def test_real_screen_menu_can_move_to_negative_secondary_and_back(floating):
    f = floating
    f.host.place_on_screen(f.source.main)
    f.host.screen_menu.aboutToShow.emit()
    assert len(f.host.screen_menu.actions()) == 2
    f.host.screen_menu.actions()[1].trigger()
    assert f.host.target_screen() is f.source.external
    assert_accessible(f, f.source.external)
    f.host.screen_menu.actions()[0].trigger()
    assert_accessible(f, f.source.main)


def test_drag_can_cross_screen_edge_before_clamping_on_release(floating):
    f = floating
    f.host.place_on_screen(f.source.main)
    f.host.panel._system_move = True
    f.host.panel.move(-100, 30)  # straddles edge; do not snap back mid-drag
    assert f.host.panel.x() == -100
    f.host.panel.move(-1400, -180)
    f.host._place()
    f.host.panel._system_move = False
    f.host._place()
    assert f.host.target_screen() is f.source.external
    assert_accessible(f, f.source.external)


def test_disconnect_recovers_both_windows_and_reconnect_restores_choice(floating):
    f = floating
    f.host.place_on_screen(f.source.external)
    f.source.items = [f.source.main]; f.source.changed.emit()
    assert f.host.panel.isVisible()
    assert_accessible(f, f.source.main)
    assert f.host._target_key == screen_key(f.source.external)
    f.source.items.append(f.source.external); f.source.changed.emit()
    assert_accessible(f, f.source.external)
    f.source.items = []; f.source.changed.emit()
    assert not f.host.panel.isVisible()
    assert f.visibility == [(11, 0)]


def test_native_placement_uses_physical_panel_rect_and_one_dpi_conversion(floating, monkeypatch):
    f = floating
    def physical(hwnd, target):
        rect = target._obj
        rect.left, rect.top, rect.right, rect.bottom = -2100, -270, -1575, 150
        return True
    f.api.GetWindowRect = Function(physical)
    monkeypatch.setattr(f.host.panel, 'devicePixelRatioF', lambda:1.5)
    f.host.place_on_screen(f.source.external)
    native = f.placements[-1]
    assert native[2:5] == (-2100, 150, 525)
    assert native[5] == 630


def test_removed_menu_target_and_foreign_pid_do_not_move_windows(floating, monkeypatch):
    f = floating
    f.host.place_on_screen(f.source.main)
    before = list(f.placements)
    f.source.items = [f.source.main]
    f.host.place_on_screen(f.source.external)
    assert f.placements == before
    monkeypatch.setattr(f.host, '_owned', lambda *_:False)
    f.host._place(); f.source.changed.emit()
    assert f.placements == before
