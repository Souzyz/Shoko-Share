"""C9.5 — Vista Qt de Estado (Brasa 2.1 «Serenidad»): estructura, copy
visible, banner único, disclosure con cifras SOLO dentro, purga verificable,
accesibilidad y una sola acción."""

from __future__ import annotations

import pytest

pytest.importorskip("PySide6")

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtWidgets import QApplication, QLabel, QPushButton  # noqa: E402

from asuna.interfaces.desktop.controllers.status import (  # noqa: E402
    PIE_ACTUALIZADO,
    RESUMEN_CALMA,
    StatusSnapshot,
    snapshot_de,
)
from asuna.interfaces.desktop.status_binder import StatusBinder  # noqa: E402
from asuna.interfaces.desktop.views.status import StatusView  # noqa: E402
from asuna.interfaces.presentation.dtos import (  # noqa: E402
    BudgetDTO,
    ProviderStatusDTO,
    StatusDTO,
)
from asuna.interfaces.presentation.runtime import (  # noqa: E402
    AvisosEstado,
    StatusCompleteness,
    VigilanciaEstado,
)


def dto(
    disponibilidad: str = "disponible",
    vigilancia: VigilanciaEstado = VigilanciaEstado.ACTIVA,
    avisos: AvisosEstado = AvisosEstado.PREPARADOS,
    gasto: str = "permitido",
) -> StatusDTO:
    return StatusDTO(
        proveedor=ProviderStatusDTO(
            proveedor="nube", disponibilidad=disponibilidad
        ),
        presupuesto=BudgetDTO(
            estado=gasto, dia="2026-07-22", mes="2026-07",
            gastado_dia_mxn="4.2", limite_dia_mxn="30",
            gastado_mes_mxn="58.7", limite_mes_mxn="300",
        ),
        cifrado_protegido=True, runtime_local="no_disponible",
        vigilancia=vigilancia, avisos=avisos,
        completitud=StatusCompleteness.COMPLETO,
        zona_horaria="America/Mexico_City",
        consultado_iso="2026-07-22T18:00:00+00:00",
    )


def _texts(view) -> str:  # noqa: ANN001
    return " | ".join(
        lbl.text() for lbl in view.findChildren(QLabel) if lbl.text()
    )


def _buttons(view) -> list[QPushButton]:  # noqa: ANN001
    return view.findChildren(QPushButton)


class TestRenderBasico:
    def test_calma_estructura_completa(self, qtbot) -> None:
        view = StatusView()
        qtbot.addWidget(view)
        view.render(snapshot_de(dto()))
        blob = _texts(view)
        assert "Estado" in blob
        assert RESUMEN_CALMA in blob
        for titulo in (
            "CONVERSACIÓN", "RECORDATORIOS Y AVISOS", "MEMORIA",
            "CUIDADO DEL GASTO",
        ):
            assert titulo in blob
        assert "Converso contigo a través de la nube." in blob
        assert PIE_ACTUALIZADO in blob
        # Un solo botón de acción + el disclosure: NADA más.
        textos = [b.text() for b in _buttons(view)]
        assert textos.count("Actualizar estado") == 1
        assert "▸ Detalles técnicos" in textos
        assert len(textos) == 2

    def test_banner_unico(self, qtbot) -> None:
        from PySide6.QtWidgets import QFrame

        view = StatusView()
        qtbot.addWidget(view)
        view.render(snapshot_de(dto(
            vigilancia=VigilanciaEstado.DETENIDA, gasto="bloqueado",
        )))
        banners = [
            f for f in view.findChildren(QFrame)
            if f.objectName() == "banner"
        ]
        assert len(banners) == 1
        assert "La vigilancia de recordatorios está detenida." in _texts(view)

    def test_punto_ambar_solo_donde_corresponde(self, qtbot) -> None:
        view = StatusView()
        qtbot.addWidget(view)
        view.render(snapshot_de(dto(gasto="advertencia")))
        # Los puntos son persistentes: cuenta SOLO los visibles.
        dots = [
            lbl for lbl in view.findChildren(QLabel)
            if lbl.width() == 8 and "D9A441" in lbl.styleSheet()
            and not lbl.isHidden()
        ]
        assert len(dots) == 1  # SOLO la tarjeta de gasto

    def test_cargando_esqueleto_sin_datos(self, qtbot) -> None:
        view = StatusView()
        qtbot.addWidget(view)
        view.render(StatusSnapshot(contexto="Un momento…", cargando=True))
        blob = _texts(view)
        assert "Un momento…" in blob
        assert "CONVERSACIÓN" in blob      # títulos serenos, sin datos
        assert "4.20" not in blob
        boton = next(
            b for b in _buttons(view) if b.text() == "Actualizar estado"
        )
        assert boton.isEnabled()

    def test_actualizando_atenua_y_deshabilita_de_verdad(self, qtbot) -> None:
        base = snapshot_de(dto())
        view = StatusView()
        qtbot.addWidget(view)
        recibidos: list[bool] = []
        view.actualizar_requested.connect(lambda: recibidos.append(True))
        view.render(StatusSnapshot(
            contexto=base.contexto, tarjetas=base.tarjetas,
            detalles=base.detalles, pie=base.pie, actualizando=True,
        ))
        boton = next(
            b for b in _buttons(view) if b.text() == "Actualizando…"
        )
        # Deshabilitado REAL: Qt y los lectores lo perciben no disponible.
        assert boton.isEnabled() is False
        # Clic, Enter y Espacio durante el transitorio: cero emisiones.
        boton.click()
        qtbot.keyClick(boton, Qt.Key.Key_Space)
        qtbot.keyClick(boton, Qt.Key.Key_Return)
        assert recibidos == []
        # Tarjetas atenuadas por opacidad (sin tocar enabled/foco).
        assert view._tarjetas_holder.graphicsEffect() is not None
        # Al terminar: «Actualizar estado», habilitado, y UNA activación
        # produce exactamente una señal.
        view.render(snapshot_de(dto()))
        assert boton.text() == "Actualizar estado"
        assert boton.isEnabled() is True
        assert view._tarjetas_holder.graphicsEffect() is None
        boton.click()
        assert recibidos == [True]


class TestDisclosure:
    def test_cerrado_por_defecto_sin_cifras(self, qtbot) -> None:
        view = StatusView()
        qtbot.addWidget(view)
        view.render(snapshot_de(dto()))
        blob = _texts(view)
        assert "$4.20 de $30.00 MXN" not in blob
        assert "America/Mexico_City" not in blob

    def test_abierto_cinco_lineas_exactas(self, qtbot) -> None:
        view = StatusView()
        qtbot.addWidget(view)
        view.render(snapshot_de(dto()))
        toggle = next(
            b for b in _buttons(view) if "Detalles técnicos" in b.text()
        )
        toggle.click()
        blob = _texts(view)
        assert "▾ Detalles técnicos" in blob or any(
            b.text() == "▾ Detalles técnicos" for b in _buttons(view)
        )
        for esperado in (
            "Conversación", "Nube · última señal disponible",
            "Gasto de hoy", "$4.20 de $30.00 MXN",
            "Gasto del mes", "$58.70 de $300.00 MXN",
            "Zona horaria", "America/Mexico_City",
            "Actualizado", "hace un momento",
        ):
            assert esperado in blob
        assert "%" not in blob
        # Sin línea de runtime local (decisión 5).
        assert "runtime" not in blob.lower()
        assert "no_disponible" not in blob

    def test_estado_sobrevive_re_render(self, qtbot) -> None:
        view = StatusView()
        qtbot.addWidget(view)
        view.render(snapshot_de(dto()))
        next(
            b for b in _buttons(view) if "Detalles técnicos" in b.text()
        ).click()
        view.render(snapshot_de(dto()))  # re-render (evento/refresh)
        assert "$4.20 de $30.00 MXN" in _texts(view)  # sigue abierto

    def test_re_render_sin_marcos_fantasma(self, qtbot) -> None:
        """El re-render del toggle desancla los widgets viejos DE INMEDIATO:
        jamás quedan tarjetas duplicadas pintadas mientras el deleteLater
        diferido espera al loop (defecto visible en el pipeline de capturas)."""
        from PySide6.QtWidgets import QFrame

        view = StatusView()
        qtbot.addWidget(view)
        view.render(snapshot_de(dto()))
        next(
            b for b in _buttons(view) if "Detalles técnicos" in b.text()
        ).click()  # re-render SIN procesar deferred deletes
        cards = [
            f for f in view.findChildren(QFrame)
            if f.objectName() == "card"
        ]
        assert len(cards) == 4  # solo las nuevas; cero fantasmas

    def test_teclado_espacio_alterna(self, qtbot) -> None:
        view = StatusView()
        qtbot.addWidget(view)
        view.show()
        view.render(snapshot_de(dto()))
        toggle = next(
            b for b in _buttons(view) if "Detalles técnicos" in b.text()
        )
        toggle.setFocus()
        qtbot.keyClick(toggle, Qt.Key.Key_Space)
        assert "$4.20 de $30.00 MXN" in _texts(view)


class TestPurga:
    def test_purge_borra_cifras_y_accesibles(self, qtbot) -> None:
        view = StatusView()
        qtbot.addWidget(view)
        view.render(snapshot_de(dto()))
        next(
            b for b in _buttons(view) if "Detalles técnicos" in b.text()
        ).click()
        assert "$4.20 de $30.00 MXN" in _texts(view)
        view.purge()
        QApplication.processEvents()
        blob = _texts(view)
        assert "4.20" not in blob and "58.70" not in blob
        for w in view.findChildren(QLabel):
            assert w.accessibleName() == ""
            assert w.accessibleDescription() == ""


class TestAccesibilidad:
    def test_tarjetas_focusables_con_nombres_humanos(self, qtbot) -> None:
        from PySide6.QtWidgets import QFrame

        view = StatusView()
        qtbot.addWidget(view)
        view.render(snapshot_de(dto()))
        cards = [
            f for f in view.findChildren(QFrame)
            if f.objectName() == "estadoCardFocus"
        ]
        assert len(cards) == 4
        nombres = [c.accessibleName() for c in cards]
        assert nombres == [
            "Conversación", "Recordatorios y avisos", "Memoria",
            "Cuidado del gasto",
        ]
        for c in cards:
            assert c.focusPolicy() != Qt.FocusPolicy.NoFocus
            assert c.accessibleDescription()  # frase + metas visibles
            assert "Disponible ahora" not in c.accessibleDescription()

    def test_objetivos_minimos_y_sin_scroll_horizontal(self, qtbot) -> None:
        view = StatusView()
        qtbot.addWidget(view)
        view.resize(900, 600)
        view.render(snapshot_de(dto()))
        for b in _buttons(view):
            assert b.minimumHeight() >= 32
        assert (
            view._scroll.horizontalScrollBarPolicy()
            is Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )

    def test_qss_estado_aditivo(self) -> None:
        from asuna.interfaces.desktop.theme import build_qss

        qss = build_qss()
        assert "QFrame#estadoCardFocus:focus" in qss
        # Los selectores previos siguen intactos.
        assert "QFrame#memoryRow:focus" in qss
        assert "QFrame#reminderRow:focus" in qss


class TestBinder:
    def test_intencion_unica_y_aislamiento(self, qtbot) -> None:
        view = StatusView()
        qtbot.addWidget(view)

        class Ctrl:
            def __init__(self) -> None:
                self.refreshes = 0

            def refresh(self) -> None:
                self.refreshes += 1

        ctrl = Ctrl()
        binder = StatusBinder(view)
        binder.attach(ctrl)
        binder.render(snapshot_de(dto()))
        next(
            b for b in _buttons(view) if b.text() == "Actualizar estado"
        ).click()
        assert ctrl.refreshes == 1
        # Aislamiento: una vista rota jamás rompe al controlador.
        class Rota:
            def render(self, s) -> None:  # noqa: ANN001
                raise RuntimeError("render roto")

            def purge(self) -> None:
                raise RuntimeError("purge roto")

        roto = StatusBinder(Rota())
        roto.render(snapshot_de(dto()))  # no revienta
        roto.purge()                     # no revienta


class TestEstadoScenes:
    """C9.7: pipeline de capturas — 11 escenas exactas, ficción segura y
    conteos nuevos; las escenas previas intactas."""

    def test_nombres_exactos_y_conteos(self) -> None:
        from asuna.interfaces.desktop import screenshots

        assert screenshots.ESTADO_SCENES == (
            "estado_todo_bien",
            "estado_local",
            "estado_sin_conexion",
            "estado_vigilancia_detenida",
            "estado_aviso_no_aceptado",
            "estado_avisos_sin_senal",
            "estado_gasto_cerca",
            "estado_gasto_bloqueado",
            "estado_parcial",
            "estado_cargando",
            "estado_detalles",
        )
        for nombre in screenshots.ESTADO_SCENES:
            assert nombre in screenshots.SCENES
        assert len(screenshots.SCENES) == 52

    def test_escenas_renderizan_via_pipeline(self, qtbot) -> None:
        from asuna.interfaces.desktop import screenshots
        from asuna.interfaces.desktop.main_window import MainWindow

        for scene in screenshots.ESTADO_SCENES:
            window = MainWindow()
            qtbot.addWidget(window)
            screenshots._apply(scene, window)  # ninguna escena revienta
            assert window.current_area() == "estado"

    def test_detalles_abierto_en_su_escena(self, qtbot) -> None:
        from asuna.interfaces.desktop import screenshots
        from asuna.interfaces.desktop.main_window import MainWindow

        window = MainWindow()
        qtbot.addWidget(window)
        screenshots._apply("estado_detalles", window)
        assert "$4.20 de $30.00 MXN" in _texts(window.estado)
        # Y en las demás escenas el plegable arranca CERRADO.
        w2 = MainWindow()
        qtbot.addWidget(w2)
        screenshots._apply("estado_todo_bien", w2)
        assert "$4.20 de $30.00 MXN" not in _texts(w2.estado)

    def test_datos_exclusivamente_ficticios(self) -> None:
        from asuna.interfaces.desktop import fake_facade

        snaps = [
            fake_facade.estado_todo_bien(), fake_facade.estado_local(),
            fake_facade.estado_sin_conexion(),
            fake_facade.estado_vigilancia_detenida(),
            fake_facade.estado_aviso_no_aceptado(),
            fake_facade.estado_avisos_sin_senal(),
            fake_facade.estado_gasto_cerca(),
            fake_facade.estado_gasto_bloqueado(),
            fake_facade.estado_parcial(), fake_facade.estado_cargando(),
            fake_facade.estado_detalles(),
        ]
        for snap in snaps:
            textos = [snap.contexto, snap.banner or ""]
            for t in snap.tarjetas:
                textos.append(t.frase)
                textos.extend(t.metas)
            if snap.detalles is not None:
                textos.extend((
                    snap.detalles.conversacion, snap.detalles.zona,
                    snap.detalles.gasto_dia, snap.detalles.gasto_mes,
                ))
            blob = " ".join(textos).lower()
            for prohibido in (
                "@", "http", "c:\\", "/home/", "sk-", "api", "token",
                "contraseña", "clave maestra",
            ):
                assert prohibido not in blob
            # Jamás presente sobre disponibilidad ni entrega.
            assert "disponible ahora" not in blob
            assert "avisos de windows están activos" not in blob

    def test_gasto_cerca_y_bloqueado_cifras_utileria(self) -> None:
        from asuna.interfaces.desktop import fake_facade

        cerca = fake_facade.estado_gasto_cerca()
        assert cerca.detalles.gasto_dia == "$27.80 de $30.00 MXN"
        bloqueado = fake_facade.estado_gasto_bloqueado()
        assert bloqueado.detalles.gasto_dia == "$30.00 de $30.00 MXN"
        assert bloqueado.banner is not None


class TestWidgetsPersistentes:
    """Microcommit 1 de auditoría C9: estructura construida UNA vez; render
    solo actualiza datos; el foco del teclado jamás se pierde."""

    def test_tarjetas_conservan_identidad_entre_renders(self, qtbot) -> None:
        view = StatusView()
        qtbot.addWidget(view)
        view.render(snapshot_de(dto()))
        antes = [c.outer for c in view._cards]
        view.render(snapshot_de(dto(gasto="advertencia")))
        view.render(StatusSnapshot(contexto="Un momento…", cargando=True))
        view.render(snapshot_de(dto()))
        despues = [c.outer for c in view._cards]
        assert all(a is b for a, b in zip(antes, despues))
        boton_antes = view._boton
        toggle_antes = view._toggle
        view.render(snapshot_de(dto()))
        assert view._boton is boton_antes and view._toggle is toggle_antes

    def _transitorio(self, base):  # noqa: ANN001, ANN202
        return StatusSnapshot(
            contexto=base.contexto, tarjetas=base.tarjetas,
            detalles=base.detalles, pie=base.pie, actualizando=True,
        )

    def test_boton_recupera_foco_via_ancla(self, qtbot) -> None:
        from PySide6.QtWidgets import QApplication

        view = StatusView()
        qtbot.addWidget(view)
        view.show()
        base = snapshot_de(dto())
        view.render(base)
        view._boton.setFocus()
        QApplication.processEvents()
        assert view._boton.hasFocus()
        # Transitorio: deshabilitado REAL y el foco pasa EXPLÍCITAMENTE al
        # ancla estable (el título «Estado»).
        view.render(self._transitorio(base))
        QApplication.processEvents()
        assert view._boton.isEnabled() is False
        assert view._titulo.hasFocus()
        # Termina SIN intervención del usuario: el foco regresa al botón.
        view.render(snapshot_de(dto()))
        QApplication.processEvents()
        assert view._boton.isEnabled() is True
        assert view._boton.hasFocus()
        assert view._ancla_foco is None  # intención y ancla limpias

    def test_max_elige_tarjeta_durante_transitorio(self, qtbot) -> None:
        from PySide6.QtWidgets import QApplication

        view = StatusView()
        qtbot.addWidget(view)
        view.show()
        base = snapshot_de(dto())
        view.render(base)
        view._boton.setFocus()
        QApplication.processEvents()
        view.render(self._transitorio(base))
        QApplication.processEvents()
        # el usuario mueve el foco a una TARJETA durante la actualización.
        objetivo = view._cards[2].outer
        objetivo.setFocus()
        QApplication.processEvents()
        view.render(snapshot_de(dto()))
        QApplication.processEvents()
        assert objetivo.hasFocus()          # la elección del usuario permanece
        assert not view._boton.hasFocus()   # la restauración se canceló
        assert view._ancla_foco is None

    def test_max_elige_toggle_durante_transitorio(self, qtbot) -> None:
        from PySide6.QtWidgets import QApplication

        view = StatusView()
        qtbot.addWidget(view)
        view.show()
        base = snapshot_de(dto())
        view.render(base)
        view._boton.setFocus()
        QApplication.processEvents()
        view.render(self._transitorio(base))
        QApplication.processEvents()
        view._toggle.setFocus()
        QApplication.processEvents()
        view.render(snapshot_de(dto()))
        QApplication.processEvents()
        assert view._toggle.hasFocus()
        assert not view._boton.hasFocus()

    def test_ventana_sin_foco_no_fuerza(self, qtbot) -> None:
        from PySide6.QtWidgets import QApplication

        view = StatusView()
        qtbot.addWidget(view)
        view.show()
        base = snapshot_de(dto())
        view.render(base)
        view._boton.setFocus()
        QApplication.processEvents()
        view.render(self._transitorio(base))
        QApplication.processEvents()
        # La ventana pierde el foco (focusWidget() is None).
        view._titulo.clearFocus()
        QApplication.processEvents()
        assert QApplication.focusWidget() is None
        view.render(snapshot_de(dto()))
        QApplication.processEvents()
        assert not view._boton.hasFocus()   # jamás forzar foco al volver
        assert view._ancla_foco is None

    def test_purge_durante_actualizacion_no_restaura(self, qtbot) -> None:
        from PySide6.QtWidgets import QApplication

        view = StatusView()
        qtbot.addWidget(view)
        view.show()
        base = snapshot_de(dto())
        view.render(base)
        view._boton.setFocus()
        QApplication.processEvents()
        view.render(self._transitorio(base))
        QApplication.processEvents()
        view.purge()                        # ocultar durante la actualización
        assert view._foco_boton_pendiente is False
        assert view._ancla_foco is None
        view.render(snapshot_de(dto()))     # una visita posterior
        QApplication.processEvents()
        assert not view._boton.hasFocus()   # nunca restaura tras la purga

    def test_foco_ajeno_no_se_roba(self, qtbot) -> None:
        from PySide6.QtWidgets import QApplication

        view = StatusView()
        qtbot.addWidget(view)
        view.show()
        base = snapshot_de(dto())
        view.render(base)
        view._toggle.setFocus()          # el foco vive en OTRO componente
        QApplication.processEvents()
        view.render(StatusSnapshot(
            contexto=base.contexto, tarjetas=base.tarjetas,
            detalles=base.detalles, pie=base.pie, actualizando=True,
        ))
        QApplication.processEvents()
        view.render(snapshot_de(dto()))
        QApplication.processEvents()
        assert view._toggle.hasFocus()   # intacto: jamás se roba
        assert not view._boton.hasFocus()

    def test_toggle_conserva_foco_al_activar(self, qtbot) -> None:
        from PySide6.QtWidgets import QApplication

        view = StatusView()
        qtbot.addWidget(view)
        view.show()
        view.render(snapshot_de(dto()))
        view._toggle.setFocus()
        QApplication.processEvents()
        qtbot.keyClick(view._toggle, Qt.Key.Key_Space)
        QApplication.processEvents()
        assert view._toggle.hasFocus()          # el botón enfocado NO se destruyó
        assert "$4.20 de $30.00 MXN" in _texts(view)
        qtbot.keyClick(view._toggle, Qt.Key.Key_Space)
        QApplication.processEvents()
        assert view._toggle.hasFocus()

    def test_recarga_reactiva_conserva_tarjeta_enfocada(self, qtbot) -> None:
        from PySide6.QtWidgets import QApplication

        view = StatusView()
        qtbot.addWidget(view)
        view.show()
        view.render(snapshot_de(dto()))
        objetivo = view._cards[1].outer
        objetivo.setFocus()
        QApplication.processEvents()
        assert objetivo.hasFocus()
        # Recarga reactiva (evento): mismos widgets, foco intacto.
        view.render(snapshot_de(dto(vigilancia=VigilanciaEstado.DETENIDA)))
        QApplication.processEvents()
        assert objetivo.hasFocus()
        assert view._cards[1].outer is objetivo

    def test_banner_desaparecido_sin_residuos(self, qtbot) -> None:
        view = StatusView()
        qtbot.addWidget(view)
        view.render(snapshot_de(dto(vigilancia=VigilanciaEstado.DETENIDA)))
        assert not view._banner.isHidden()
        assert view._banner_text.text()
        view.render(snapshot_de(dto()))
        assert view._banner.isHidden()
        assert view._banner_text.text() == ""       # sin texto residual
        assert view._banner.accessibleName() == ""  # sin accesible residual

    def test_purge_borra_las_cinco_lineas_tecnicas(self, qtbot) -> None:
        view = StatusView()
        qtbot.addWidget(view)
        view.render(snapshot_de(dto()))
        view._toggle_detalles()
        assert any(v.text() for v in view._tec_valores)
        view.purge()
        assert all(v.text() == "" for v in view._tec_valores)
        blob = _texts(view)
        assert "4.20" not in blob and "58.70" not in blob
        assert "America/Mexico_City" not in blob
        # La estructura y la copy fija segura permanecen.
        assert view._titulo.text() == "Estado"
        assert len(view._cards) == 4

    def test_orden_de_tabulacion_intacto(self, qtbot) -> None:
        view = StatusView()
        qtbot.addWidget(view)
        view.render(snapshot_de(dto(vigilancia=VigilanciaEstado.DETENIDA)))
        conocidos = [
            view._titulo, view._banner,
            *[c.outer for c in view._cards], view._boton, view._toggle,
        ]
        orden = []
        w = view._titulo
        for _ in range(200):
            if w in conocidos and w not in orden:
                orden.append(w)
            w = w.nextInFocusChain()
            if w is view._titulo or len(orden) == len(conocidos):
                break
        assert orden == conocidos  # título→banner→tarjetas→botón→toggle

    def test_cero_fantasmas_tras_muchos_renders(self, qtbot) -> None:
        from PySide6.QtWidgets import QFrame

        view = StatusView()
        qtbot.addWidget(view)
        for i in range(20):
            view.render(snapshot_de(dto(
                gasto="advertencia" if i % 2 else "permitido",
                vigilancia=(
                    VigilanciaEstado.DETENIDA if i % 3 == 0
                    else VigilanciaEstado.ACTIVA
                ),
            )))
            if i % 4 == 0:
                view._toggle_detalles()
            if i % 5 == 0:
                view.render(
                    StatusSnapshot(contexto="Un momento…", cargando=True)
                )
        cards = [
            f for f in view.findChildren(QFrame) if f.objectName() == "card"
        ]
        banners = [
            f for f in view.findChildren(QFrame) if f.objectName() == "banner"
        ]
        assert len(cards) == 4
        assert len(banners) == 1
        assert len(_buttons(view)) == 2
        assert len(view._tec_valores) == 5
