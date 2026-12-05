"""Hilo INCREMENTAL de Conversación: no-op ante snapshot idéntico y slots
independientes para turnos, «pensando», aviso y confirmación.

El diagnóstico midió ~33 widgets creados y destruidos por render aunque el
modelo no cambiara (100 MB en 1000 renders idénticos). Aquí se fija el
contrato: sin cambios, la escena no se toca; con cambios, solo se toca lo que
cambió. Los widgets vivos siguen acotados y el contenido se purga igual.
"""

from __future__ import annotations

import weakref

import pytest

pytest.importorskip("PySide6")

from PySide6.QtCore import QCoreApplication, QEvent  # noqa: E402
from PySide6.QtWidgets import QApplication, QFrame, QLabel  # noqa: E402

from asuna.interfaces.desktop.controllers.conversation import (  # noqa: E402
    ConfirmationView,
    ConversationSnapshot,
    ConversationState,
    SessionItemView,
    TurnView,
)
from asuna.interfaces.desktop.views.conversation import (  # noqa: E402
    ConversationView,
)


def _snap(turnos=(), **kw):  # noqa: ANN001, ANN202
    base = dict(
        estado=ConversationState.READY,
        sesiones=(
            SessionItemView(
                session_id="s0", titulo="12:00 · 3 nov", turnos=len(turnos),
                activa=True,
            ),
        ),
        session_activa="s0",
        turnos=tuple(turnos),
        confirmacion=None,
        disponibilidad="disponible",
        puede_enviar=True,
        pensando=False,
        aviso=None,
    )
    base.update(kw)
    return ConversationSnapshot(**base)


def _turnos(n: int, desde: int = 0, guardado: bool = True):  # noqa: ANN202
    return [
        TurnView(
            rol="user" if (i % 2 == 0) else "assistant",
            texto=f"turno numero {i}",
            guardado=guardado,
        )
        for i in range(desde, desde + n)
    ]


@pytest.fixture()
def vista(qtbot):  # noqa: ANN201
    v = ConversationView()
    qtbot.addWidget(v)
    return v


def _todos() -> int:
    return len(QApplication.allWidgets())


def _burbujas(vista) -> list:  # noqa: ANN001
    return [
        f for f in vista.findChildren(QFrame)
        if f.objectName() in ("userTurn", "asunaThread")
    ]


class TestNoOp:
    def test_mil_renders_identicos_no_crean_widgets(self, vista) -> None:
        snap = _snap(_turnos(8))
        vista.render(snap)
        antes = _todos()
        ids = [id(w) for w in vista._turnos_widgets]
        for _ in range(1000):
            vista.render(snap)
        assert _todos() == antes
        assert [id(w) for w in vista._turnos_widgets] == ids

    def test_snapshot_equivalente_por_valor_tambien_es_no_op(self, vista) -> None:
        vista.render(_snap(_turnos(5)))
        antes = _todos()
        for _ in range(100):
            vista.render(_snap(_turnos(5)))   # otra instancia, mismo VALOR
        assert _todos() == antes


class TestPuntualidadDeSlots:
    def test_alternar_pensando_no_reconstruye_turnos_ni_filas(
        self, vista
    ) -> None:
        turnos = _turnos(10)
        vista.render(_snap(turnos))
        ids_turnos = [id(w) for w in vista._turnos_widgets]
        ids_filas = [id(f) for f in vista._filas.values()]
        for i in range(1000):
            vista.render(_snap(turnos, pensando=bool(i % 2)))
        assert [id(w) for w in vista._turnos_widgets] == ids_turnos
        assert [id(f) for f in vista._filas.values()] == ids_filas

    def test_confirmacion_puntual_no_toca_el_historial(self, vista) -> None:
        turnos = _turnos(6)
        vista.render(_snap(turnos))
        ids = [id(w) for w in vista._turnos_widgets]
        conf = ConfirmationView(lineas=("¿Confirmas?", "detalle"))
        vista.render(_snap(turnos, confirmacion=conf))
        assert [id(w) for w in vista._turnos_widgets] == ids
        assert vista._confirm_card is not None
        vista.render(_snap(turnos))
        assert [id(w) for w in vista._turnos_widgets] == ids
        assert vista._confirm_card is None

    def test_confirmacion_conecta_sus_botones_una_sola_vez(self, vista) -> None:
        turnos = _turnos(4)
        conf = ConfirmationView(lineas=("¿Confirmas?", "detalle"))
        vista.render(_snap(turnos, confirmacion=conf))
        confirmados: list[int] = []
        rechazados: list[int] = []
        vista.confirm_requested.connect(lambda: confirmados.append(1))
        vista.reject_requested.connect(lambda: rechazados.append(1))
        vista._confirm_card.si.click()
        vista._confirm_card.no.click()
        assert confirmados == [1]
        assert rechazados == [1]

    def test_aviso_offline_puntual(self, vista) -> None:
        turnos = _turnos(4)
        vista.render(_snap(turnos))
        ids = [id(w) for w in vista._turnos_widgets]
        vista.render(_snap(turnos, disponibilidad="sin_conexion"))
        assert [id(w) for w in vista._turnos_widgets] == ids
        assert vista._banner is not None
        vista.render(_snap(turnos))
        assert vista._banner is None


class TestReconciliacionDeTurnos:
    def test_append_crea_solo_las_burbujas_nuevas(self, vista) -> None:
        turnos = _turnos(6)
        vista.render(_snap(turnos))
        ids = [id(w) for w in vista._turnos_widgets]
        vista.render(_snap([*turnos, *_turnos(2, desde=6)]))
        actuales = [id(w) for w in vista._turnos_widgets]
        assert actuales[:6] == ids           # las 6 anteriores INTACTAS
        assert len(actuales) == 8

    def test_ventana_deslizante_conserva_las_comunes(self, vista) -> None:
        # 20 turnos → entran 2 nuevos y salen los 2 más viejos: 18 comunes.
        turnos = _turnos(20)
        vista.render(_snap(turnos))
        ids = [id(w) for w in vista._turnos_widgets]
        siguiente = [*turnos[2:], *_turnos(2, desde=20)]
        vista.render(_snap(siguiente))
        actuales = [id(w) for w in vista._turnos_widgets]
        assert len(actuales) == 20
        assert actuales[:18] == ids[2:]      # las 18 comunes son las MISMAS
        assert actuales[18:] != ids[18:]     # solo las 2 nuevas se crearon

    def test_optimista_a_persistido_actualiza_en_sitio(self, vista) -> None:
        previos = _turnos(4)
        optimista = TurnView(rol="user", texto="mensaje nuevo", guardado=False)
        vista.render(_snap([*previos, optimista]))
        ids = [id(w) for w in vista._turnos_widgets]
        persistido = TurnView(rol="user", texto="mensaje nuevo", guardado=True)
        vista.render(_snap([*previos, persistido]))
        actuales = [id(w) for w in vista._turnos_widgets]
        assert len(actuales) == 5
        assert actuales[:4] == ids[:4]       # el historial no se tocó
        assert actuales[4] != ids[4]         # solo ese turno se rehízo
        textos = [
            lbl.text() for lbl in vista._turnos_widgets[4].findChildren(QLabel)
        ]
        assert "No guardado" not in " ".join(textos)

    def test_los_turnos_que_salen_mueren(self, vista) -> None:
        turnos = _turnos(20)
        vista.render(_snap(turnos))
        refs = [weakref.ref(w) for w in vista._turnos_widgets[:2]]
        vista.render(_snap([*turnos[2:], *_turnos(2, desde=20)]))
        # Los `deleteLater` se procesan al volver al bucle de eventos.
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        assert all(r() is None for r in refs)


class TestInvariantes:
    def test_scroll_arriba_se_conserva_y_abajo_autoscrollea(self, vista) -> None:
        from asuna.interfaces.desktop.views.conversation import should_autoscroll

        assert should_autoscroll(True, False) is True     # estaba abajo
        assert should_autoscroll(False, False) is False   # leyendo arriba
        assert should_autoscroll(False, True) is True     # cambió de sesión

    def test_cambio_de_sesion_rehace_y_purga_el_borrador(self, vista) -> None:
        vista.render(_snap(_turnos(4)))
        vista.set_draft("borrador de la sesion anterior")
        otra = SessionItemView(
            session_id="s1", titulo="13:00 · 3 nov", turnos=0, activa=True
        )
        vista.render(_snap(_turnos(2), sesiones=(otra,), session_activa="s1"))
        assert vista.input_text() == ""
        assert vista._ultimo_snapshot is not None

    def test_cierre_purga_borrador_y_olvida_el_snapshot(self, vista) -> None:
        vista.render(_snap(_turnos(3)))
        vista.set_draft("texto en curso")
        vista.render(_snap((), estado=ConversationState.CLOSED))
        assert vista.input_text() == ""

    def test_ocultar_olvida_el_snapshot(self, vista) -> None:
        vista.show()                      # hideEvent solo llega si estaba visible
        vista.render(_snap(_turnos(3)))
        assert vista._ultimo_snapshot is not None
        vista.hide()
        assert vista._ultimo_snapshot is None

    def test_burbujas_acotadas_y_sin_contenido_en_repr(self, vista) -> None:
        turnos = _turnos(20)
        snap = _snap(turnos)
        vista.render(snap)
        cuenta = len(_burbujas(vista))
        for _ in range(50):
            vista.render(snap)
        assert len(_burbujas(vista)) == cuenta == 20
        assert "turno numero" not in repr(snap)
        assert "turno numero" not in repr(turnos[0])
