"""M2-D3 correctivo · la recuperación invalidada durante la respuesta.

Regresiones que fallan sobre `1b15d75` **por conducta** (toda la API que usan
ya existe allí).

El defecto no es ejecutar dos veces: es responder con una recuperación que
una interacción nueva ya invalidó antes de que terminaran las
comprobaciones. La lectura del estado del enlace ocurre DESPUÉS de leer el
registro, así que entre las dos cabe una creación, un olvido o una
desvinculación que dejan la recuperación sin base.

Las compuertas fuerzan ese orden exacto (`tras`, del arnés de M2-C): la otra
operación termina justo después del método interceptado, no «a la vez».
"""

from __future__ import annotations

from pathlib import Path

import pytest

from test_memoria_m2c_aceptacion import Arnes, tras
from test_memoria_m2d_conversacion import ORDEN, conversacion, decir, dos_recuerdos

from asuna.core.memory.models import MemoryCandidate, MemoryClass, ProvenanceKind

CAFE = "me gusta el cafe de olla"


async def ledger(h: Arnes, sesion: str = "s1") -> tuple | None:
    fila = await h.db.fetch_one(
        "SELECT action_kind, action_id FROM memory_confirm_ledger WHERE session_id = ?",
        (sesion,))
    return None if fila is None else tuple(fila)


async def cuenta(h: Arnes, tabla: str, estado: str) -> int:
    fila = await h.db.fetch_one(
        f"SELECT COUNT(*) FROM {tabla} WHERE status = ?", (estado,))  # noqa: S608
    return int(fila[0])


async def enlazado(h: Arnes, tmp_path: Path):  # noqa: ANN201
    conv, provider = conversacion(h, tmp_path)
    await decir(conv, h, ORDEN)
    r = await decir(conv, h, "sí")
    assert r.memory_evidence and await ledger(h) is not None
    return conv, provider, r.memory_evidence[0]


class TestRecuperacionInvalidadaDuranteLaRespuesta:
    async def test_una_propuesta_nueva_entre_leer_el_registro_y_el_estado(
        self, tmp_path: Path
    ) -> None:
        """Compuerta justo después de `link_state`: la creación tiene éxito,
        deja una interacción pendiente y borra el ledger. La respuesta no
        puede ser la recuperación que esa creación acaba de invalidar."""
        async with Arnes(tmp_path) as h:
            await dos_recuerdos(h)
            conv, provider, evidencia = await enlazado(h, tmp_path)
            hecho = {"veces": 0}

            async def crear_propuesta() -> None:
                if hecho["veces"]:
                    return
                hecho["veces"] += 1
                await h.memorias.propose("s1", MemoryCandidate(
                    content=CAFE, memory_class=MemoryClass.PREFERENCE,
                    provenance_kind=ProvenanceKind.EXPLICIT_REQUEST))
                # La creación se consumó y cerró la ventana.
                assert await ledger(h) is None
                assert await h.memorias.pending_outcome("s1") is not None

            tras(h.enlaces, "link_state", crear_propuesta)
            r = await decir(conv, h, "sí")

            assert hecho["veces"] == 1  # la compuerta se ejecutó
            # Ni evidencia histórica de lo anterior…
            assert r.historical_memory_evidence == ()
            assert "ya los relacioné" not in r.text
            # …ni se reutiliza ese «sí» para confirmar la propuesta nueva.
            assert r.memory_evidence == ()
            assert await cuenta(h, "memories", "proposed") == 1
            assert await h.memorias.pending_outcome("s1") is not None
            assert evidencia  # la operación anterior sí ocurrió, en su turno

    @pytest.mark.parametrize("modo", ["olvido", "desvinculacion"])
    async def test_el_registro_retirado_entre_las_dos_lecturas(
        self, modo: str, tmp_path: Path
    ) -> None:
        """Con el registro ya eliminado antes de la comprobación final, no se
        reproduce una confirmación histórica retirada."""
        async with Arnes(tmp_path) as h:
            _, b = await dos_recuerdos(h)
            conv, provider, evidencia = await enlazado(h, tmp_path)
            hecho = {"veces": 0}

            async def retirar() -> None:
                if hecho["veces"]:
                    return
                hecho["veces"] += 1
                if modo == "olvido":
                    await h.memorias.forget_by_id(b, session_id="otra")
                else:
                    await h.enlaces.unlink(evidencia.action_id)
                assert await ledger(h) is None

            tras(h.enlaces, "link_state", retirar)
            r = await decir(conv, h, "sí")

            assert hecho["veces"] == 1
            assert r.historical_memory_evidence == () and r.memory_evidence == ()
            assert "ya los relacioné" not in r.text
            assert await cuenta(h, "memory_links", "active") == 0  # nada recreado

    async def test_otra_confirmacion_del_mismo_tipo_entre_las_dos_lecturas(
        self, tmp_path: Path
    ) -> None:
        """No basta con que siga HABIENDO una fila: tiene que ser LA MISMA. En
        el intervalo se confirma otro enlace en la misma sesión, así que el
        registro existe pero es de otra operación."""
        async with Arnes(tmp_path) as h:
            await dos_recuerdos(h)
            c = await h.recuerdo("los martes voy al gimnasio")
            d = await h.recuerdo("mi clase de yoga es los jueves")
            conv, provider, evidencia = await enlazado(h, tmp_path)
            hecho = {"veces": 0}

            async def confirmar_otro_enlace() -> None:
                if hecho["veces"]:
                    return
                hecho["veces"] += 1
                await h.enlaces.propose("s1", c, d)
                otra = await h.enlaces.confirm("s1")
                assert otra.evidence is not None
                registro = await ledger(h)
                assert registro is not None and registro[1] != evidencia.action_id

            tras(h.enlaces, "link_state", confirmar_otro_enlace)
            r = await decir(conv, h, "sí")

            assert hecho["veces"] == 1
            # Hay registro, pero es de OTRA operación: no se recupera nada.
            assert r.historical_memory_evidence == () and r.memory_evidence == ()
            assert "ya los relacioné" not in r.text


class TestLaRecuperacionSinInterferencia:
    """Control: sin escritor concurrente, la misma ruta sí recupera. Sin esto,
    las pruebas de arriba pasarían aunque la recuperación nunca funcionara."""

    async def test_recupera_con_la_compuerta_inerte(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            await dos_recuerdos(h)
            conv, provider, evidencia = await enlazado(h, tmp_path)
            llamadas = {"n": 0}

            async def no_hacer_nada() -> None:
                llamadas["n"] += 1

            tras(h.enlaces, "link_state", no_hacer_nada)
            r = await decir(conv, h, "sí")
            assert llamadas["n"] == 1
            assert r.historical_memory_evidence == (evidencia,)
            assert r.text == "Sí, ya los relacioné hace un momento; la relación sigue ahí."
            assert r.memory_evidence == () and provider.call_count == 0
