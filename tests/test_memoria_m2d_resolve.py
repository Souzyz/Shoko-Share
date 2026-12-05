"""M2-D a · `MemoryService.resolve()` con la puerta de sensibilidad en SQL.

Hallazgo registrado desde M1 y reproducido aquí: `resolve()` pedía a SQL las
20 primeras coincidencias de término SIN la puerta de sensibilidad y filtraba
`allowed` en Python DESPUÉS del límite. Con una puerta estrecha (la de los
enlaces: `everyday`/`personal`), 20 recuerdos prohibidos mejor ordenados
ocupaban el cupo y un permitido que sí coincidía desaparecía, o dos permitidos
parecían uno solo (una unicidad falsa que invitaría a no preguntar).

Es el mismo patrón que M1-A corrigió en la recuperación: los filtros elegibles
van en SQL, antes de `LIMIT`. Orden, límite, etiquetas y permisos no cambian,
y la ruta hoy alcanzable (las cuatro sensibilidades) queda idéntica.

`TestRegresiones` usa solo la API del padre y falla allí por CONDUCTA;
`TestControles` pasa en los dos.
"""

from __future__ import annotations

from pathlib import Path

from test_memoria_m2c_aceptacion import Arnes

from asuna.core.memory.models import AMBIENT_SENSITIVITIES, CategoryGeneral, Sensitivity
from asuna.storage.repos.memories import MemoriesRepo

AMBIENTAL = tuple(AMBIENT_SENSITIVITIES)
TODAS = tuple(Sensitivity)


async def prohibidos(h: Arnes, n: int, *, desde: int) -> list[str]:
    """`n` recuerdos privados que coinciden con «jazz», más RECIENTES que los
    permitidos: con el mismo número de coincidencias, SQL los ordena antes."""
    return [
        await h.recuerdo(f"jazz en la calle numero {i}", sensitivity=Sensitivity.PRIVATE,
                         category=CategoryGeneral.UBICACION, minutos=desde + i)
        for i in range(n)
    ]


# ---------------------------------------------------------------------------
# Regresiones: solo API del padre; fallan allí por conducta
# ---------------------------------------------------------------------------


class TestRegresiones:
    async def test_un_permitido_no_se_pierde_tras_veinte_prohibidos(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            permitido = await h.recuerdo("me gusta el jazz del sabado", minutos=0)
            await prohibidos(h, 20, desde=10)
            refs = await h.memorias.resolve("jazz", allowed=AMBIENTAL)
            assert [r.id for r in refs] == [permitido]

    async def test_dos_permitidos_no_parecen_uno(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            viejo = await h.recuerdo("el jazz del domingo", minutos=0)
            nuevo = await h.recuerdo("me gusta el jazz del sabado", minutos=1)
            await prohibidos(h, 19, desde=10)
            refs = await h.memorias.resolve("jazz", allowed=AMBIENTAL)
            # Con el filtro tras el límite quedaba UNO: parecía inequívoco.
            assert [r.id for r in refs] == [nuevo, viejo]


# ---------------------------------------------------------------------------
# Controles: pasan con y sin la corrección
# ---------------------------------------------------------------------------


class TestControles:
    async def test_con_las_cuatro_sensibilidades_nada_cambia(self, tmp_path: Path) -> None:
        """La única llamada alcanzable hoy (mostrar/corregir/olvidar) pasa las
        cuatro sensibilidades: mismas filas, mismo orden, mismas etiquetas."""
        async with Arnes(tmp_path) as h:
            ids = [await h.recuerdo("me gusta el jazz del sabado", minutos=0)]
            ids += await prohibidos(h, 3, desde=10)
            ids.append(await h.recuerdo("el jazz y la tienda de discos", minutos=20))
            refs = await h.memorias.resolve("jazz tienda", allowed=TODAS)
            terms = h.memorias._term_hmacs("jazz tienda")  # noqa: SLF001
            filas = await MemoriesRepo(h.db).find_active_by_terms("max", terms, limit=20)
            assert [r.id for r in refs] == [f.id for f in filas]
            etiquetas = {r.id: r.label for r in refs}
            assert etiquetas[ids[-1]] == "el jazz y la tienda de discos"
            assert etiquetas[ids[0]] == "me gusta el jazz del sabado"
            assert [etiquetas[i] for i in ids[1:4]] == ["(recuerdo de ubicacion)"] * 3

    async def test_orden_por_coincidencias_y_recencia(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            uno = await h.recuerdo("jazz", minutos=5)
            dos = await h.recuerdo("jazz del sabado en la tienda", minutos=0)
            tres = await h.recuerdo("jazz de noche", minutos=9)
            refs = await h.memorias.resolve("jazz tienda", allowed=AMBIENTAL)
            assert [r.id for r in refs] == [dos, tres, uno]

    async def test_el_limite_de_veinte_se_conserva(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            for i in range(21):
                await h.recuerdo(f"jazz numero {i}", minutos=i)
            refs = await h.memorias.resolve("jazz", allowed=AMBIENTAL)
            assert len(refs) == 20

    async def test_sin_sensibilidades_permitidas_no_hay_candidatos(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            await h.recuerdo("me gusta el jazz del sabado")
            assert await h.memorias.resolve("jazz", allowed=()) == []

    async def test_lo_prohibido_nunca_se_descifra(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            permitido = await h.recuerdo("me gusta el jazz del sabado")
            await prohibidos(h, 3, desde=10)
            h.descifrados.reiniciar()
            refs = await h.memorias.resolve("jazz", allowed=AMBIENTAL)
            assert [r.id for r in refs] == [permitido]
            assert h.descifrados.recuerdos == [permitido]


# ---------------------------------------------------------------------------
# Aceptación (M2-D d): todas las palabras de la referencia, en SQL
# ---------------------------------------------------------------------------


class TestTodasLasPalabras:
    """Para señalar UNO de sus recuerdos, el usuario añade palabras. Con «basta una»,
    «clases guitarra» seguía encontrando todo lo que dice «clases» y la
    ambigüedad no se podía deshacer. Opción nueva (API nueva: aceptación, no
    regresión); sin ella la conducta es la de siempre."""

    async def test_solo_los_que_tienen_todas(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            guitarra = await h.recuerdo("clases de guitarra los martes")
            await h.recuerdo("clases de ingles en la mañana")
            refs = await h.memorias.resolve("clases guitarra", allowed=AMBIENTAL, require_all_terms=True)
            assert [r.id for r in refs] == [guitarra]

    async def test_sin_la_opcion_basta_una(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            guitarra = await h.recuerdo("clases de guitarra los martes")
            ingles = await h.recuerdo("clases de ingles en la mañana")
            refs = await h.memorias.resolve("clases guitarra", allowed=AMBIENTAL)
            assert [r.id for r in refs] == [guitarra, ingles]

    async def test_el_filtro_va_antes_del_limite(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            viejo = await h.recuerdo("clases de guitarra los martes", minutos=0)
            for i in range(25):
                await h.recuerdo(f"clases numero {i}", minutos=10 + i)
            refs = await h.memorias.resolve("clases guitarra", allowed=AMBIENTAL, require_all_terms=True)
            assert [r.id for r in refs] == [viejo]

    async def test_la_puerta_sigue_aplicando(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            await h.recuerdo("clases de guitarra cerca de mi casa", sensitivity=Sensitivity.PRIVATE,
                             category=CategoryGeneral.UBICACION)
            refs = await h.memorias.resolve("clases guitarra", allowed=AMBIENTAL, require_all_terms=True)
            assert refs == []

    async def test_un_termino_repetido_no_simula_otro(self, tmp_path: Path) -> None:
        """Alteración del almacenamiento: dos filas del MISMO término en un
        recuerdo no cuentan como dos términos distintos."""
        async with Arnes(tmp_path) as h:
            falso = await h.recuerdo("clases")
            await h.db.execute(
                "INSERT INTO memory_terms (id, owner_id, memory_id, term_hmac)"
                " SELECT 'dup', owner_id, memory_id, term_hmac FROM memory_terms WHERE memory_id = ?",
                (falso,))
            refs = await h.memorias.resolve("clases guitarra", allowed=AMBIENTAL, require_all_terms=True)
            assert refs == []
