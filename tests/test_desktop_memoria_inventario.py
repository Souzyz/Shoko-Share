"""UI-4-A · marco e inventario de Memoria en la dirección A «Hilo cálido».

Aquí se fija lo que este lote decide A PROPÓSITO. No hay ningún recorte que
corregir: una sonda sobre nueve escenas, tres resoluciones y tres escalas con
fuentes nativas no encontró un solo desborde. Lo que sí estaba medido, y es lo
que estas pruebas cierran, era otra cosa:

- Memoria era la ÚNICA de las cinco superficies que no consumía `metricas`:
  duplicaba el ancho de columna y escribía las alturas de control a mano, y su
  tarjeta de grupo llevaba el mismo relleno a 900 que a 1920.
- En una misma lista, el texto de las filas empezaba en DOS x distintas (el
  escudo desplazaba 30 px solo a las protegidas) y la fecha y la acción caían
  en dos columnas distintas, porque «Ver» y «Mostrar» no miden lo mismo.
- La fila cuyo detalle está abierto no se marcaba de ninguna forma.

Presupuesto que estas pruebas NO pueden hacer saltar, y que fijan las pruebas
de paginación: ≤ 8 widgets incorporados por fila, paso vertical uniforme, y
todo el copy viviendo en `QLabel`/`ElidedLine`.
"""

from __future__ import annotations

import pytest

pytest.importorskip("PySide6")

from PySide6.QtCore import QPoint, Qt  # noqa: E402
from PySide6.QtGui import QImage  # noqa: E402
from PySide6.QtWidgets import (  # noqa: E402
    QApplication,
    QFrame,
    QLabel,
    QPushButton,
    QWidget,
)

from asuna.interfaces.desktop.controllers.memory import (  # noqa: E402
    MemoryGroupView,
    MemoryItemView,
    MemorySnapshot,
    MemoryState,
)
from asuna.interfaces.desktop.controllers.paginacion import (  # noqa: E402
    PaginacionView,
)
from asuna.interfaces.desktop.main_window import MainWindow  # noqa: E402
from asuna.interfaces.desktop.views.memory import (  # noqa: E402
    MemoryView,
    _MemoryRow,
)
from asuna.interfaces.desktop.widgets import metricas  # noqa: E402
from asuna.interfaces.presentation.refs import CandidateRef  # noqa: E402

_COMPACTA, _MEDIA, _AMPLIA = (900, 600), (1366, 768), (1920, 1080)


def _asentar(veces: int = 6) -> None:
    for _ in range(veces):
        QApplication.processEvents()


def _fila(mid: str, *, protegido: bool = False, etiqueta: str = "Un recuerdo",
          nivel: str = "Recuerdo protegido", revision: str | None = None,
          revelado: bool = False) -> MemoryItemView:
    return MemoryItemView(
        candidate=CandidateRef(
            memory_id=mid, row_version=0,
            sensitivity="highly_sensitive" if protegido else "everyday",
            category="cotidiano",
        ),
        etiqueta="" if protegido else etiqueta,
        protegido=protegido, nivel=nivel, fecha="12 jul",
        revision_line=revision, revelado=revelado,
    )


def _snap(*grupos: MemoryGroupView, **kw) -> MemorySnapshot:  # noqa: ANN003
    base = dict(estado=MemoryState.READY, contexto="Cuido 5 recuerdos tuyos, "
                "cifrados.", grupos=grupos)
    base.update(kw)
    return MemorySnapshot(**base)


def _mixto() -> tuple[MemoryGroupView, ...]:
    """Lo que hace visible el problema de la rejilla: en la MISMA lista, filas
    con escudo y sin escudo, y acciones con rótulos de distinta anchura."""
    return (
        MemoryGroupView(categoria="Cotidiano", filas=(
            _fila("e1", etiqueta="Te gusta el café de olla sin azúcar"),
            _fila("e2", etiqueta="Los martes juegas fútbol con Diego"),
        ), total=2),
        MemoryGroupView(categoria="Salud", filas=(
            _fila("hs1", protegido=True,
                  nivel="Recuerdo especialmente protegido",
                  revision="Revisar antes del 18 de octubre de 2026"),
        ), total=1),
        MemoryGroupView(categoria="Finanzas", filas=(
            _fila("pr1", protegido=True, nivel="Recuerdo protegido"),
        ), total=1),
    )


def _ventana(qtbot, snapshot: MemorySnapshot,  # noqa: ANN001
             tamano: tuple[int, int] = _MEDIA) -> MainWindow:
    ventana = MainWindow()
    qtbot.addWidget(ventana)
    ventana.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
    ventana.resize(*tamano)
    ventana.set_provider("local", "disponible")
    ventana.show()
    ventana.show_memory(snapshot)
    _asentar()
    return ventana


def _filas(vista: MemoryView) -> list[_MemoryRow]:
    return [f for f in vista.findChildren(_MemoryRow) if f.isVisibleTo(vista)]


def _tarjetas(vista: MemoryView) -> list[QFrame]:
    return [f for f in vista.findChildren(QFrame)
            if f.objectName() == "card" and f.isVisibleTo(vista)]


def _x_en_fila(fila: _MemoryRow, w: QWidget) -> int:
    return w.mapTo(fila, QPoint(0, 0)).x()


def _cuerpo(fila: _MemoryRow) -> QLabel:
    """El rótulo principal de la fila: la etiqueta everyday o el velo."""
    cuerpos = [w for w in fila.findChildren(QLabel)
               if w.objectName() == "body"]
    assert len(cuerpos) == 1, f"{len(cuerpos)} cuerpos en la fila"
    return cuerpos[0]


def _fecha(fila: _MemoryRow) -> QLabel:
    metas = [w for w in fila.findChildren(QLabel) if w.objectName() == "meta"]
    assert metas, "la fila no tiene fecha"
    return metas[-1]


def _accion(fila: _MemoryRow) -> QPushButton:
    botones = fila.findChildren(QPushButton)
    assert len(botones) == 1, f"{len(botones)} acciones en la fila"
    return botones[0]


class TestElMarcoHablaElIdiomaCompartido:
    """ACEPTACIÓN NUEVA. Memoria era la única superficie con medidas propias.
    No es un defecto anterior: era una divergencia, y se cierra."""

    def test_el_ancho_de_columna_sale_de_metricas(self) -> None:
        from asuna.interfaces.desktop.views import memory

        assert memory.COLUMN_MAX is metricas.COLUMNA_MAX

    @pytest.mark.parametrize("tamano", [_COMPACTA, _MEDIA, _AMPLIA],
                             ids=["900", "1366", "1920"])
    def test_el_relleno_de_la_tarjeta_sigue_el_rango(self, qtbot, tamano) -> None:  # noqa: ANN001
        ventana = _ventana(qtbot, _snap(*_mixto()), tamano)
        horizontal, vertical = metricas.relleno_tarjeta(tamano[0])
        tarjetas = _tarjetas(ventana.memory)
        assert len(tarjetas) == 3
        for tarjeta in tarjetas:
            margenes = tarjeta.layout().contentsMargins()
            assert (margenes.left(), margenes.top()) == (horizontal, vertical)
            assert (margenes.right(), margenes.bottom()) == (horizontal, vertical)

    def test_a_1920_el_relleno_es_el_de_siempre(self, qtbot) -> None:  # noqa: ANN001
        """El cambio se nota donde hacía falta —900 y 1366—, no en amplio:
        ahí el relleno por rango coincide con el 24/20 que había fijo."""
        assert metricas.relleno_tarjeta(1920) == (24, 20)
        ventana = _ventana(qtbot, _snap(*_mixto()), _AMPLIA)
        margenes = _tarjetas(ventana.memory)[0].layout().contentsMargins()
        assert (margenes.left(), margenes.top()) == (24, 20)

    def test_al_estrechar_la_ventana_la_tarjeta_se_apreta(self, qtbot) -> None:  # noqa: ANN001
        """Las tarjetas sobreviven entre renders (paginación incremental), así
        que el relleno tiene que reaplicarse al redimensionar, no solo al
        construirlas."""
        ventana = _ventana(qtbot, _snap(*_mixto()), _AMPLIA)
        antes = _tarjetas(ventana.memory)[0].layout().contentsMargins().left()
        ventana.resize(*_COMPACTA)
        _asentar()
        despues = _tarjetas(ventana.memory)[0].layout().contentsMargins().left()
        assert antes == 24 and despues == 16, (antes, despues)

    def test_las_alturas_de_accion_salen_del_objetivo_compartido(self, qtbot) -> None:  # noqa: ANN001
        ventana = _ventana(qtbot, _snap(*_mixto()))
        for fila in _filas(ventana.memory):
            assert _accion(fila).minimumHeight() == metricas.OBJETIVO_MINIMO


def _columnas(vista: MemoryView) -> dict:
    """En qué x empieza cada cosa, a lo largo de TODA la lista."""
    filas = _filas(vista)
    assert filas, "no hay filas que medir"
    return {
        "texto": sorted({_x_en_fila(f, _cuerpo(f)) for f in filas}),
        "fecha": sorted({_x_en_fila(f, _fecha(f)) for f in filas}),
        "accion": sorted({_x_en_fila(f, _accion(f)) for f in filas}),
        "ancho_accion": sorted({_accion(f).width() for f in filas}),
    }


def _pagina(n: int, desde: int = 0) -> MemoryGroupView:
    return MemoryGroupView(
        categoria="Cotidiano",
        filas=tuple(_fila(f"m{i:04d}", etiqueta=f"Recuerdo número {i}")
                    for i in range(desde, desde + n)),
        total=130,
    )


class TestUnaSolaRejillaDeLectura:
    """ACEPTACIÓN NUEVA. En la misma lista, el texto empezaba en dos x —el
    escudo desplazaba 30 px solo a las filas protegidas— y la fecha y la
    acción caían en dos columnas, porque «Ver» y «Mostrar» no miden igual.
    No era un recorte: era una rejilla rota. Ahora hay una sola."""

    @pytest.mark.parametrize("tamano", [_COMPACTA, _MEDIA, _AMPLIA],
                             ids=["900", "1366", "1920"])
    def test_una_sola_x_para_todo(self, qtbot, tamano) -> None:  # noqa: ANN001
        ventana = _ventana(qtbot, _snap(*_mixto()), tamano)
        columnas = _columnas(ventana.memory)
        assert len(_filas(ventana.memory)) == 4, "hacen falta filas de los dos tipos"
        for cual in ("texto", "fecha", "accion", "ancho_accion"):
            assert len(columnas[cual]) == 1, f"{cual}: {columnas[cual]}"

    def test_el_hueco_del_escudo_se_reserva_sin_gastar_un_widget(self, qtbot) -> None:  # noqa: ANN001
        """La fila sin escudo no lleva un icono invisible: lleva un
        espaciador. El presupuesto de la paginación no da para más widgets."""
        ventana = _ventana(qtbot, _snap(*_mixto()))
        por_tipo = {}
        for fila in _filas(ventana.memory):
            clave = "protegida" if fila.findChildren(QPushButton)[0].text() == "Mostrar" else "cotidiana"
            por_tipo.setdefault(clave, []).append(len(fila.findChildren(QWidget)))
        assert por_tipo["cotidiana"] and por_tipo["protegida"]
        assert max(por_tipo["cotidiana"]) < max(por_tipo["protegida"]), (
            "la fila sin escudo no puede gastar tantos widgets como la que sí "
            f"lo lleva: {por_tipo}")

    def test_la_accion_cabe_con_los_dos_rotulos(self, qtbot) -> None:  # noqa: ANN001
        """Igualar el ancho no puede recortar el rótulo más largo."""
        ventana = _ventana(qtbot, _snap(*_mixto()))
        for fila in _filas(ventana.memory):
            boton = _accion(fila)
            assert boton.width() >= boton.sizeHint().width(), boton.text()

    def test_la_rejilla_sobrevive_a_cargar_otra_pagina(self, qtbot) -> None:  # noqa: ANN001
        """Las filas de la página nueva se construyen por otra ruta —la
        incremental—: si esa ruta no iguala, la lista se parte en dos."""
        primera = _snap(_pagina(50), paginacion=PaginacionView(
            cargados=50, total=130, hay_mas=True, paginas=1, puede_cargar=True))
        ventana = _ventana(qtbot, primera)
        antes = _columnas(ventana.memory)
        segunda = _snap(
            MemoryGroupView(categoria="Cotidiano",
                            filas=_pagina(50).filas + _pagina(50, 50).filas,
                            total=130),
            paginacion=PaginacionView(cargados=100, total=130, hay_mas=True,
                                      paginas=2, puede_cargar=True))
        ventana.show_memory(segunda)
        _asentar()
        assert len(_filas(ventana.memory)) == 100
        despues = _columnas(ventana.memory)
        assert despues == antes, (antes, despues)

    def test_contraprueba_una_accion_desalineada_se_ve(self, qtbot) -> None:  # noqa: ANN001
        """CONTRAPRUEBA. Si la comprobación no detectara una columna rota, no
        estaría comprobando nada: se rompe una a mano y tiene que notarse."""
        ventana = _ventana(qtbot, _snap(*_mixto()))
        assert len(_columnas(ventana.memory)["accion"]) == 1
        _accion(_filas(ventana.memory)[0]).setMinimumWidth(200)
        _asentar()
        columnas = _columnas(ventana.memory)
        assert len(columnas["accion"]) > 1, columnas
        assert len(columnas["fecha"]) > 1, columnas

    def test_contraprueba_sin_el_hueco_del_escudo_se_ve(self, qtbot) -> None:  # noqa: ANN001
        """CONTRAPRUEBA. Quitar el hueco reservado devuelve las dos x."""
        ventana = _ventana(qtbot, _snap(*_mixto()))
        assert len(_columnas(ventana.memory)["texto"]) == 1
        for fila in _filas(ventana.memory):
            lay = fila.layout()
            primero = lay.itemAt(0)
            if primero.widget() is None:          # el espaciador reservado
                lay.removeItem(primero)
        _asentar()
        assert len(_columnas(ventana.memory)["texto"]) > 1


def _activar(ventana: MainWindow) -> None:
    """Sin ventana ACTIVA no hay foco real: `focusWidget()` acierta pero el
    pseudo-estado `:focus` no llega a pintarse, y aquí se comprueba el píxel.
    Con `offscreen`, `activateWindow()` no activa nada; la que sí funciona
    está marcada como obsoleta, así que se llama en silencio y se explica."""
    import warnings

    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        QApplication.setActiveWindow(ventana)


def _pintada(w: QWidget) -> QImage:
    """Lo que el widget PINTA de verdad, no lo que dice su hoja de estilo."""
    imagen = QImage(w.size(), QImage.Format.Format_ARGB32)
    imagen.fill(0)
    w.render(imagen)
    return imagen


def _pixel(imagen: QImage, x: int, y: int) -> int:
    return imagen.pixel(x, y)


def _con_detalle(revelado_id: str = "e1") -> MemorySnapshot:
    from asuna.interfaces.desktop.controllers.memory import MemoryDetailView

    grupo = MemoryGroupView(categoria="Cotidiano", filas=(
        _fila("e1", etiqueta="Te gusta el café de olla sin azúcar",
              revelado=revelado_id == "e1"),
        _fila("e2", etiqueta="Los martes juegas fútbol con Diego",
              revelado=revelado_id == "e2"),
    ), total=2)
    return _snap(grupo, estado=MemoryState.REVEALED, detalle=MemoryDetailView(
        memory_id=revelado_id, contenido="Contenido ficticio del recuerdo.",
        encabezado="Cotidiano · 12 jul", revision_line=None,
    ))


class TestLaFilaReveladaSeVe:
    """ACEPTACIÓN NUEVA. La fila cuyo detalle está abierto no se marcaba de
    ninguna forma: lo único que la delataba era el panel de debajo. La señal
    es la misma que ya usa la fila de sesión activa, y no sustituye a la
    posición del detalle: la acompaña."""

    def test_solo_la_revelada_lleva_la_marca(self, qtbot) -> None:  # noqa: ANN001
        ventana = _ventana(qtbot, _con_detalle("e2"))
        marcas = {f.property("memoria_fila"): f.property("revelado")
                  for f in _filas(ventana.memory)}
        assert marcas == {"e1": "false", "e2": "true"}, marcas

    def test_y_se_PINTA_distinta(self, qtbot) -> None:  # noqa: ANN001
        """La propiedad no basta: hay que comprobar el píxel."""
        ventana = _ventana(qtbot, _con_detalle("e1"))
        filas = {f.property("memoria_fila"): f for f in _filas(ventana.memory)}
        revelada, normal = _pintada(filas["e1"]), _pintada(filas["e2"])
        alto = filas["e1"].height() // 2
        assert _pixel(revelada, 1, alto) != _pixel(normal, 1, alto), (
            "el filete de la izquierda no distingue nada")
        medio = filas["e1"].width() // 2
        assert _pixel(revelada, medio, alto) != _pixel(normal, medio, alto), (
            "la superficie de la fila revelada no se tiñe")

    def test_el_anillo_de_foco_convive_con_la_marca(self, qtbot) -> None:  # noqa: ANN001
        """Dos señales distintas para dos cosas distintas: teñida = su detalle
        está abierto; anillo = el teclado está aquí. Marcar la fila no puede
        costar la visibilidad del foco."""
        ventana = _ventana(qtbot, _con_detalle("e1"))
        filas = {f.property("memoria_fila"): f for f in _filas(ventana.memory)}
        sin_foco = _pintada(filas["e1"])
        _activar(ventana)
        filas["e1"].setFocus(Qt.FocusReason.TabFocusReason)
        _asentar()
        assert filas["e1"].hasFocus()
        con_foco = _pintada(filas["e1"])
        arriba, medio = 1, filas["e1"].width() // 2
        assert _pixel(con_foco, medio, arriba) != _pixel(sin_foco, medio, arriba), (
            "enfocar una fila revelada no cambia su borde: no hay anillo")
        alto = filas["e1"].height() // 2
        assert _pixel(con_foco, medio, alto) == _pixel(sin_foco, medio, alto), (
            "el anillo se ha comido la superficie teñida")

    def test_contraprueba_sin_la_marca_no_se_distingue(self, qtbot) -> None:  # noqa: ANN001
        """CONTRAPRUEBA. Se le quita la marca a la fila revelada y la
        comprobación de píxel tiene que dejar de ver diferencia."""
        ventana = _ventana(qtbot, _con_detalle("e1"))
        filas = {f.property("memoria_fila"): f for f in _filas(ventana.memory)}
        filas["e1"].setProperty("revelado", "false")
        filas["e1"].style().unpolish(filas["e1"])
        filas["e1"].style().polish(filas["e1"])
        _asentar()
        revelada, normal = _pintada(filas["e1"]), _pintada(filas["e2"])
        alto = filas["e1"].height() // 2
        assert _pixel(revelada, 1, alto) == _pixel(normal, 1, alto)


class TestSeccionYFilete:
    """ACEPTACIÓN NUEVA. El título del grupo encabeza una sección de la lista
    y deja de usar el rol compartido; el filete usa el token."""

    def test_el_titulo_de_grupo_tiene_rol_propio(self, qtbot) -> None:  # noqa: ANN001
        ventana = _ventana(qtbot, _snap(*_mixto()))
        titulos = [w for w in ventana.memory.findChildren(QLabel)
                   if w.objectName() == "memoryGroupTitle"]
        assert len(titulos) == 3
        assert [t.text() for t in titulos] == [
            "COTIDIANO · 2", "SALUD · 1", "FINANZAS · 1"]
        # Y el rol compartido ya no lo pone Memoria en un título de grupo.
        compartidos = [w for w in ventana.memory.findChildren(QLabel)
                       if w.objectName() == "cardTitle"]
        assert compartidos == []

    def test_el_titulo_conserva_su_nombre_accesible_y_su_foco(self, qtbot) -> None:  # noqa: ANN001
        ventana = _ventana(qtbot, _snap(*_mixto()))
        titulo = ventana.memory._group_titles["Cotidiano"]   # noqa: SLF001
        assert titulo.accessibleName() == "Cotidiano"
        assert titulo.focusPolicy() == Qt.FocusPolicy.TabFocus

    def test_el_filete_no_lleva_color_escrito_a_mano(self, qtbot) -> None:  # noqa: ANN001
        ventana = _ventana(qtbot, _snap(*_mixto()))
        filetes = [w for w in ventana.memory.findChildren(QWidget)
                   if w.objectName() == "memoryRowSep"]
        assert filetes, "no hay filetes entre filas"
        for filete in filetes:
            assert filete.styleSheet() == "", "vuelve a tener estilo inline"
            assert filete.height() == 1

    def test_el_filete_se_pinta(self, qtbot) -> None:  # noqa: ANN001
        """Un QWidget llano no pinta fondo del QSS sin `WA_StyledBackground`:
        cambiar el inline por una regla podía dejarlo invisible."""
        ventana = _ventana(qtbot, _snap(*_mixto()))
        filete = next(w for w in ventana.memory.findChildren(QWidget)
                      if w.objectName() == "memoryRowSep")
        imagen = _pintada(filete)
        assert imagen.width() > 4
        assert _pixel(imagen, imagen.width() // 2, 0) != 0, "filete invisible"

    def test_las_reglas_nuevas_son_de_memoria_y_las_compartidas_no_cambian(self) -> None:
        from asuna.interfaces.desktop.theme import build_qss

        qss = build_qss()
        for regla in ('QFrame#memoryRow[revelado="true"]',
                      "QWidget#memoryRowSep",
                      "QLabel#memoryGroupTitle"):
            assert regla in qss, regla
        # Las cuatro de siempre siguen ahí, y las compartidas intactas.
        for regla in ("QFrame#memoryRow:focus", "QFrame#memoryDetail",
                      "QTextEdit#memoryEditor", "QPushButton#forgetDanger",
                      "QLabel#cardTitle", "QLabel#body", "QLabel#meta"):
            assert regla in qss, regla
