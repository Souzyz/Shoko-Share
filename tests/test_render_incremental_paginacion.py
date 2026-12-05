"""PV-3 (consolidación pre-voz): render INCREMENTAL de la paginación.

Defecto reproducido con el benchmark sobre PV-2: cada «Cargar más» y cada
cambio de estado del control (cargando/error) RECONSTRUÍAN todas las filas ya
cargadas (widgets incorporados 795 → 1317 → 1840 en Memoria y 1691 → 2866 →
3917 en Recordatorios con solo 3 páginas; latencia creciente hasta ~1 s).
Ahora, cuando el snapshot nuevo es el anterior más filas al final, la vista
conserva las filas construidas y anexa solo las nuevas; cualquier otra
diferencia sigue reconstruyendo todo (privacidad y estados intactos).
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication, QFrame, QLabel  # noqa: E402

from asuna.interfaces.desktop.controllers.memory import (  # noqa: E402
    MemoryDetailView,
    MemoryGroupView,
    MemoryState,
)
from asuna.interfaces.desktop.controllers.reminders import RemindersState  # noqa: E402
from asuna.interfaces.desktop.views.memory import MemoryView, _MemoryRow  # noqa: E402
from asuna.interfaces.desktop.views.reminders import RemindersView  # noqa: E402
from test_desktop_memory_view import item, snap  # noqa: E402
from test_paginacion_vista import (  # noqa: E402
    boton_cargar,
    fila_recordatorio,
    filas_memoria,
    pag,
    snap_tablero,
    textos,
)

REPO = Path(__file__).resolve().parent.parent


def _soak():  # noqa: ANN202
    import sys

    nombre = "soak_desktop_incremental"
    if nombre in sys.modules:
        return sys.modules[nombre]
    spec = importlib.util.spec_from_file_location(
        nombre, REPO / "qa" / "soak_desktop.py"
    )
    modulo = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    # Registrado ANTES de ejecutar: las dataclasses del módulo resuelven sus
    # anotaciones a través de `sys.modules`.
    sys.modules[nombre] = modulo
    spec.loader.exec_module(modulo)
    return modulo


@pytest.fixture
def contador(qtbot):  # noqa: ANN001, ANN201
    c = _soak().ContadorWidgets()
    c.instalar()
    try:
        yield c
    finally:
        c.retirar()


def _settle() -> None:
    QApplication.processEvents()


def _filas_memoria(view) -> list[_MemoryRow]:  # noqa: ANN001
    return view.findChildren(_MemoryRow)


def _filas_tablero(view) -> list[QFrame]:  # noqa: ANN001
    return [
        w for w in view.findChildren(QFrame) if w.objectName() == "reminderRow"
    ]


class TestMemoriaIncremental:
    def _pagina(self, n: int, **kw):  # noqa: ANN202
        base = dict(
            grupos=(MemoryGroupView(
                categoria="Cotidiano", filas=filas_memoria(n), total=130,
            ),),
            paginacion=pag(cargados=n, paginas=n // 50),
        )
        base.update(kw)
        return snap(**base)

    def test_cargar_mas_anexa_solo_la_pagina_nueva(self, qtbot, contador) -> None:  # noqa: ANN001
        view = MemoryView()
        qtbot.addWidget(view)
        view.show()
        view.render(self._pagina(50))
        _settle()
        primera = contador.incorporados
        viejas = _filas_memoria(view)
        assert len(viejas) == 50 and primera > 50
        # Cargando: solo cambia la cola (el bloque «Cargar más»).
        contador.incorporados = 0
        view.render(self._pagina(50, paginacion=pag(cargando=True, puede_cargar=False), foco="cargar_mas"))
        _settle()
        assert contador.incorporados <= 8
        assert boton_cargar(view).text() == "Cargando…"
        assert all(w in _filas_memoria(view) for w in viejas)  # las mismas filas
        # Llega la página: se anexan 50 filas; las 50 viejas SIGUEN vivas.
        contador.incorporados = 0
        view.render(self._pagina(100, foco="fila:m0050"))
        _settle()
        nuevas = _filas_memoria(view)
        assert len(nuevas) == 100
        assert nuevas[:50] == viejas
        assert contador.incorporados < primera  # ∝ página, no ∝ cargadas
        assert contador.incorporados <= 8 * 50
        assert [w.property("memoria_fila") for w in nuevas[50:53]] == [
            "m0050", "m0051", "m0052",
        ]
        fw = view.focusWidget()
        assert fw is not None and fw.property("memoria_fila") == "m0050"
        assert "COTIDIANO · 130" in textos(view)
        assert boton_cargar(view).accessibleName() == (
            "Cargar más recuerdos. 100 de 130 a la vista, 30 por cargar."
        )

    def test_grupo_nuevo_y_titulo_actualizado(self, qtbot, contador) -> None:  # noqa: ANN001
        view = MemoryView()
        qtbot.addWidget(view)
        view.render(snap(
            grupos=(MemoryGroupView(categoria="Cotidiano", filas=filas_memoria(50), total=70),),
            paginacion=pag(),
        ))
        viejas = _filas_memoria(view)
        contador.incorporados = 0
        view.render(snap(
            grupos=(
                MemoryGroupView(categoria="Cotidiano", filas=filas_memoria(70), total=69),
                MemoryGroupView(categoria="Salud", filas=filas_memoria(30, desde=70), total=60),
            ),
            paginacion=pag(cargados=100, paginas=2),
        ))
        filas = _filas_memoria(view)
        assert filas[:50] == viejas and len(filas) == 100
        assert contador.incorporados <= 8 * 50
        assert "COTIDIANO · 70" in textos(view)  # total real ≥ filas cargadas
        assert "SALUD · 60" in textos(view)

    def test_cualquier_otra_diferencia_reconstruye(self, qtbot) -> None:  # noqa: ANN001
        view = MemoryView()
        qtbot.addWidget(view)
        view.render(self._pagina(100))
        viejas = _filas_memoria(view)
        # Menos filas (refresco tras un olvido): reconstrucción completa.
        view.render(self._pagina(50))
        assert len(_filas_memoria(view)) == 50
        assert not any(w in _filas_memoria(view) for w in viejas)
        # Revelado: reconstrucción completa (estado distinto de READY).
        viejas = _filas_memoria(view)
        view.render(snap(
            estado=MemoryState.REVEALED,
            grupos=(MemoryGroupView(categoria="Cotidiano", filas=(
                item("m0000", etiqueta="etiqueta 0", revelado=True),
                *filas_memoria(49, desde=1),
            ), total=130),),
            detalle=MemoryDetailView(
                memory_id="m0000", contenido="SECRETO", encabezado="x",
                revision_line=None,
            ),
            paginacion=pag(),
        ))
        assert not any(w in _filas_memoria(view) for w in viejas)
        assert view._built.get("detalle") is not None
        # Aviso distinto: reconstrucción completa.
        view.render(self._pagina(50))
        viejas = _filas_memoria(view)
        view.render(self._pagina(50, aviso="Listo, lo olvidé."))
        assert not any(w in _filas_memoria(view) for w in viejas)

    def test_error_de_pagina_no_reconstruye_las_filas(self, qtbot, contador) -> None:  # noqa: ANN001
        view = MemoryView()
        qtbot.addWidget(view)
        view.show()
        view.render(self._pagina(50))
        viejas = _filas_memoria(view)
        contador.incorporados = 0
        view.render(self._pagina(
            50, paginacion=pag(aviso="No pude cargar más recuerdos."), foco="cargar_mas",
        ))
        _settle()
        assert contador.incorporados <= 12
        assert all(w in _filas_memoria(view) for w in viejas)
        assert "No pude cargar más recuerdos." in textos(view)
        assert view.focusWidget() is boton_cargar(view)

    def test_purga_tras_incremental_borra_todo(self, qtbot) -> None:  # noqa: ANN001
        view = MemoryView()
        qtbot.addWidget(view)
        view.render(self._pagina(50))
        view.render(self._pagina(100))
        view.purge()
        assert all(not lbl.text() for lbl in view.findChildren(QLabel))
        assert all(not w.accessibleDescription() for w in _filas_memoria(view))
        # Tras purgar, el siguiente render reconstruye (no anexa sobre restos).
        viejas = _filas_memoria(view)
        view.render(self._pagina(100))
        assert not any(w in _filas_memoria(view) for w in viejas)


class TestRecordatoriosIncremental:
    def _pagina(self, pend: int, hoy: int = 0, prox: int = 0, **kw):  # noqa: ANN202
        base = dict(
            pendientes=tuple(fila_recordatorio(i, "delivered") for i in range(pend)),
            hoy=tuple(fila_recordatorio(100 + i) for i in range(hoy)),
            proximos=tuple(fila_recordatorio(200 + i) for i in range(prox)),
            paginacion=pag(cargados=pend + hoy + prox, total=120,
                           paginas=max(1, (pend + hoy + prox) // 50)),
        )
        base.update(kw)
        return snap_tablero(**base)

    def test_cargar_mas_anexa_y_crea_la_seccion_que_aparece(self, qtbot, contador) -> None:  # noqa: ANN001
        view = RemindersView()
        qtbot.addWidget(view)
        view.show()
        view.render(self._pagina(50))
        _settle()
        primera = contador.incorporados
        viejas = _filas_tablero(view)
        assert len(viejas) == 50
        contador.incorporados = 0
        view.render(self._pagina(50, paginacion=pag(cargados=50, total=120, cargando=True, puede_cargar=False), foco="cargar_mas"))
        _settle()
        assert contador.incorporados <= 8 and boton_cargar(view).text() == "Cargando…"
        contador.incorporados = 0
        view.render(self._pagina(60, hoy=30, prox=10, foco="fila:r0050"))
        _settle()
        filas = _filas_tablero(view)
        assert filas[:50] == viejas and len(filas) == 100
        assert contador.incorporados < primera
        assert contador.incorporados <= 14 * 50
        titulos = [t for t in textos(view) if t in ("PENDIENTES", "HOY", "PRÓXIMOS")]
        assert titulos == ["PENDIENTES", "HOY", "PRÓXIMOS"]
        fw = view.focusWidget()
        assert fw is not None and fw.property("recordatorio_fila") == "r0050"
        assert boton_cargar(view) is not None
        assert any(b.text() == "Mostrar historial · 3" for b in view.findChildren(type(boton_cargar(view)).__mro__[1]))

    def test_contexto_y_boton_nuevo_se_actualizan_en_sitio(self, qtbot) -> None:  # noqa: ANN001
        view = RemindersView()
        qtbot.addWidget(view)
        view.render(self._pagina(50))
        etiqueta = view._context_label
        view.render(self._pagina(60, hoy=10, totales=(60, 30, 31), puede_crear=False))
        assert view._context_label is etiqueta
        assert etiqueta.text() == "Tienes 30 para hoy y 31 en camino."
        assert not view._new_button.isEnabled()

    def test_expansion_local_y_diferencias_reconstruyen(self, qtbot) -> None:  # noqa: ANN001
        view = RemindersView()
        qtbot.addWidget(view)
        view.render(self._pagina(50))
        viejas = _filas_tablero(view)
        view._toggle_expand("r0000", "cancel")  # re-render local: reconstruye
        assert not any(w in _filas_tablero(view) for w in viejas)
        view._toggle_expand("r0000", "cancel")
        viejas = _filas_tablero(view)
        view.render(self._pagina(50, estado=RemindersState.READY, aviso="Ahora no puedo con eso."))
        assert not any(w in _filas_tablero(view) for w in viejas)
        viejas = _filas_tablero(view)
        view.render(self._pagina(49))  # menos filas: reconstrucción
        assert len(_filas_tablero(view)) == 49
        assert not any(w in _filas_tablero(view) for w in viejas)

    def test_purga_tras_incremental_borra_todo(self, qtbot) -> None:  # noqa: ANN001
        view = RemindersView()
        qtbot.addWidget(view)
        view.render(self._pagina(50))
        view.render(self._pagina(60, hoy=30, prox=10))
        view.purge()
        assert all(not w.accessibleDescription() for w in _filas_tablero(view))
        assert "CONTENIDO" not in " | ".join(textos(view))
        viejas = _filas_tablero(view)
        view.render(self._pagina(60, hoy=30, prox=10))
        assert not any(w in _filas_tablero(view) for w in viejas)
