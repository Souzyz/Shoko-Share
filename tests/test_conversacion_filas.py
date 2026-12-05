"""Filas de sesión PERSISTENTES: reconciliación keyed por `session_id`.

El diagnóstico de la fuga demostró que reconstruir el panel entero en cada
render costaba 291 widgets por render con 96 sesiones (97 filas + 194
etiquetas) aunque nada hubiera cambiado, y ~850 MB en 1000 renders. Aquí se
fija el contrato nuevo: una instancia por sesión mientras siga presente,
altas conectadas exactamente una vez, bajas con scrub sincrónico, y
reordenamientos que MUEVEN las mismas instancias.
"""

from __future__ import annotations

import pytest

pytest.importorskip("PySide6")

from PySide6.QtWidgets import QLabel, QPushButton  # noqa: E402

from asuna.interfaces.desktop.controllers.conversation import (  # noqa: E402
    ConversationSnapshot,
    ConversationState,
    SessionItemView,
)
from asuna.interfaces.desktop.views.conversation import (  # noqa: E402
    ConversationView,
)


def _snapshot(sesiones, activa=None, **kw) -> ConversationSnapshot:  # noqa: ANN001
    base = dict(
        estado=ConversationState.READY,
        sesiones=tuple(sesiones),
        session_activa=activa,
        turnos=(),
        confirmacion=None,
        disponibilidad="disponible",
        puede_enviar=True,
        pensando=False,
        aviso=None,
    )
    base.update(kw)
    return ConversationSnapshot(**base)


def _sesiones(n: int, activa: int | None = 0):  # noqa: ANN202
    return [
        SessionItemView(
            session_id=f"s{i}",
            titulo=f"12:0{i % 10} · 3 nov",
            turnos=i,
            activa=(i == activa),
        )
        for i in range(n)
    ]


@pytest.fixture()
def vista(qtbot):  # noqa: ANN201
    v = ConversationView()
    qtbot.addWidget(v)
    return v


def _filas(vista) -> list[QPushButton]:  # noqa: ANN001
    return [
        vista._rows_layout.itemAt(i).widget()
        for i in range(vista._rows_layout.count())
        if vista._rows_layout.itemAt(i).widget() is not None
    ]


class TestIdentidadEstable:
    def test_snapshot_identico_no_crea_filas_ni_labels(self, vista) -> None:
        snap = _snapshot(_sesiones(20))
        vista.render(snap)
        antes = _filas(vista)
        ids_antes = [id(f) for f in antes]
        labels_antes = [id(lbl) for lbl in vista._rows_host.findChildren(QLabel)]
        for _ in range(50):
            vista.render(snap)
        assert [id(f) for f in _filas(vista)] == ids_antes
        assert [
            id(lbl) for lbl in vista._rows_host.findChildren(QLabel)
        ] == labels_antes

    def test_cambiar_solo_pensando_no_toca_ninguna_fila(self, vista) -> None:
        sesiones = _sesiones(97)
        vista.render(_snapshot(sesiones))
        ids = [id(f) for f in _filas(vista)]
        for i in range(20):
            vista.render(_snapshot(sesiones, pensando=bool(i % 2)))
        assert [id(f) for f in _filas(vista)] == ids

    def test_97_sesiones_mil_renders_identidad_y_senal_unica(
        self, vista
    ) -> None:
        sesiones = _sesiones(97)
        snap = _snapshot(sesiones)
        vista.render(snap)
        ids = [id(f) for f in _filas(vista)]
        for _ in range(1000):
            vista.render(snap)
        assert [id(f) for f in _filas(vista)] == ids
        # Conexión ÚNICA: un clic emite exactamente una vez.
        emitidos: list[str] = []
        vista.session_selected.connect(emitidos.append)
        _filas(vista)[3].click()
        assert emitidos == ["s3"]


class TestReconciliacion:
    def test_reordenar_conserva_instancias_y_aplica_el_orden(
        self, vista
    ) -> None:
        sesiones = _sesiones(5)
        vista.render(_snapshot(sesiones))
        por_id = {f.findChild(QLabel, "sessionMeta").text(): f for f in _filas(vista)}
        instancias = {id(f) for f in _filas(vista)}
        invertidas = list(reversed(sesiones))
        vista.render(_snapshot(invertidas))
        despues = _filas(vista)
        assert {id(f) for f in despues} == instancias      # las MISMAS
        assert [
            f.findChild(QLabel, "sessionMeta").text() for f in despues
        ] == [f"{s.turnos} turnos" for s in invertidas]
        assert por_id["4 turnos"] is despues[0]

    def test_alta_crea_solo_la_nueva(self, vista) -> None:
        sesiones = _sesiones(3)
        vista.render(_snapshot(sesiones))
        previas = {id(f) for f in _filas(vista)}
        nueva = SessionItemView(
            session_id="nueva", titulo="13:00 · 3 nov", turnos=0, activa=False
        )
        vista.render(_snapshot([nueva, *sesiones]))
        actuales = _filas(vista)
        assert len(actuales) == 4
        assert previas.issubset({id(f) for f in actuales})
        assert id(actuales[0]) not in previas          # solo la nueva es nueva

    def test_baja_retira_exactamente_una(self, vista) -> None:
        sesiones = _sesiones(4)
        vista.render(_snapshot(sesiones))
        vista.render(_snapshot(sesiones[1:]))
        assert len(_filas(vista)) == 3
        assert "s0" not in vista._filas

    def test_actualiza_en_sitio_contador_y_activa(self, vista) -> None:
        sesiones = _sesiones(3, activa=0)
        vista.render(_snapshot(sesiones))
        fila = _filas(vista)[1]
        cambiadas = [
            SessionItemView(
                session_id=s.session_id,
                titulo=s.titulo,
                turnos=s.turnos + 7,
                activa=(s.session_id == "s1"),
            )
            for s in sesiones
        ]
        vista.render(_snapshot(cambiadas))
        assert _filas(vista)[1] is fila                 # la MISMA instancia
        assert fila.findChild(QLabel, "sessionMeta").text() == "8 turnos"
        assert fila.property("active") == "true"
        assert _filas(vista)[0].property("active") in (None, "")


class TestFocoYPrivacidad:
    def test_el_foco_sobrevive_si_la_fila_sigue_existiendo(self, vista) -> None:
        # `focusWidget()` refleja el foco DENTRO de la ventana aunque esta no
        # esté activada (la vista de prueba no se muestra).
        sesiones = _sesiones(4)
        vista.render(_snapshot(sesiones))
        fila = _filas(vista)[2]
        fila.setFocus()
        assert vista.focusWidget() is fila
        vista.render(_snapshot(sesiones, pensando=True))
        assert _filas(vista)[2] is fila
        assert vista.focusWidget() is fila      # ni se recreó ni perdió el foco

    def test_el_foco_sobrevive_a_un_reordenamiento(self, vista) -> None:
        sesiones = _sesiones(4)
        vista.render(_snapshot(sesiones))
        fila = _filas(vista)[1]
        fila.setFocus()
        vista.render(_snapshot(list(reversed(sesiones))))
        assert vista.focusWidget() is fila
        assert _filas(vista)[2] is fila         # se movió, no se recreó

    def test_si_desaparece_la_fila_enfocada_no_queda_foco_colgado(
        self, vista
    ) -> None:
        sesiones = _sesiones(3)
        vista.render(_snapshot(sesiones))
        fila = _filas(vista)[0]
        fila.setFocus()
        vista.render(_snapshot(sesiones[1:]))
        assert vista.focusWidget() is not fila
        assert "s0" not in vista._filas

    def test_la_baja_purga_el_texto_antes_de_destruir(self, vista) -> None:
        sesiones = _sesiones(2)
        vista.render(_snapshot(sesiones))
        fila = vista._filas["s1"]
        etiquetas = fila.findChildren(QLabel)
        vista.render(_snapshot(sesiones[:1]))
        for lbl in etiquetas:
            assert lbl.text() == ""          # scrub SINCRÓNICO antes de morir

    def test_las_filas_no_guardan_contenido_conversacional(self, vista) -> None:
        # La fila solo conoce el título SEGURO (timestamp) y el conteo.
        vista.render(_snapshot(_sesiones(3)))
        fila = _filas(vista)[0]
        titulo = fila.findChild(QLabel, "sessionTitle")
        assert titulo.property("fullTitle") == "12:00 · 3 nov"
        assert "turnos" in fila.findChild(QLabel, "sessionMeta").text()
