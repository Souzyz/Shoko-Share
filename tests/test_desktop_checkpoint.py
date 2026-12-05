"""C5.1 (commit 5) — Criterios objetivos del checkpoint (apartado K de Fable).

Máximos 960/760/640, sesiones ocultas bajo 1000 con botón accesible, foco
visible y acciones alcanzables por teclado, offline sin «Todo en orden» y sin
mensaje duplicado, sin fondos de etiqueta accidentales, y (referencia) las refs
obsoletas de recordatorio. Todo offscreen.
"""

from __future__ import annotations

import pytest

pytest.importorskip("PySide6")

from PySide6.QtWidgets import QLabel, QPushButton  # noqa: E402

from asuna.interfaces.desktop import fake_facade  # noqa: E402
from asuna.interfaces.desktop.main_window import MainWindow  # noqa: E402
from asuna.interfaces.desktop.theme import build_qss  # noqa: E402
from asuna.interfaces.desktop.views.conversation import ConversationView  # noqa: E402
from asuna.interfaces.desktop.views.today import TodayView  # noqa: E402
from asuna.interfaces.desktop.widgets.cards import ConfirmCard  # noqa: E402

_OFFLINE = "No puedo conectar con el proveedor; ahora mismo no puedo conversar."


def _texts(widget) -> list[str]:
    out = [w.text() for w in widget.findChildren(QLabel)]
    out += [w.text() for w in widget.findChildren(QPushButton)]
    return out


class TestMaxWidths:
    def test_column_maxima(self, qtbot) -> None:
        today = TodayView()
        qtbot.addWidget(today)
        assert today._column.maximumWidth() == 960
        conv = ConversationView()
        qtbot.addWidget(conv)
        assert conv._thread_col.maximumWidth() == 760
        card = ConfirmCard(fake_facade.fake_confirm_card())
        qtbot.addWidget(card)
        assert card.maximumWidth() == 640


class TestResponsiveSessions:
    def test_sessions_stay_optional_with_accessible_button(self, qtbot) -> None:
        window = MainWindow()
        qtbot.addWidget(window)
        window.show()
        window.show_conversation(fake_facade.conversation_empty())
        window.resize(900, 600)
        qtbot.wait(20)
        conv = window.conversation
        assert conv._panel.isVisible() is False
        assert conv._toggle.isVisible() is True
        assert isinstance(conv._toggle, QPushButton)  # accesible por teclado
        assert conv._toggle.focusPolicy() != 0
        # El objetivo de conversación tranquila conserva la elección al ampliar.
        window.resize(1500, 900)
        qtbot.wait(20)
        assert conv._panel.isVisible() is False
        assert conv._toggle.isVisible() is True
        conv._toggle.click()
        assert conv._panel.isVisible() is True


class TestOfflineStates:
    def test_hoy_offline_no_todo_en_orden(self, qtbot) -> None:
        view = TodayView()
        qtbot.addWidget(view)
        view.render(fake_facade.today_empty_offline(), banner=_OFFLINE)
        blob = " ".join(_texts(view))
        assert "Todo en orden" not in blob
        assert "Sin conexión" in blob

    def test_conversacion_offline_message_once_and_no_cuentame(
        self, qtbot
    ) -> None:
        view = ConversationView()
        qtbot.addWidget(view)
        view.render(fake_facade.conversation_offline())
        texts = _texts(view)
        # El mensaje offline aparece EXACTAMENTE una vez (banner), no duplicado.
        assert sum(1 for t in texts if _OFFLINE in t) == 1
        # No invita a hablar sin conexión.
        assert all("Cuéntame." not in t for t in texts)
        # El placeholder no repite el mensaje viejo.
        assert "Volveré cuando haya conexión." not in " ".join(texts)


class TestOfflineBannerLines:
    def test_two_deliberate_lines_within_75(self) -> None:
        from asuna.interfaces.desktop.screenshots import _OFFLINE_HOY

        lines = _OFFLINE_HOY.split("\n")
        assert lines == [
            "No puedo conectar con el proveedor; ahora mismo no puedo conversar.",
            "Tus recordatorios y tu memoria siguen aquí.",
        ]
        assert all(len(line) <= 75 for line in lines)

    def test_banner_renders_both_lines_once(self, qtbot) -> None:
        from asuna.interfaces.desktop.screenshots import _OFFLINE_HOY
        from asuna.interfaces.desktop.widgets.cards import make_banner

        banner = make_banner(_OFFLINE_HOY)
        qtbot.addWidget(banner)
        texts = [lbl.text() for lbl in banner.findChildren(QLabel)]
        # El mensaje va en UNA etiqueta con el salto deliberado (una sola vez).
        message_labels = [t for t in texts if "No puedo conectar con el proveedor" in t]
        assert len(message_labels) == 1
        assert "\n" in message_labels[0]
        assert "Tus recordatorios y tu memoria siguen aquí." in message_labels[0]


class TestKeyboardAccess:
    def test_reminder_actions_are_buttons(self, qtbot) -> None:
        view = TodayView()
        qtbot.addWidget(view)
        view.render(fake_facade.today_with_data())
        # Las acciones de fila son QPushButton visibles (alcanzables por teclado).
        buttons = [
            b for b in view.findChildren(QPushButton)
            if b.text() == "Ver recordatorios"
        ]
        assert len(buttons) == len(fake_facade.today_with_data().proximos)
        assert all(b.isEnabled() for b in buttons)

    def test_nav_and_sessions_focusable(self, qtbot) -> None:
        window = MainWindow()
        qtbot.addWidget(window)
        window.show()
        window.rail._buttons["memoria"].setFocus()
        qtbot.wait(5)
        assert window.rail._buttons["memoria"].hasFocus()


class TestNoAccidentalBackgrounds:
    def test_no_global_widget_background(self) -> None:
        qss = build_qss()
        # La regla global de QWidget NO pinta fondo (causa de las franjas).
        import re
        # A descendant selector such as QCalendarWidget QWidget is scoped.
        # Inspect whole selectors so the guard rejects only a global background.
        clean = re.sub(r'/\*.*?\*/', '', qss, flags=re.S)
        for selectors, declarations in re.findall(r'([^{}]+)\{([^{}]*)\}', clean):
            if 'QWidget' in (selector.strip() for selector in selectors.split(',')):
                assert not re.search(r'\bbackground(?:-color)?\s*:', declarations)
        assert "QLabel { background-color: transparent; }" in qss

    def test_labels_do_not_autofill_background(self, qtbot) -> None:
        window = MainWindow()
        qtbot.addWidget(window)
        window.show_today(fake_facade.today_with_data())
        window.show_conversation(fake_facade.conversation_with_confirmation())
        for lbl in window.findChildren(QLabel):
            assert lbl.autoFillBackground() is False
