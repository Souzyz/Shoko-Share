"""C5.1 — Sistema visual «Brasa» 2 (invariantes de componentes, offscreen).

Sin emojis en iconos ni textos, iconos propios no nulos, transparencias del
tema, movimiento reducido determinista y foco de teclado. La composición exacta
de escenas y la inspección al 200% viven en los commits 4–5.
"""

from __future__ import annotations

import pytest

pytest.importorskip("PySide6")

from PySide6.QtWidgets import QLabel, QPushButton  # noqa: E402

from asuna.interfaces.desktop import fake_facade, motion  # noqa: E402
from asuna.interfaces.desktop.icons import make_icon  # noqa: E402
from asuna.interfaces.desktop.main_window import MainWindow  # noqa: E402
from asuna.interfaces.desktop.theme import build_qss  # noqa: E402
from asuna.interfaces.desktop.widgets.ember import EmberIndicator  # noqa: E402

ICON_NAMES = (
    "hoy", "conversacion", "recordatorios", "memoria", "estado",
    "completar", "posponer", "editar", "cancelar", "anadir", "protegido",
)


_EMOJI_RANGES = (
    (0x1F000, 0x1FAFF),  # pictogramas, símbolos suplementarios
    (0x2600, 0x27BF),    # símbolos misceláneos + dingbats (☀ ⚙ ✓)
    (0x2B00, 0x2BFF),    # símbolos y flechas suplementarios
    (0x23E9, 0x23FA),    # relojes y controles (⏰)
)


def _has_emoji(text: str) -> bool:
    # Excluye deliberadamente Formas Geométricas (U+25A0–U+25FF): puntos y
    # anillos monocromos no son emojis (además ASUNA los pinta, no los escribe).
    for ch in text:
        cp = ord(ch)
        if any(lo <= cp <= hi for lo, hi in _EMOJI_RANGES):
            return True
    return False


def _all_scene_texts(window: MainWindow) -> list[str]:
    texts: list[str] = []
    for widget in window.findChildren(QLabel):
        texts.append(widget.text())
    for widget in window.findChildren(QPushButton):
        texts.append(widget.text())
    return texts


class TestIcons:
    def test_all_icons_render(self, qtbot) -> None:
        # qtbot garantiza una QApplication (QPixmap la requiere).
        assert all(not make_icon(n).isNull() for n in ICON_NAMES)

    def test_no_emoji_in_any_scene(self, qtbot) -> None:
        window = MainWindow()
        qtbot.addWidget(window)
        for setup in (
            lambda: window.show_today(fake_facade.today_empty()),
            lambda: window.show_today(fake_facade.today_with_data()),
            lambda: window.show_today(fake_facade.today_with_confirmation()),
            lambda: window.show_conversation(
                fake_facade.conversation_with_confirmation()
            ),
            lambda: window.show_gate("key_missing"),
        ):
            setup()
            qtbot.wait(1)
            offenders = [t for t in _all_scene_texts(window) if _has_emoji(t)]
            assert offenders == [], f"emoji en textos: {offenders}"


class TestTheme:
    def test_labels_transparent_by_default(self) -> None:
        qss = build_qss()
        assert "QLabel { background-color: transparent; }" in qss
        assert "QFrame { background-color: transparent; }" in qss

    def test_focus_ring_reserved(self) -> None:
        # El foco de teclado colorea un borde ya reservado (no desplaza layout).
        qss = build_qss()
        assert "border: 2px solid transparent" in qss
        assert ":focus" in qss


class TestReducedMotion:
    def test_reduced_motion_stops_ember(self, qtbot) -> None:
        motion.set_reduced_motion(True)
        try:
            ember = EmberIndicator()
            qtbot.addWidget(ember)
            ember.set_state("serena")  # normalmente animaría
            assert ember._timer.isActive() is False
        finally:
            motion.set_reduced_motion(False)

    def test_motion_on_animates_serena(self, qtbot) -> None:
        motion.set_reduced_motion(False)
        ember = EmberIndicator()
        qtbot.addWidget(ember)
        ember.set_state("serena")
        assert ember._timer.isActive() is True
        ember.set_state("atencion")  # atención es halo fijo, sin animar
        assert ember._timer.isActive() is False


class TestFocus:
    def test_nav_button_focusable(self, qtbot) -> None:
        window = MainWindow()
        qtbot.addWidget(window)
        window.show()
        button = window.rail._buttons["conversacion"]
        button.setFocus()
        qtbot.wait(5)
        assert button.hasFocus() is True
