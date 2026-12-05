"""Ruedas de hora, día del mes e intervalo (selector III): pintado, teclado,
accesibilidad, objetivos táctiles y preservación EXACTA del valor recibido.
"""

from __future__ import annotations

from datetime import time

import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QKeyEvent

from asuna.interfaces.desktop.widgets.horarios import AVISO_DIA_AJUSTABLE
from asuna.interfaces.desktop.widgets.ruedas import (
    LADO_MINIMO,
    RuedaDiaMes,
    RuedaHoras,
    RuedaIntervalo,
)


def _pulsar(widget, tecla, *, shift: bool = False) -> None:  # noqa: ANN001
    modificador = (
        Qt.KeyboardModifier.ShiftModifier
        if shift
        else Qt.KeyboardModifier.NoModifier
    )
    widget.keyPressEvent(
        QKeyEvent(QKeyEvent.Type.KeyPress, tecla, modificador)
    )


class TestRuedaHoras:
    def _rueda(self, qtbot, valor=None):  # noqa: ANN001, ANN202
        rueda = RuedaHoras(valor=valor)
        qtbot.addWidget(rueda)
        return rueda

    def test_valor_exacto_se_conserva_sin_tocar_nada(self, qtbot) -> None:
        rueda = self._rueda(qtbot, time(7, 37))
        assert rueda.valor() == time(7, 37)
        etiquetas = [b.text() for b in rueda._botones.values()]
        assert etiquetas == ["07:00", "07:15", "07:30", "07:37", "07:45", "08:00"]
        assert rueda._botones[time(7, 37)].isChecked() is True

    def test_hora_con_segundos_se_conserva(self, qtbot) -> None:
        rueda = self._rueda(qtbot, time(7, 30, 20))
        assert rueda.valor() == time(7, 30, 20)

    def test_elegir_un_cuarto_emite_el_valor(self, qtbot) -> None:
        rueda = self._rueda(qtbot, time(7, 37))
        elegidas: list[time] = []
        rueda.hora_cambiada.connect(elegidas.append)
        rueda._botones[time(7, 45)].click()
        assert elegidas == [time(7, 45)]
        assert rueda.valor() == time(7, 45)
        # Al elegir un cuarto, el valor propio desaparece de la rueda.
        assert time(7, 37) not in rueda._botones

    def test_chips_de_franja(self, qtbot) -> None:
        rueda = self._rueda(qtbot, time(7, 37))
        elegidas: list[time] = []
        rueda.hora_cambiada.connect(elegidas.append)
        rueda._franjas["noche"].click()
        assert elegidas == [time(20, 0)]
        assert rueda._franjas["noche"].isChecked() is True
        assert rueda._franjas["manana"].isChecked() is False

    def test_ajuste_fino_visible(self, qtbot) -> None:
        rueda = self._rueda(qtbot, time(7, 37))
        elegidas: list[time] = []
        rueda.hora_cambiada.connect(elegidas.append)
        rueda._mas.click()
        rueda._menos.click()
        rueda._menos.click()
        assert elegidas == [time(7, 42), time(7, 37), time(7, 32)]

    def test_navegacion_por_cuartos_con_los_botones(self, qtbot) -> None:
        rueda = self._rueda(qtbot, time(7, 37))
        rueda._rueda_lay.itemAt(0).widget().click()   # ‹
        assert rueda.valor() == time(7, 30)

    def test_sin_hora_no_inventa_ninguna(self, qtbot) -> None:
        rueda = self._rueda(qtbot, None)
        assert rueda.valor() is None
        assert rueda._botones == {}
        assert rueda._menos.isEnabled() is False
        assert rueda._mas.isEnabled() is False
        assert "Elige una franja" in rueda._resumen.text()
        _pulsar(rueda, Qt.Key.Key_Right)
        assert rueda.valor() is None

    def test_teclado_cuartos_y_ajuste_fino(self, qtbot) -> None:
        rueda = self._rueda(qtbot, time(7, 37))
        _pulsar(rueda, Qt.Key.Key_Right)
        assert rueda.valor() == time(7, 45)
        _pulsar(rueda, Qt.Key.Key_Left)
        assert rueda.valor() == time(7, 30)
        _pulsar(rueda, Qt.Key.Key_Right, shift=True)
        assert rueda.valor() == time(7, 35)
        _pulsar(rueda, Qt.Key.Key_Left, shift=True)
        assert rueda.valor() == time(7, 30)

    def test_el_teclado_no_se_sale_del_dia(self, qtbot) -> None:
        rueda = self._rueda(qtbot, time(23, 59))
        _pulsar(rueda, Qt.Key.Key_Right, shift=True)
        assert rueda.valor() == time(23, 59)

    def test_establecer_no_emite(self, qtbot) -> None:
        rueda = self._rueda(qtbot, time(7, 37))
        elegidas: list[time] = []
        rueda.hora_cambiada.connect(elegidas.append)
        rueda.establecer(time(9, 0))
        assert rueda.valor() == time(9, 0)
        assert elegidas == []

    def test_el_teclado_conserva_el_foco_en_la_rueda(self, qtbot) -> None:
        # Repintar destruye los botones: sin devolver el foco, navegar con el
        # teclado se cortaría al primer paso.
        rueda = self._rueda(qtbot, time(7, 30))
        _pulsar(rueda, Qt.Key.Key_Right)
        assert rueda.focusWidget() is rueda._botones[time(7, 45)]
        _pulsar(rueda, Qt.Key.Key_Right, shift=True)
        assert rueda.focusWidget() is rueda._botones[time(7, 50)]

    def test_establecer_no_mueve_el_foco(self, qtbot) -> None:
        rueda = self._rueda(qtbot, time(7, 30))
        assert rueda.focusWidget() is None
        rueda.establecer(time(9, 0))
        assert rueda.focusWidget() is None

    def test_el_ajuste_fino_con_botones_deja_el_foco_donde_estaba(
        self, qtbot
    ) -> None:
        # Los botones ±5 min no se reconstruyen: conservan su foco sin ayuda.
        rueda = self._rueda(qtbot, time(7, 30))
        rueda._mas.click()
        assert rueda.focusWidget() is None

    def test_con_hora_la_rueda_no_repite_la_lectura(self, qtbot) -> None:
        # El resumen del editor ya la dice; aquí solo quedaría duplicada.
        rueda = self._rueda(qtbot, time(19, 30))
        assert rueda._resumen.text() == ""
        assert rueda._resumen.isVisibleTo(rueda) is False
        # Pero sigue estando en el nombre accesible del botón vigente.
        assert (
            rueda._botones[time(19, 30)].accessibleName()
            == "7:30 de la noche, hora actual"
        )

    def test_accesibilidad_y_objetivos(self, qtbot) -> None:
        rueda = self._rueda(qtbot, time(7, 37))
        assert LADO_MINIMO >= 32
        for boton in list(rueda._botones.values()) + list(
            rueda._franjas.values()
        ) + [rueda._menos, rueda._mas]:
            assert boton.minimumWidth() >= 32
            assert boton.minimumHeight() >= 32
            assert boton.objectName() == "recToggle"
        assert (
            rueda._botones[time(7, 37)].accessibleName()
            == "7:37 de la mañana, hora actual"
        )
        assert rueda._menos.accessibleName() == "quitar cinco minutos"
        assert rueda._mas.accessibleName() == "agregar cinco minutos"
        assert rueda._franjas["noche"].accessibleName().startswith("Noche, ")


class TestRuedaDiaMes:
    def _rueda(self, qtbot, valor=None):  # noqa: ANN001, ANN202
        rueda = RuedaDiaMes(valor=valor)
        qtbot.addWidget(rueda)
        return rueda

    def test_muestra_siete_valores_centrados_en_el_actual(self, qtbot) -> None:
        # Rueda HORIZONTAL: siete a la vista, los 31 alcanzables navegando.
        rueda = self._rueda(qtbot, 15)
        assert rueda.dias_visibles() == (12, 13, 14, 15, 16, 17, 18)
        assert rueda._botones[15].isChecked() is True

    def test_la_ventana_se_desplaza_en_los_extremos(self, qtbot) -> None:
        assert self._rueda(qtbot, 1).dias_visibles() == (1, 2, 3, 4, 5, 6, 7)
        assert self._rueda(qtbot, 31).dias_visibles() == (
            25, 26, 27, 28, 29, 30, 31
        )

    def test_nombres_accesibles(self, qtbot) -> None:
        rueda = self._rueda(qtbot, 15)
        assert rueda._botones[15].accessibleName() == "día 15"
        rueda.establecer(31)
        assert (
            rueda._botones[31].accessibleName()
            == "día 31, puede ajustarse en meses más cortos"
        )

    def test_navegacion_con_los_botones(self, qtbot) -> None:
        rueda = self._rueda(qtbot, 15)
        rueda._siguiente.click()
        assert rueda.valor() == 16
        rueda._anterior.click()
        rueda._anterior.click()
        assert rueda.valor() == 14

    def test_los_extremos_desactivan_su_flecha(self, qtbot) -> None:
        assert self._rueda(qtbot, 1)._anterior.isEnabled() is False
        assert self._rueda(qtbot, 31)._siguiente.isEnabled() is False

    @pytest.mark.parametrize("dia", [29, 30, 31])
    def test_aviso_solo_con_dia_ajustable(self, qtbot, dia: int) -> None:
        rueda = self._rueda(qtbot, dia)
        assert rueda.aviso() == AVISO_DIA_AJUSTABLE
        assert rueda._aviso.isVisible() or rueda._aviso.isVisibleTo(rueda)

    def test_sin_dia_ajustable_no_hay_aviso(self, qtbot) -> None:
        rueda = self._rueda(qtbot, 15)
        assert rueda.aviso() == ""
        assert rueda._aviso.isVisibleTo(rueda) is False

    def test_elegir_emite_y_actualiza_el_aviso(self, qtbot) -> None:
        rueda = self._rueda(qtbot, 28)
        elegidos: list[int] = []
        rueda.dia_cambiado.connect(elegidos.append)
        rueda._botones[31].click()
        assert elegidos == [31]
        assert rueda.valor() == 31
        assert rueda.aviso() == AVISO_DIA_AJUSTABLE
        rueda._botones[28].click()
        assert rueda.aviso() == ""

    def test_teclado(self, qtbot) -> None:
        rueda = self._rueda(qtbot, 15)
        _pulsar(rueda, Qt.Key.Key_Right)
        assert rueda.valor() == 16
        _pulsar(rueda, Qt.Key.Key_Left)
        assert rueda.valor() == 15
        _pulsar(rueda, Qt.Key.Key_PageDown)
        assert rueda.valor() == 22
        _pulsar(rueda, Qt.Key.Key_PageUp)
        assert rueda.valor() == 15
        _pulsar(rueda, Qt.Key.Key_Home)
        assert rueda.valor() == 1
        _pulsar(rueda, Qt.Key.Key_End)
        assert rueda.valor() == 31

    def test_el_teclado_no_se_sale_del_rango(self, qtbot) -> None:
        rueda = self._rueda(qtbot, 1)
        _pulsar(rueda, Qt.Key.Key_Left)
        assert rueda.valor() == 1
        _pulsar(rueda, Qt.Key.Key_PageUp)
        assert rueda.valor() == 1
        rueda.establecer(31)
        _pulsar(rueda, Qt.Key.Key_Right)
        assert rueda.valor() == 31
        _pulsar(rueda, Qt.Key.Key_PageDown)
        assert rueda.valor() == 31

    def test_todos_los_dias_son_alcanzables(self, qtbot) -> None:
        rueda = self._rueda(qtbot, 1)
        vistos = set()
        for _ in range(31):
            vistos.update(rueda.dias_visibles())
            _pulsar(rueda, Qt.Key.Key_Right)
        assert vistos == set(range(1, 32))

    def test_sin_dia_no_se_elige_ninguno(self, qtbot) -> None:
        rueda = self._rueda(qtbot, None)
        assert rueda.valor() is None
        assert not any(b.isChecked() for b in rueda._botones.values())
        assert rueda.dias_visibles() == (1, 2, 3, 4, 5, 6, 7)
        _pulsar(rueda, Qt.Key.Key_Right)
        assert rueda.valor() is None

    def test_objetivos_tactiles(self, qtbot) -> None:
        rueda = self._rueda(qtbot, 15)
        for boton in rueda._botones.values():
            assert boton.minimumWidth() >= 32
            assert boton.minimumHeight() >= 32
            assert boton.objectName() == "recToggle"


class TestRuedaIntervalo:
    def _rueda(self, qtbot, valor=None):  # noqa: ANN001, ANN202
        rueda = RuedaIntervalo(valor=valor)
        qtbot.addWidget(rueda)
        return rueda

    def test_intervalo_exacto_se_conserva_e_intercala(self, qtbot) -> None:
        rueda = self._rueda(qtbot, 37)
        assert rueda.valor() == 37
        assert [b.text() for b in rueda._botones.values()] == [
            "15", "30", "37", "45", "60", "90", "120"
        ]
        assert rueda._botones[37].isChecked() is True

    def test_valores_frecuentes(self, qtbot) -> None:
        rueda = self._rueda(qtbot, 60)
        assert sorted(rueda._botones) == [15, 30, 45, 60, 90, 120]

    def test_elegir_emite(self, qtbot) -> None:
        rueda = self._rueda(qtbot, 37)
        elegidos: list[int] = []
        rueda.intervalo_cambiado.connect(elegidos.append)
        rueda._botones[90].click()
        assert elegidos == [90]
        assert rueda.valor() == 90
        assert 37 not in rueda._botones

    def test_ajuste_fino(self, qtbot) -> None:
        rueda = self._rueda(qtbot, 37)
        rueda._mas.click()
        assert rueda.valor() == 42
        rueda._menos.click()
        assert rueda.valor() == 37

    def test_teclado(self, qtbot) -> None:
        rueda = self._rueda(qtbot, 37)
        _pulsar(rueda, Qt.Key.Key_Right)
        assert rueda.valor() == 45
        _pulsar(rueda, Qt.Key.Key_Left)
        assert rueda.valor() == 30
        _pulsar(rueda, Qt.Key.Key_Right, shift=True)
        assert rueda.valor() == 35

    def test_el_teclado_conserva_el_foco(self, qtbot) -> None:
        rueda = self._rueda(qtbot, 37)
        _pulsar(rueda, Qt.Key.Key_Right)
        assert rueda.focusWidget() is rueda._botones[45]

    def test_establecer_no_mueve_el_foco(self, qtbot) -> None:
        rueda = self._rueda(qtbot, 37)
        rueda.establecer(90)
        assert rueda.focusWidget() is None

    def test_sin_intervalo_no_hay_seleccion(self, qtbot) -> None:
        rueda = self._rueda(qtbot, None)
        assert rueda.valor() is None
        assert not any(b.isChecked() for b in rueda._botones.values())
        assert rueda._menos.isEnabled() is False
        _pulsar(rueda, Qt.Key.Key_Right)
        assert rueda.valor() is None

    def test_objetivos_tactiles(self, qtbot) -> None:
        rueda = self._rueda(qtbot, 37)
        for boton in list(rueda._botones.values()) + [rueda._menos, rueda._mas]:
            assert boton.minimumWidth() >= 32
            assert boton.minimumHeight() >= 32
            assert boton.objectName() == "recToggle"


class TestSinRelojPropio:
    def test_las_ruedas_no_consultan_el_reloj_del_sistema(self) -> None:
        from pathlib import Path

        fuente = Path(
            "src/asuna/interfaces/desktop/widgets/ruedas.py"
        ).read_text(encoding="utf-8")
        assert "datetime.now" not in fuente
        assert "date.today" not in fuente
        assert "currentTime" not in fuente
        assert "QDateTime" not in fuente
