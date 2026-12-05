"""PV-2 (consolidación pre-voz): el bloque SUPLEMENTARIO de escenas de
paginación no altera las 52 escenas base selladas; sus constructores producen
snapshots coherentes; el desplazamiento al final solo aplica a ese bloque; el
candidato pre-voz documenta cada escena suplementaria."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

pytest.importorskip("PySide6")

from asuna.interfaces.desktop import fake_facade  # noqa: E402
from asuna.interfaces.desktop.screenshots import (  # noqa: E402
    PAGINACION_SCENES,
    SCENES,
    _post_settle,
)

REPO = Path(__file__).resolve().parent.parent


def _modulo(nombre: str, relativo: str):  # noqa: ANN202
    spec = importlib.util.spec_from_file_location(nombre, REPO / relativo)
    modulo = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(modulo)
    return modulo


class _BarraFalsa:
    def __init__(self) -> None:
        self.valor = 0

    def maximum(self) -> int:
        return 777

    def setValue(self, valor: int) -> None:  # noqa: N802
        self.valor = valor


class _ScrollFalso:
    def __init__(self) -> None:
        self.barra = _BarraFalsa()

    def verticalScrollBar(self) -> _BarraFalsa:  # noqa: N802
        return self.barra


class _VistaFalsa:
    def __init__(self) -> None:
        self._scroll = _ScrollFalso()


class _VentanaFalsa:
    def __init__(self) -> None:
        self.memory = _VistaFalsa()
        self.reminders = _VistaFalsa()


class TestRegistro:
    def test_las_52_escenas_base_siguen_intactas(self) -> None:
        assert len(SCENES) == 52
        assert len(set(SCENES)) == 52
        assert len(PAGINACION_SCENES) == 7
        assert not set(PAGINACION_SCENES) & set(SCENES)

    def test_proposito_base_no_cambia_y_el_suplemento_esta_documentado(self) -> None:
        checkpoint = _modulo("checkpoint_visual_pv", "qa/checkpoint_visual.py")
        assert set(checkpoint.PROPOSITO) == set(SCENES)
        import sys

        sys.modules.setdefault("qa.checkpoint_visual", checkpoint)
        candidato = _modulo("candidato_pre_voz_pv", "qa/candidato_pre_voz.py")
        assert set(candidato.PROPOSITO_PAGINACION) == set(PAGINACION_SCENES)
        assert candidato.SUBCARPETA_SUPLEMENTO == "suplemento_paginacion"


class TestConstructores:
    def test_memoria(self) -> None:
        s = fake_facade.memoria_paginada()
        assert s.paginacion.hay_mas and s.paginacion.puede_cargar
        assert (s.paginacion.cargados, s.paginacion.total) == (50, 130)
        assert sum(len(g.filas) for g in s.grupos) == 50
        assert [g.total for g in s.grupos] == [96, 34]
        assert fake_facade.memoria_cargando_mas().paginacion.cargando
        assert fake_facade.memoria_cargando_mas().foco == "cargar_mas"
        assert fake_facade.memoria_error_pagina().paginacion.aviso
        fin = fake_facade.memoria_todo_cargado().paginacion
        assert not fin.hay_mas and fin.paginas == 2 and fin.cargados == fin.total == 56

    def test_recordatorios(self) -> None:
        s = fake_facade.reminders_paginado()
        assert len(s.pendientes) == 50 and s.totales == (60, 30, 30)
        assert s.paginacion.hay_mas and s.paginacion.total == 120
        assert s.historial_total == 3
        assert fake_facade.reminders_cargando_mas().paginacion.cargando
        assert fake_facade.reminders_error_pagina().paginacion.aviso

    def test_sin_contenido_real_en_repr(self) -> None:
        for nombre in PAGINACION_SCENES:
            constructor = getattr(fake_facade, nombre.replace("recordatorios_", "reminders_"))
            assert "Pagar la luz" not in repr(constructor())
            assert "café" not in repr(constructor())


class TestDesplazamientoAlFinal:
    def test_solo_las_escenas_suplementarias_se_desplazan(self) -> None:
        ventana = _VentanaFalsa()
        _post_settle("memoria_inventario", ventana)
        _post_settle("recordatorios_lista", ventana)
        assert ventana.memory._scroll.barra.valor == 0
        assert ventana.reminders._scroll.barra.valor == 0
        _post_settle("memoria_paginada", ventana)
        assert ventana.memory._scroll.barra.valor == 777
        assert ventana.reminders._scroll.barra.valor == 0
        _post_settle("recordatorios_error_pagina", ventana)
        assert ventana.reminders._scroll.barra.valor == 777
