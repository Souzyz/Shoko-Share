"""Editor de Recordatorios integrado con el selector (commit IV).

Cubre lo que solo se ve al juntar las piezas: contexto real, degradación a
neutro, preservación EXACTA de valores, reutilización del formulario entre
renders (el refresco periódico no puede arruinar la edición) y 900×600.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta

import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QKeyEvent
from PySide6.QtWidgets import QLabel, QPushButton

from asuna.interfaces.desktop.controllers.reminders import (
    ReminderEditorView,
    ReminderPreviewView,
    RemindersSnapshot,
    RemindersState,
)
from asuna.interfaces.desktop.views.reminders import RemindersView
from asuna.interfaces.desktop.widgets.calendario import CalendarioMensual
from asuna.interfaces.desktop.widgets.horarios import AVISO_DIA_AJUSTABLE
from asuna.interfaces.desktop.widgets.ruedas import (
    RuedaDiaMes,
    RuedaHoras,
    RuedaIntervalo,
)

HOY = date(2026, 8, 6)          # jueves
ZONA = "America/Mexico_City"


def _contexto(*, dia: date = HOY, hora: time = time(7, 37), zona: str = ZONA):  # noqa: ANN202
    from asuna.interfaces.presentation.dtos import ReminderEditorContextDTO

    ahora = datetime.combine(dia, hora)
    return ReminderEditorContextDTO(
        zona_horaria=zona,
        ahora_local=ahora,
        generado_en=ahora,
        vigente_hasta=ahora + timedelta(seconds=60),
    )


def _snap(
    *,
    recurrencia: str = "once",
    contenido: str = "Gimnasio",
    fecha: date | None = None,
    hora: time | None = None,
    dias: tuple[int, ...] = (),
    dia_mes: int | None = None,
    intervalo: int | None = None,
    aviso: str | None = None,
    contexto=_contexto(),  # noqa: B008, ANN001
    zona: str = ZONA,
    ocupado: bool = False,
    confirmacion=None,  # noqa: ANN001
) -> RemindersSnapshot:
    return RemindersSnapshot(
        estado=(
            RemindersState.PENDING_CONFIRMATION if confirmacion
            else RemindersState.EDITING
        ),
        editor=ReminderEditorView(
            modo="crear", contenido=contenido, recurrencia=recurrencia,
            fecha=fecha, hora=hora, dias_semana=dias, dia_mes=dia_mes,
            intervalo_min=intervalo, aviso=aviso,
        ),
        contexto=contexto,
        zona_horaria=zona,
        confirmacion=confirmacion,
        ocupado=ocupado,
        disponibilidad="disponible",
    )


def _vista(qtbot, snapshot=None):  # noqa: ANN001, ANN202
    view = RemindersView()
    qtbot.addWidget(view)
    view.render(snapshot if snapshot is not None else _snap())
    return view


def _editor(view):  # noqa: ANN001, ANN202
    return view._editor_widget


def _textos(view) -> str:  # noqa: ANN001
    partes = [
        w.text() for w in view.findChildren(QLabel) if w.text()
    ] + [b.text() for b in view.findChildren(QPushButton) if b.text()]
    return "\n".join(partes)


def _boton(view, texto: str):  # noqa: ANN001, ANN202
    return next(b for b in view.findChildren(QPushButton) if b.text() == texto)


def _procesar() -> None:
    """Cursa los `deleteLater` pendientes: lo retirado debe DESTRUIRSE, no
    quedarse colgando como hijo invisible."""
    from PySide6.QtCore import QEvent
    from PySide6.QtWidgets import QApplication

    QApplication.processEvents()
    # processEvents no cursa DeferredDelete por sí solo.
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


class TestUnaVez:
    def test_accesos_rapidos_visibles(self, qtbot) -> None:
        view = _vista(qtbot)
        etiquetas = [b.text() for b in _editor(view)._chips.values()]
        assert etiquetas == ["Hoy", "Mañana", "Este fin de semana", "En una semana"]

    def test_el_calendario_arranca_plegado(self, qtbot) -> None:
        view = _vista(qtbot)
        assert view.findChildren(CalendarioMensual) == []
        assert _boton(view, "Elegir otra fecha").isEnabled() is True

    def test_abrir_el_calendario_ocupa_el_lugar_de_los_chips(self, qtbot) -> None:
        view = _vista(qtbot)
        _boton(view, "Elegir otra fecha").click()
        assert len(view.findChildren(CalendarioMensual)) == 1
        # No se suma a los accesos rápidos: los sustituye (900×600).
        assert _editor(view)._chips == {}

    def test_elegir_un_dia_pliega_y_actualiza_el_resumen(self, qtbot) -> None:
        view = _vista(qtbot, _snap(hora=time(19, 30)))
        _boton(view, "Elegir otra fecha").click()
        calendario = view.findChildren(CalendarioMensual)[0]
        calendario._botones[date(2026, 8, 13)].click()
        _procesar()
        assert view.findChildren(CalendarioMensual) == []
        assert _editor(view)._calendario is None
        assert _editor(view)._fecha == date(2026, 8, 13)
        assert "jueves 13 de agosto" in _editor(view)._resumen.text()

    def test_plegar_devuelve_el_foco_al_boton(self, qtbot) -> None:
        view = _vista(qtbot, _snap(hora=time(19, 30)))
        _boton(view, "Elegir otra fecha").click()
        calendario = view.findChildren(CalendarioMensual)[0]
        calendario._botones[date(2026, 8, 13)].click()
        _procesar()
        editor = _editor(view)
        assert editor._boton_calendario.text() == "Elegir otra fecha"
        assert view.focusWidget() is editor._boton_calendario

    def test_los_atajos_y_el_calendario_comparten_fila(self, qtbot) -> None:
        # §5.2: a 1920 van en una sola línea; la fila envuelve sola si no cabe.
        view = _vista(qtbot)
        view.resize(1920, 1080)
        view.show()
        qtbot.wait(10)
        editor = _editor(view)
        fila = {c.y() for c in editor._chips.values()}
        fila.add(editor._boton_calendario.y())
        assert len(fila) == 1

    def test_escape_pliega_el_calendario_sin_cancelar_el_editor(
        self, qtbot
    ) -> None:
        view = _vista(qtbot)
        cancelados: list[bool] = []
        view.cancel_editor_requested.connect(lambda: cancelados.append(True))
        _boton(view, "Elegir otra fecha").click()
        calendario = view.findChildren(CalendarioMensual)[0]
        calendario.keyPressEvent(QKeyEvent(
            QKeyEvent.Type.KeyPress, Qt.Key.Key_Escape,
            Qt.KeyboardModifier.NoModifier,
        ))
        _procesar()
        assert view.findChildren(CalendarioMensual) == []
        assert _editor(view)._calendario is None
        assert cancelados == []      # Esc plegó, no canceló

    def test_un_chip_fija_la_fecha(self, qtbot) -> None:
        view = _vista(qtbot, _snap(hora=time(19, 30)))
        _editor(view)._chips["manana"].click()
        assert _editor(view)._fecha == date(2026, 8, 7)
        assert _editor(view)._resumen.text() == (
            "Quedaría para mañana a las 7:30 de la noche."
        )
        assert _editor(view)._chips["manana"].isChecked() is True

    def test_el_chip_de_hoy_se_deshabilita_si_ya_no_queda_dia(
        self, qtbot
    ) -> None:
        view = _vista(qtbot, _snap(contexto=_contexto(hora=time(23, 59))))
        chips = _editor(view)._chips
        assert chips["hoy"].isEnabled() is False
        assert chips["hoy"].toolTip() == _editor(view).SIN_HORA_HOY
        assert chips["manana"].isEnabled() is True


class TestDegradacionSinContexto:
    def test_los_atajos_se_deshabilitan(self, qtbot) -> None:
        view = _vista(qtbot, _snap(contexto=None))
        editor = _editor(view)
        for chip in editor._chips.values():
            assert chip.isEnabled() is False
            assert chip.toolTip() == editor.SIN_CONTEXTO

    def test_sin_contexto_ni_fecha_no_se_ofrece_calendario(self, qtbot) -> None:
        view = _vista(qtbot, _snap(contexto=None))
        assert _boton(view, "Elegir otra fecha").isEnabled() is False

    def test_con_fecha_elegida_el_calendario_sigue_disponible(
        self, qtbot
    ) -> None:
        view = _vista(qtbot, _snap(contexto=None, fecha=date(2026, 8, 13)))
        _boton(view, "Elegir otra fecha").click()
        calendario = view.findChildren(CalendarioMensual)[0]
        # Sin «hoy» NADA se marca como pasado (§A7).
        assert all(b.isEnabled() for b in calendario._botones.values())

    def test_el_resumen_no_afirma_proximidad(self, qtbot) -> None:
        view = _vista(qtbot, _snap(contexto=None, fecha=HOY, hora=time(19, 30)))
        assert _editor(view)._resumen.text() == (
            "Quedaría para el jueves 6 de agosto a las 7:30 de la noche."
        )

    def test_al_vencer_el_contexto_las_ayudas_se_vuelven_neutras(
        self, qtbot
    ) -> None:
        view = _vista(qtbot, _snap(fecha=HOY, hora=time(19, 30)))
        editor = _editor(view)
        assert editor._resumen.text().startswith("Quedaría para hoy")
        assert editor._chips["hoy"].isEnabled() is True
        # Llega un snapshot SIN contexto (refresco fallido): degrada en sitio.
        view.render(_snap(contexto=None, fecha=HOY, hora=time(19, 30)))
        assert _editor(view) is editor          # sin reconstruir
        assert editor._chips["hoy"].isEnabled() is False
        assert editor._resumen.text() == (
            "Quedaría para el jueves 6 de agosto a las 7:30 de la noche."
        )

    def test_cuando_vuelve_el_contexto_los_atajos_reviven(self, qtbot) -> None:
        view = _vista(qtbot, _snap(contexto=None))
        editor = _editor(view)
        assert editor._chips["manana"].isEnabled() is False
        view.render(_snap())
        assert _editor(view) is editor
        assert editor._chips["manana"].isEnabled() is True
        assert _boton(view, "Elegir otra fecha").isEnabled() is True


class TestValoresExactos:
    def test_la_hora_guardada_no_se_redondea(self, qtbot) -> None:
        view = _vista(qtbot, _snap(recurrencia="daily", hora=time(7, 37)))
        rueda = view.findChildren(RuedaHoras)[0]
        assert rueda.valor() == time(7, 37)
        drafts: list = []
        view.preview_requested.connect(drafts.append)
        _boton(view, "Vista previa").click()
        assert drafts[0].hora == time(7, 37)     # intacta, sin tocar nada

    def test_cambiar_de_recurrencia_conserva_la_hora(self, qtbot) -> None:
        view = _vista(qtbot, _snap(recurrencia="daily", hora=time(7, 37)))
        _boton(view, "Cada semana").click()
        assert view.findChildren(RuedaHoras)[0].valor() == time(7, 37)
        drafts: list = []
        view.preview_requested.connect(drafts.append)
        _boton(view, "Vista previa").click()
        assert drafts[0].hora == time(7, 37)

    def test_sin_hora_el_borrador_no_inventa_ninguna(self, qtbot) -> None:
        view = _vista(qtbot, _snap(recurrencia="daily"))
        drafts: list = []
        view.preview_requested.connect(drafts.append)
        _boton(view, "Vista previa").click()
        # El dominio dirá NEEDS_TIME; la vista no rellena con 00:00.
        assert drafts[0].hora is None

    def test_intervalo_exacto_preservado(self, qtbot) -> None:
        view = _vista(qtbot, _snap(recurrencia="interval", intervalo=37))
        assert view.findChildren(RuedaIntervalo)[0].valor() == 37
        drafts: list = []
        view.preview_requested.connect(drafts.append)
        _boton(view, "Vista previa").click()
        assert drafts[0].intervalo_min == 37

    def test_dia_del_mes_con_aviso_condicionado(self, qtbot) -> None:
        view = _vista(qtbot, _snap(recurrencia="monthly", dia_mes=15))
        rueda = view.findChildren(RuedaDiaMes)[0]
        # Rueda horizontal: siete a la vista, los 31 alcanzables navegando.
        assert len(rueda._botones) == 7
        assert AVISO_DIA_AJUSTABLE not in _textos(view)
        rueda.establecer(28)
        rueda._botones[31].click()
        assert AVISO_DIA_AJUSTABLE in _textos(view)
        drafts: list = []
        view.preview_requested.connect(drafts.append)
        _boton(view, "Vista previa").click()
        assert drafts[0].dia_mes == 31

    def test_desaparece_la_frase_de_ejecucion_del_borrador(self, qtbot) -> None:
        view = _vista(qtbot, _snap(recurrencia="monthly", dia_mes=31))
        texto = _textos(view)
        assert "te avisaré el último día" not in texto
        assert AVISO_DIA_AJUSTABLE in texto


class TestZonaHoraria:
    def test_viene_del_contexto(self, qtbot) -> None:
        view = _vista(qtbot, _snap(zona="Europe/Madrid"))
        texto = _textos(view)
        assert "Europe/Madrid" in texto
        assert "America/Mexico_City" not in texto
        # Sin coletilla administrativa: nada sugiere que se pueda editar.
        assert "solo lectura" not in texto

    def test_sin_zona_no_se_inventa(self, qtbot) -> None:
        view = _vista(qtbot, _snap(zona="", contexto=None))
        assert _editor(view)._zona_label.isVisibleTo(_editor(view)) is False
        assert _editor(view)._zona_label.text() == ""


class TestReutilizacionDelFormulario:
    def test_un_render_nuevo_no_reconstruye_el_editor(self, qtbot) -> None:
        view = _vista(qtbot)
        editor = _editor(view)
        editor._content.setText("Gimnasio a las siete")
        view.render(_snap(contexto=_contexto(hora=time(7, 38))))
        assert _editor(view) is editor
        assert editor._content.text() == "Gimnasio a las siete"

    def test_el_refresco_no_toca_el_foco(self, qtbot) -> None:
        view = _vista(qtbot)
        editor = _editor(view)
        editor._content.setFocus()
        assert view.focusWidget() is editor._content
        view.render(_snap(contexto=_contexto(hora=time(7, 38))))
        assert view.focusWidget() is editor._content

    def test_el_refresco_no_pliega_el_calendario_abierto(self, qtbot) -> None:
        view = _vista(qtbot)
        _boton(view, "Elegir otra fecha").click()
        editor = _editor(view)
        editor._content.setFocus()
        view.render(_snap(contexto=_contexto(dia=date(2026, 8, 7))))
        _procesar()
        calendarios = view.findChildren(CalendarioMensual)
        assert len(calendarios) == 1
        # Y el nuevo «hoy» sí repinta los pasados, sin robar el foco.
        assert calendarios[0]._botones[HOY].isEnabled() is False
        assert view.focusWidget() is editor._content

    def test_un_aviso_nuevo_aparece_sin_perder_lo_escrito(self, qtbot) -> None:
        view = _vista(qtbot)
        editor = _editor(view)
        editor._content.setText("Gimnasio")
        view.render(_snap(aviso="Falta un dato; ajústalo."))
        assert _editor(view) is editor
        assert "Falta un dato; ajústalo." in _textos(view)
        assert editor._content.text() == "Gimnasio"

    def test_ocupado_deshabilita_y_luego_devuelve_el_control(self, qtbot) -> None:
        view = _vista(qtbot)
        editor = _editor(view)
        view.render(_snap(ocupado=True))
        assert editor.isEnabled() is False
        view.render(_snap(ocupado=False))
        assert editor.isEnabled() is True

    def test_la_confirmacion_retira_el_editor(self, qtbot) -> None:
        view = _vista(qtbot)
        editor = _editor(view)
        view.render(_snap(confirmacion=ReminderPreviewView(
            operacion="crear", lineas=("Operación: Crear recordatorio",),
        )))
        assert view._editor_widget is None
        view.render(_snap())
        assert _editor(view) is not editor   # se reconstruye del borrador

    def test_la_purga_suelta_el_editor_y_borra_los_toggles(self, qtbot) -> None:
        view = _vista(qtbot, _snap(recurrencia="monthly", dia_mes=31))
        assert "31" in _textos(view)
        view.purge()
        assert view._editor_widget is None
        toggles = [
            b for b in view.findChildren(QPushButton)
            if b.objectName() == "recToggle"
        ]
        assert toggles and all(b.text() == "" for b in toggles)


class TestSinRestosEnPantalla:
    def test_los_campos_viejos_se_desligan_al_reconstruir(self, qtbot) -> None:
        # Sacarlos del layout no basta: un hijo huérfano se sigue pintando
        # encima con su geometría vieja hasta que se curse `deleteLater`.
        view = _vista(qtbot)
        editor = _editor(view)
        chips = list(editor._chips.values())
        assert chips
        _boton(view, "Cada día").click()
        # Ninguno se pinta ya, y su contenedor quedó fuera del árbol visible.
        assert all(not c.isVisible() for c in chips)
        assert all(not editor._fields.isAncestorOf(c) for c in chips)

    def test_el_calendario_desplegado_no_deja_restos(self, qtbot) -> None:
        view = _vista(qtbot)
        editor = _editor(view)
        chips = list(editor._chips.values())
        _boton(view, "Elegir otra fecha").click()
        assert all(not editor._fields.isAncestorOf(c) for c in chips)
        calendario = view.findChildren(CalendarioMensual)[0]
        rueda = view.findChildren(RuedaHoras)[0]
        for boton in editor._fields.findChildren(QPushButton):
            # Todo lo que sigue vivo pertenece a los campos ACTUALES.
            assert (
                calendario.isAncestorOf(boton)
                or rueda.isAncestorOf(boton)
                or boton is editor._boton_calendario
            )


class TestResumenVivo:
    def test_cambia_al_elegir_la_hora(self, qtbot) -> None:
        view = _vista(qtbot, _snap(fecha=date(2026, 8, 13)))
        editor = _editor(view)
        assert editor._resumen.text() == "Falta la hora."
        view.findChildren(RuedaHoras)[0]._franjas["noche"].click()
        assert editor._resumen.text() == (
            "Quedaría para el jueves 13 de agosto a las 8:00 de la noche."
        )

    def test_nunca_promete_ejecucion(self, qtbot) -> None:
        view = _vista(qtbot, _snap(fecha=HOY, hora=time(19, 30)))
        texto = _textos(view)
        assert "Te aviso" not in texto and "avisaré" not in texto


class TestNoventaPorSeiscientos:
    @pytest.mark.parametrize(
        "recurrencia", ["once", "daily", "weekly", "monthly", "interval"]
    )
    def test_el_editor_cabe_en_la_columna(self, qtbot, recurrencia: str) -> None:
        view = _vista(qtbot, _snap(recurrencia=recurrencia, dia_mes=15))
        view.resize(900, 600)
        # Columna útil a 900: 900 − 48 − 48 de márgenes.
        assert _editor(view).sizeHint().width() <= 804

    def test_con_el_calendario_abierto_tambien_cabe(self, qtbot) -> None:
        view = _vista(qtbot)
        view.resize(900, 600)
        _boton(view, "Elegir otra fecha").click()
        assert _editor(view).sizeHint().width() <= 804
