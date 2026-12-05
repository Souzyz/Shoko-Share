"""UI-4-B · detalle, editor y confirmaciones de Memoria en la dirección A.

Lo que estas pruebas fijan es de dos clases y no se mezclan:

- UNA regresión de conducta: un render que solo cambia un estado del editor
  (`expira_pronto`, `aviso`, `ocupado`) reconstruía el widget y perdía
  selección, cursor y foco. El texto sobrevivía por el borrador vivo; lo
  demás no. Falla sobre la base.
- ACEPTACIONES nuevas de decisiones visuales: medida de lectura, aviso de
  ocultación perceptible, acciones del detalle separadas, editor
  proporcionado, tarjeta de olvido reconocible. No eran defectos.

Y los contratos que no pueden moverse se comprueban por sus rutas reales:
rótulos, señales, MIME vacío del editor, purga sincrónica.
"""

from __future__ import annotations

from dataclasses import replace

import pytest

pytest.importorskip("PySide6")

from PySide6.QtCore import QEvent, Qt  # noqa: E402
from PySide6.QtGui import QColor, QImage, QPalette, QTextCursor  # noqa: E402
from PySide6.QtWidgets import (  # noqa: E402
    QApplication,
    QFrame,
    QLabel,
    QPushButton,
    QWidget,
)

from asuna.interfaces.desktop import fake_facade  # noqa: E402
from asuna.interfaces.desktop.main_window import MainWindow  # noqa: E402
from asuna.interfaces.desktop.views.memory import (  # noqa: E402
    MemoryView,
    _MemoryEditor,
)
from asuna.interfaces.desktop.widgets import metricas  # noqa: E402

_COMPACTA, _MEDIA, _AMPLIA = (900, 600), (1366, 768), (1920, 1080)


def _asentar(veces: int = 6) -> None:
    for _ in range(veces):
        QApplication.processEvents()
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def _ventana(qtbot, snapshot, tamano=_MEDIA) -> MainWindow:  # noqa: ANN001
    ventana = MainWindow()
    qtbot.addWidget(ventana)
    ventana.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
    ventana.resize(*tamano)
    ventana.set_provider("local", "disponible")
    ventana.show()
    ventana.show_memory(snapshot)
    _asentar()
    return ventana


def _editor(vista: MemoryView) -> _MemoryEditor:
    editores = vista.findChildren(_MemoryEditor)
    assert len(editores) == 1, len(editores)
    return editores[0]


def _boton(vista: MemoryView, texto: str) -> QPushButton:
    botones = [b for b in vista.findChildren(QPushButton)
               if b.text() == texto and b.isVisibleTo(vista)]
    assert len(botones) == 1, f"{texto}: {len(botones)}"
    return botones[0]


def _marco(vista: MemoryView, nombre: str) -> QFrame:
    marcos = [f for f in vista.findChildren(QFrame)
              if f.objectName() == nombre and f.isVisibleTo(vista)]
    assert len(marcos) == 1, f"{nombre}: {len(marcos)}"
    return marcos[0]


def _pintado(w: QWidget) -> QImage:
    imagen = QImage(w.size(), QImage.Format.Format_ARGB32)
    imagen.fill(0)
    w.render(imagen)
    return imagen


class TestElEditorSobreviveAUnCambioDeEstado:
    """REGRESIÓN. `render()` reconstruía la tarjeta del editor ante cualquier
    snapshot nuevo, también cuando lo único que cambiaba era `expira_pronto`
    (a los 50 s), `aviso` u `ocupado`. El borrador se conservaba por el
    borrador vivo; la selección, el cursor y el foco no. Sobre la base falla:
    `mismo_widget=False`, selección vacía, posición 0."""

    @staticmethod
    def _con_seleccion(qtbot):  # noqa: ANN001, ANN205
        snap = fake_facade.memoria_correccion()
        ventana = _ventana(qtbot, snap)
        vista = ventana.memory
        editor = _editor(vista)
        editor.setFocus()
        cursor = editor.textCursor()
        cursor.setPosition(4)
        cursor.setPosition(11, QTextCursor.MoveMode.KeepAnchor)
        editor.setTextCursor(cursor)
        _asentar()
        return ventana, vista, editor, snap

    @pytest.mark.parametrize("cambio", [
        dict(expira_pronto=True), dict(aviso="Aviso ficticio."), dict(ocupado=True),
    ], ids=["expira_pronto", "aviso", "ocupado"])
    def test_seleccion_cursor_y_foco_se_conservan(self, qtbot, cambio) -> None:  # noqa: ANN001
        ventana, vista, editor, snap = self._con_seleccion(qtbot)
        seleccion = editor.textCursor().selectedText()
        assert seleccion, "la prueba necesita una selección"
        ventana.show_memory(replace(snap, editor=replace(
            snap.editor, contenido=editor.toPlainText(), **cambio)))
        _asentar()
        despues = _editor(vista)
        assert despues is editor, "el editor se reconstruyó"
        assert despues.toPlainText() == editor.toPlainText()
        assert despues.textCursor().selectedText() == seleccion
        assert despues.textCursor().position() == 11
        if not cambio.get("ocupado"):
            assert vista.focusWidget() is despues

    def test_y_el_estado_nuevo_si_se_refleja(self, qtbot) -> None:  # noqa: ANN001
        """Conservar el widget no puede costar el estado: el aviso aparece, el
        ámbar de la expiración se enciende, y ocupado deshabilita TODO."""
        ventana, vista, editor, snap = self._con_seleccion(qtbot)
        ventana.show_memory(replace(snap, editor=replace(
            snap.editor, contenido=editor.toPlainText(),
            aviso="Aviso ficticio.", expira_pronto=True)))
        _asentar()
        textos = [w.text() for w in vista.findChildren(QLabel)]
        assert "Aviso ficticio." in textos
        assert "Se ocultará en unos segundos." in textos
        assert "Se ocultará solo al salir o en un momento." not in textos
        ventana.show_memory(replace(snap, editor=replace(
            snap.editor, contenido=editor.toPlainText(), ocupado=True)))
        _asentar()
        assert _editor(vista) is editor
        for boton in (_boton(vista, "Vista previa"), _boton(vista, "Cancelar")):
            assert not boton.isEnabled()
        assert not editor.isEnabled()

    def test_un_cambio_de_contenido_ajeno_al_borrador_si_reconstruye(self, qtbot) -> None:  # noqa: ANN001
        """CONTROL. Si el controlador manda OTRO contenido —no el eco del
        borrador—, el editor no puede quedarse con el suyo."""
        ventana, vista, editor, snap = self._con_seleccion(qtbot)
        ventana.show_memory(replace(snap, editor=replace(
            snap.editor, contenido="Contenido distinto, de otra fuente.")))
        _asentar()
        despues = _editor(vista)
        assert despues is not editor
        assert despues.toPlainText() == "Contenido distinto, de otra fuente."

    def test_el_mime_sigue_vacio_y_la_purga_sigue_llegando(self, qtbot) -> None:  # noqa: ANN001
        """Contratos que conservar el widget no puede tocar."""
        ventana, vista, editor, snap = self._con_seleccion(qtbot)
        assert editor.createMimeDataFromSelection().text() == ""
        assert not editor.createMimeDataFromSelection().hasText()
        ventana.show_memory(replace(snap, editor=replace(
            snap.editor, contenido=editor.toPlainText(), expira_pronto=True)))
        _asentar()
        assert editor.createMimeDataFromSelection().text() == ""
        vista.purge()
        assert editor.toPlainText() == ""
        assert editor.textCursor().selectedText() == ""
        assert not editor.document().isUndoAvailable()


class TestContinuidadDelEditorAlRetomar:
    """Regresiones del candidato dae41ab, no del diseño de UI-4-A."""

    @pytest.mark.parametrize("cambio", [
        {"expira_pronto": True}, {"aviso": "Aviso ficticio."},
    ])
    def test_un_aviso_no_roba_el_foco_de_cancelar(self, qtbot, cambio):
        ventana, vista, editor, snap = (
            TestElEditorSobreviveAUnCambioDeEstado._con_seleccion(qtbot))
        cancelar = _boton(vista, "Cancelar")
        cancelar.setFocus()
        _asentar()
        assert vista.focusWidget() is cancelar
        ventana.show_memory(replace(snap, editor=replace(snap.editor, **cambio)))
        _asentar()
        assert _editor(vista) is editor
        assert vista.focusWidget() is cancelar
        assert editor.textCursor().selectedText()

    @pytest.mark.parametrize("salida", ["retirar_aviso", "purga"])
    def test_el_aviso_no_sobrevive_en_propiedades_dinamicas(self, qtbot, salida):
        marca = "AVISO_FICTICIO_RELEVO_PIXEL"
        snap = fake_facade.memoria_correccion()
        snap = replace(snap, editor=replace(snap.editor, aviso=marca))
        ventana = _ventana(qtbot, snap)
        vista = ventana.memory
        banner = vista._editor_en_sitio["banner"]
        assert marca in [w.text() for w in banner.findChildren(QLabel)]
        if salida == "purga":
            vista.purge()
        else:
            ventana.show_memory(replace(snap, editor=replace(snap.editor, aviso=None)))
        # Sin DeferredDelete: la referencia al widget aún vive.
        assert all(marca != w.text() for w in banner.findChildren(QLabel))
        for w in [banner, *banner.findChildren(QWidget)]:
            for nombre in w.dynamicPropertyNames():
                assert w.property(bytes(nombre).decode()) != marca


class TestMedidaDeLectura:
    """ACEPTACIÓN NUEVA. A 1920 el detalle y el editor tiraban líneas de
    ~900 px; las tarjetas de confirmación ocupaban los 960 de columna para dos
    líneas. Se adoptan las medidas que Conversación ya usa."""

    def test_el_contenido_del_detalle_no_pasa_de_la_medida_de_lectura(self, qtbot) -> None:  # noqa: ANN001
        ventana = _ventana(qtbot, fake_facade.memoria_cotidiano_detalle(), _AMPLIA)
        cuerpo = next(w for w in ventana.memory.findChildren(QLabel)
                      if w.objectName() == "memoryDetailBody")
        assert cuerpo.width() <= metricas.HILO_MAX
        assert cuerpo.wordWrap()
        assert cuerpo.textInteractionFlags() == Qt.TextInteractionFlag.NoTextInteraction

    def test_el_editor_no_pasa_de_la_medida_de_lectura(self, qtbot) -> None:  # noqa: ANN001
        ventana = _ventana(qtbot, fake_facade.memoria_correccion(), _AMPLIA)
        assert _editor(ventana.memory).width() <= metricas.HILO_MAX

    @pytest.mark.parametrize("escena,tarjeta", [
        ("memoria_reforzada", "confirmCard"),
        ("memoria_confirmacion", "confirmCard"),
        ("memoria_olvido", "memoryForgetCard"),
    ])
    def test_las_tarjetas_usan_la_medida_de_confirmacion(self, qtbot, escena, tarjeta) -> None:  # noqa: ANN001
        ventana = _ventana(qtbot, getattr(fake_facade, escena)(), _AMPLIA)
        marco = _marco(ventana.memory, tarjeta)
        assert marco.width() <= metricas.ancho_confirmacion(_AMPLIA[0])

    def test_a_900_la_columna_manda_y_nada_se_estrecha_de_mas(self, qtbot) -> None:  # noqa: ANN001
        """En compacto la columna es más estrecha que los topes: la tarjeta
        sigue ocupando lo que Conversación le daría, no menos."""
        ventana = _ventana(qtbot, fake_facade.memoria_reforzada(), _COMPACTA)
        marco = _marco(ventana.memory, "confirmCard")
        assert marco.width() == metricas.ancho_confirmacion(_COMPACTA[0])

    def test_al_redimensionar_las_medidas_siguen(self, qtbot) -> None:  # noqa: ANN001
        ventana = _ventana(qtbot, fake_facade.memoria_confirmacion(), _COMPACTA)
        ventana.resize(*_AMPLIA)
        _asentar()
        marco = _marco(ventana.memory, "confirmCard")
        assert marco.width() == metricas.ancho_confirmacion(_AMPLIA[0])


class TestElAvisoDeOcultacionSeVeVenir:
    """ACEPTACIÓN NUEVA. El aviso «Se ocultará en unos segundos.» era meta de
    12 px indistinguible del resto. Mismo texto; cuando quedan segundos, se
    pinta en ámbar."""

    def test_mismo_texto_distinto_color(self, qtbot) -> None:  # noqa: ANN001
        tranquilo = _ventana(qtbot, fake_facade.memoria_cotidiano_detalle())
        pronto = _ventana(qtbot, fake_facade.memoria_revelado())
        a = next(w for w in tranquilo.memory.findChildren(QLabel)
                 if w.objectName() == "memoryExpiry")
        b = next(w for w in pronto.memory.findChildren(QLabel)
                 if w.objectName() == "memoryExpiry")
        assert a.text() == "Se ocultará solo al salir o en un momento."
        assert b.text() == "Se ocultará en unos segundos."
        assert a.property("pronto") == "false" and b.property("pronto") == "true"
        from asuna.interfaces.desktop.theme import TOKENS
        normal = a.palette().color(QPalette.ColorRole.WindowText)
        urgente = b.palette().color(QPalette.ColorRole.WindowText)
        assert urgente == QColor(TOKENS["confirm"])
        assert normal != urgente
        # La condición anterior con `or True` no comprobaba ningún píxel.
        # El mismo texto debe pintarse distinto al cambiar SOLO la urgencia.
        # No exigimos un píxel RGB idéntico al color de la paleta: el suavizado
        # de glifos de Linux puede mezclar todos los píxeles con el fondo.
        imagen = _pintado(b)
        texto = b.text()
        b.setProperty("pronto", "false")
        b.style().unpolish(b)
        b.style().polish(b)
        assert b.text() == texto
        assert b.palette().color(QPalette.ColorRole.WindowText) == normal
        sin_urgencia = _pintado(b)
        assert imagen.size() == sin_urgencia.size()
        assert imagen != sin_urgencia


class TestAccionesDelDetalle:
    """ACEPTACIÓN NUEVA. Olvidar y Ocultar se veían idénticos y pegados.
    Ahora Corregir y Olvidar quedan a la izquierda y Ocultar a la derecha:
    se distinguen por posición, no por color. Rótulos y señales, intactos."""

    def test_ocultar_queda_aparte_y_a_la_derecha(self, qtbot) -> None:  # noqa: ANN001
        ventana = _ventana(qtbot, fake_facade.memoria_cotidiano_detalle())
        vista = ventana.memory
        corregir, olvidar, ocultar = (_boton(vista, t) for t in
                                      ("Corregir", "Olvidar", "Ocultar"))
        assert corregir.x() < olvidar.x() < ocultar.x()
        hueco = ocultar.x() - (olvidar.x() + olvidar.width())
        assert hueco > 3 * (olvidar.x() - (corregir.x() + corregir.width()))

    def test_las_tres_señales_siguen_conectadas_a_lo_suyo(self, qtbot) -> None:  # noqa: ANN001
        ventana = _ventana(qtbot, fake_facade.memoria_cotidiano_detalle())
        vista = ventana.memory
        recibidas: list[str] = []
        vista.begin_correction_requested.connect(lambda: recibidas.append("corregir"))
        vista.begin_forget_requested.connect(lambda: recibidas.append("olvidar"))
        vista.hide_detail_requested.connect(lambda: recibidas.append("ocultar"))
        for texto in ("Corregir", "Olvidar", "Ocultar"):
            _boton(vista, texto).click()
        assert recibidas == ["corregir", "olvidar", "ocultar"]


class TestElEditorProporcionado:
    """ACEPTACIÓN NUEVA. El editor tomaba el `sizeHint` por defecto de
    QTextEdit; ahora mide por líneas de su propia fuente, según el rango."""

    @pytest.mark.parametrize("tamano,lineas", [(_COMPACTA, 5), (_MEDIA, 7), (_AMPLIA, 8)],
                             ids=["900", "1366", "1920"])
    def test_alto_por_lineas_segun_el_rango(self, qtbot, tamano, lineas) -> None:  # noqa: ANN001
        ventana = _ventana(qtbot, fake_facade.memoria_correccion(), tamano)
        editor = _editor(ventana.memory)
        linea = editor.fontMetrics().lineSpacing()
        assert linea * lineas <= editor.height() <= linea * (lineas + 2) + 24

    def test_el_contador_es_legible_y_conserva_su_formato(self, qtbot) -> None:  # noqa: ANN001
        ventana = _ventana(qtbot, fake_facade.memoria_correccion_limite())
        contador = next(w for w in ventana.memory.findChildren(QLabel)
                        if w.objectName() == "memoryCounter")
        assert contador.text() == "1800/2000"
        assert contador.fontMetrics().height() > 12


class TestLaTarjetaDeOlvidoSeReconoce:
    """ACEPTACIÓN NUEVA. La tarjeta de olvido era una tarjeta cualquiera hasta
    leer el botón. Ahora lleva filete `danger`; texto, nota y botón, intactos."""

    def test_rol_propio_y_texto_intacto(self, qtbot) -> None:  # noqa: ANN001
        ventana = _ventana(qtbot, fake_facade.memoria_olvido())
        vista = ventana.memory
        marco = _marco(vista, "memoryForgetCard")
        textos = [w.text() for w in marco.findChildren(QLabel)]
        assert "OLVIDAR" in textos
        assert "Voy a olvidar exactamente lo que ves arriba." in textos
        assert "Dejaré de usarlo y mencionarlo." in textos
        assert ("Los respaldos anteriores pueden conservar una copia cifrada "
                "hasta su rotación.") in textos
        si = _boton(vista, "Sí, olvídalo")
        assert si.objectName() == "forgetDanger"
        assert not si.isDefault() and not si.hasFocus()   # sin preselección
        assert _pintado(marco).pixel(0, marco.height() // 2) != 0

    def test_las_reglas_nuevas_son_de_memoria(self) -> None:
        from asuna.interfaces.desktop.theme import build_qss

        qss = build_qss()
        for regla in ("QLabel#memoryDetailBody", "QLabel#memoryExpiry",
                      "QLabel#memoryCounter", "QFrame#memoryForgetCard"):
            assert regla in qss, regla
        for compartida in ("QLabel#body {", "QLabel#meta {", "QFrame#card {",
                           "QFrame#confirmCard {"):
            assert compartida in qss, compartida
