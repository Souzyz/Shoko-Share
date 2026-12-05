"""C5 — Shell visual «Brasa» (pruebas de componentes, headless offscreen).

Verifican estructura y comportamiento (no fuentes ni píxeles): construcción,
colapso adaptable del riel, estados vacíos/con datos, que la ConfirmCard lleva
la referencia versionada (jamás texto al parser), navegación, Gate y el chip de
disponibilidad. Además, el pipeline de capturas produce 16 PNG.
"""

from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip("PySide6")

from asuna.interfaces.desktop import fake_facade  # noqa: E402
from asuna.interfaces.desktop.gate import GateView  # noqa: E402
from asuna.interfaces.desktop.main_window import MainWindow  # noqa: E402
from asuna.interfaces.desktop.views.today import TodayView  # noqa: E402
from asuna.interfaces.desktop.widgets.cards import ConfirmCard, ProviderChip  # noqa: E402


def _texts(widget) -> str:
    from PySide6.QtWidgets import QLabel

    return " ".join(
        label.text() for label in widget.findChildren(QLabel)
    )


class TestShell:
    def test_main_window_builds(self, qtbot) -> None:
        window = MainWindow()
        qtbot.addWidget(window)
        assert window.rail is not None
        assert window.today is not None
        assert window.conversation is not None

    def test_rail_collapses_below_threshold(self, qtbot) -> None:
        window = MainWindow()
        qtbot.addWidget(window)
        window.show()
        window.resize(1000, 700)
        qtbot.wait(20)
        assert window.rail.width() == window.rail.COLLAPSED_WIDTH
        window.resize(1500, 900)
        qtbot.wait(20)
        assert window.rail.width() == window.rail.FULL_WIDTH

    def test_nav_signal_switches_area(self, qtbot) -> None:
        window = MainWindow()
        qtbot.addWidget(window)
        window.rail.area_selected.emit("conversacion")
        assert window._content.currentWidget() is window.conversation
        window.rail.area_selected.emit("hoy")
        assert window._content.currentWidget() is window.today


class TestToday:
    def test_empty_shows_no_reminders_message(self, qtbot) -> None:
        view = TodayView()
        qtbot.addWidget(view)
        view.render(fake_facade.today_empty())
        assert "No tienes recordatorios para hoy" in _texts(view)

    def test_with_data_shows_reminders(self, qtbot) -> None:
        view = TodayView()
        qtbot.addWidget(view)
        view.render(fake_facade.today_with_data())
        blob = _texts(view)
        assert "Llamar a mamá" in blob and "Gimnasio" in blob


class TestConfirmCard:
    def test_carries_ref_and_buttons_not_text(self, qtbot) -> None:
        dto = fake_facade.fake_confirm_card()
        card = ConfirmCard(dto)
        qtbot.addWidget(card)
        # El botón lleva la referencia versionada, no un lexema para el parser.
        assert card.ref == dto.ref
        assert card.revisar.text() == "Revisar en conversación"  # UI-6, no confirma en Hoy


class TestGate:
    def test_reason_missing_and_invalid(self, qtbot) -> None:
        gate = GateView()
        qtbot.addWidget(gate)
        gate.set_reason("key_missing")
        assert "Necesito tu clave" in _texts(gate)
        gate.set_reason("key_invalid")
        assert "no abre tus recuerdos" in _texts(gate)


class TestProviderChip:
    def test_serene_states(self, qtbot) -> None:
        chip = ProviderChip()
        qtbot.addWidget(chip)
        chip.set_state("nube", "disponible")
        assert "disponible" in chip.text()
        chip.set_state("nube", "sin_conexion")
        assert "sin conexión" in chip.accessibleName()  # UI-6 elide por ancho real
        # «sin conexión» es disponibilidad, no el nombre del proveedor.
        assert chip.text().startswith("Nube")


class TestCloseAndGate:
    def test_close_emits_request_not_direct_close(self, qtbot) -> None:
        window = MainWindow()
        qtbot.addWidget(window)
        fired = []
        window.close_requested.connect(lambda: fired.append(True))
        window.show_today(fake_facade.today_empty())
        assert window.is_gate_mode() is False
        window.close()  # ✕: no cierra por su cuenta, delega la decisión
        assert fired == [True]

    def test_gate_mode_tracked(self, qtbot) -> None:
        window = MainWindow()
        qtbot.addWidget(window)
        window.show_gate("key_missing")
        assert window.is_gate_mode() is True
        window.show_today(fake_facade.today_empty())
        assert window.is_gate_mode() is False

    def test_gate_retry_enable_toggle(self, qtbot) -> None:
        window = MainWindow()
        qtbot.addWidget(window)
        window.gate.set_retry_enabled(False)
        assert window.gate._retry.isEnabled() is False
        window.gate.set_retry_enabled(True)
        assert window.gate._retry.isEnabled() is True


class TestScreenshotPipeline:
    def test_render_all_produces_pngs(self, qtbot, tmp_path: Path) -> None:
        from asuna.interfaces.desktop.screenshots import SCENES, render_all

        # 9 Hoy/Conversación + 17 Recordatorios + 13 Memoria + 11 Estado +
        # gate + arranque_fallido.
        assert len(SCENES) == 52
        # Subconjunto representativo (Hoy + Recordatorios) para verificar el
        # pipeline —tres resoluciones por escena— sin generar las 156 capturas.
        saved = render_all(tmp_path, scenes=("hoy_vacio", "recordatorios_lista"))
        assert len(saved) == 6
        pngs = list(tmp_path.glob("*.png"))
        assert len(pngs) == 6
        assert {p.name for p in pngs} == {
            "hoy_vacio__1920x1080.png", "hoy_vacio__1366x768.png",
            "hoy_vacio__900x600.png",
            "recordatorios_lista__1920x1080.png",
            "recordatorios_lista__1366x768.png",
            "recordatorios_lista__900x600.png",
        }
        assert all(p.stat().st_size > 0 for p in pngs)
