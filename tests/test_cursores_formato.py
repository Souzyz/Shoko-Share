"""PV-7 (auditoría pre-voz): los cursores de paginación tienen FORMATO cerrado.

Antes, `updated_at_iso`, `nf` y `referencia_iso` solo exigían `min_length=1`:
un cursor mal codificado (texto arbitrario, `Z` en vez de `+00:00`, otra zona)
llegaba a SQL y se comparaba como texto, con una página silenciosamente
distinta; un id con espacios o saltos de línea también pasaba. Ahora un cursor
mal formado falla en la construcción (fail-closed) y jamás transporta
contenido: solo rango/sección, instantes ISO UTC tal como se almacenan e ids
opacos.
"""

from __future__ import annotations

import re
from datetime import timedelta

import pytest
from pydantic import ValidationError

from asuna.interfaces.presentation.dtos import (
    _ISO_UTC,
    MemoriaCursorDTO,
    MemoryDisclosureProfile,
    RecordatorioCursorDTO,
)
from asuna.security.crypto import FieldCrypto
from test_paginacion_fachada import TS
from test_paginacion_keyset import sembrar_memorias, sembrar_recordatorios
from test_presentation_facade import KEY, NOW, make

BIEN = "2026-07-21T16:30:00+00:00"


class TestFormatoCerrado:
    def test_memoria_acepta_solo_el_iso_almacenado(self) -> None:
        assert MemoriaCursorDTO(rango=0, updated_at_iso=BIEN, memory_id="m1")
        assert MemoriaCursorDTO(
            rango=0, updated_at_iso="2026-07-21T16:30:00.123456+00:00", memory_id="m1"
        )
        for malo in (
            "", "x", "2026-07-21T16:30:00Z", "2026-07-21 16:30:00+00:00", "mañana",
            "2026-07-21T16:30:00+02:00", "2026-07-21", " 2026-07-21T16:30:00+00:00",
        ):
            with pytest.raises(ValidationError):
                MemoriaCursorDTO(rango=0, updated_at_iso=malo, memory_id="m1")

    def test_ids_opacos_sin_espacios_ni_saltos(self) -> None:
        for malo_id in ("", "con espacio", "salto\nde línea", "tab\tulado", "x" * 201):
            with pytest.raises(ValidationError):
                MemoriaCursorDTO(rango=0, updated_at_iso=BIEN, memory_id=malo_id)
            with pytest.raises(ValidationError):
                RecordatorioCursorDTO(seccion=0, nf="~", reminder_id=malo_id, referencia_iso=BIEN)

    def test_tipos_y_rangos(self) -> None:
        with pytest.raises(ValidationError):
            MemoriaCursorDTO(rango=1.5, updated_at_iso=BIEN, memory_id="m1")  # type: ignore[arg-type]
        with pytest.raises(ValidationError):
            MemoriaCursorDTO(rango=-1, updated_at_iso=BIEN, memory_id="m1")
        with pytest.raises(ValidationError):
            RecordatorioCursorDTO(seccion=-1, nf="~", reminder_id="r1", referencia_iso=BIEN)
        with pytest.raises(ValidationError):
            RecordatorioCursorDTO(seccion=3, nf="~", reminder_id="r1", referencia_iso=BIEN)

    def test_recordatorios_nf_y_referencia(self) -> None:
        assert RecordatorioCursorDTO(seccion=2, nf="~", reminder_id="r1", referencia_iso=BIEN)
        assert RecordatorioCursorDTO(seccion=0, nf=BIEN, reminder_id="r1", referencia_iso=BIEN)
        for malo in ("", "~~", "x", "2026-07-21T16:30:00Z", "~ "):
            with pytest.raises(ValidationError):
                RecordatorioCursorDTO(seccion=0, nf=malo, reminder_id="r1", referencia_iso=BIEN)
        for malo in ("", "ayer", "2026-07-21T16:30:00Z", "2026-07-21T16:30:00-05:00"):
            with pytest.raises(ValidationError):
                RecordatorioCursorDTO(seccion=0, nf="~", reminder_id="r1", referencia_iso=malo)


class TestSinContenido:
    @pytest.mark.asyncio
    async def test_los_cursores_reales_cumplen_el_formato_y_no_llevan_contenido(self, tmp_path) -> None:  # noqa: ANN001
        db, facade, mem, *_ = await make(tmp_path)
        await sembrar_memorias(mem, db, 60, categorias=("cotidiano",), timestamps=TS)
        pagina = await facade.get_memory_inventory_page(MemoryDisclosureProfile.DESKTOP_SHARED)
        cursor = pagina.cursor_siguiente
        assert cursor is not None
        volcado = cursor.model_dump_json()
        etiquetas = [f.etiqueta for g in pagina.grupos for f in g.filas if f.etiqueta]
        assert etiquetas and all(e not in volcado for e in etiquetas)
        assert "Contenido" not in volcado
        assert re.fullmatch(_ISO_UTC, cursor.updated_at_iso)
        assert set(cursor.model_dump()) == {"rango", "updated_at_iso", "memory_id"}
        await sembrar_recordatorios(db, FieldCrypto(KEY), [
            {"id": f"r{i:04d}", "contenido": f"tarea secreta {i}",
             "nf": NOW + timedelta(hours=1), "status": "scheduled"}
            for i in range(60)
        ])
        tablero = await facade.get_reminders_board_page()
        c2 = tablero.cursor_siguiente
        assert c2 is not None and "secreta" not in c2.model_dump_json()
        assert re.fullmatch(_ISO_UTC, c2.referencia_iso)
        assert set(c2.model_dump()) == {"seccion", "nf", "reminder_id", "referencia_iso"}
