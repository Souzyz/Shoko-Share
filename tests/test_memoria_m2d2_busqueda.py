"""M2-D2 b · búsqueda por palabras restringida a los candidatos mostrados.

En una aclaración, «la de guitarra» se busca SOLO entre los candidatos que el usuario
vio de ese lado. La restricción va en SQL (`m.id IN (...)`), junto a la puerta
de sensibilidad y a «todas las palabras», ANTES de `LIMIT`: si se filtrara
después, un término presente en más de 20 recuerdos dejaría fuera a uno
mostrado (un límite en Python no es un límite).

Funcionalidad NUEVA (aceptación): `within_ids`/`ids` no existen en el padre.
`TestControles` fija que la búsqueda sin restricción no cambia.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from test_memoria_m2c_aceptacion import Arnes

from asuna.core.memory.models import AMBIENT_SENSITIVITIES, CategoryGeneral, Sensitivity
from asuna.storage.repos.memories import MemoriesRepo, sql_active_by_terms

AMBIENTAL = tuple(AMBIENT_SENSITIVITIES)


async def veinticinco(h: Arnes) -> list[str]:
    """25 recuerdos con «guitarra»; los 5 más antiguos quedan en las
    posiciones 21-25 del orden (coincidencias, recencia)."""
    return [await h.recuerdo(f"guitarra numero {i}", minutos=i) for i in range(25)]


class TestRestriccionEnSQL:
    async def test_los_mostrados_no_se_pierden_tras_el_limite(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            ids = await veinticinco(h)
            mostrados = tuple(ids[:5])  # los más antiguos: posiciones 21-25
            sin_restriccion = await h.memorias.resolve(
                "guitarra", allowed=AMBIENTAL, require_all_terms=True)
            assert len(sin_restriccion) == 20
            # Filtrar después del límite los perdería todos:
            assert not {r.id for r in sin_restriccion} & set(mostrados)
            refs = await h.memorias.resolve(
                "guitarra", allowed=AMBIENTAL, require_all_terms=True, within_ids=mostrados)
            assert sorted(r.id for r in refs) == sorted(mostrados)

    async def test_fuera_de_los_ids_no_aparece(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a = await h.recuerdo("clases de guitarra los martes")
            b = await h.recuerdo("guitarra electrica del vecino")
            refs = await h.memorias.resolve(
                "guitarra", allowed=AMBIENTAL, require_all_terms=True, within_ids=(a,))
            assert [r.id for r in refs] == [a]
            assert b not in {r.id for r in refs}

    async def test_ids_vacios_no_devuelven_nada_sin_consultar(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            await h.recuerdo("clases de guitarra los martes")
            assert await h.memorias.resolve(
                "guitarra", allowed=AMBIENTAL, require_all_terms=True, within_ids=()) == []
            assert sql_active_by_terms("max", (b"t",), 20, ids=()) is None
            assert await MemoriesRepo(h.db).find_active_by_terms("max", (b"t",), ids=()) == []

    async def test_la_puerta_sigue_en_sql(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            privado = await h.recuerdo("guitarra en la casa de mi tio", sensitivity=Sensitivity.PRIVATE,
                                       category=CategoryGeneral.UBICACION)
            permitido = await h.recuerdo("clases de guitarra los martes")
            h.descifrados.reiniciar()
            refs = await h.memorias.resolve(
                "guitarra", allowed=AMBIENTAL, require_all_terms=True, within_ids=(privado, permitido))
            assert [r.id for r in refs] == [permitido]
            assert h.descifrados.recuerdos == [permitido]  # el privado no se descifra

    async def test_todas_las_palabras_sigue_aplicando(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a = await h.recuerdo("clases de guitarra los martes")
            b = await h.recuerdo("clases de ingles los jueves")
            refs = await h.memorias.resolve(
                "clases guitarra", allowed=AMBIENTAL, require_all_terms=True, within_ids=(a, b))
            assert [r.id for r in refs] == [a]

    async def test_otro_propietario_no_cuenta(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            ajeno = await h.recuerdo("clases de guitarra de ana", owner="ana")
            refs = await h.memorias.resolve(
                "guitarra", allowed=AMBIENTAL, require_all_terms=True, within_ids=(ajeno,))
            assert refs == []


class TestPlan:
    """Sobre una base poblada, la consulta restringida no recorre tablas ni
    crea índices automáticos (se fija la ausencia de recorrido, no un índice
    concreto: el planificador puede cambiar de tabla directora)."""

    async def _plan(self, h: Arnes, sql: str, params: tuple, *, analizar: bool) -> list[str]:
        def work(conn: sqlite3.Connection) -> list[str]:
            if analizar:
                conn.execute("ANALYZE")
            return [r["detail"] for r in conn.execute("EXPLAIN QUERY PLAN " + sql, params)]

        return await h.db.run(work)

    async def test_sin_recorrido_con_y_sin_estadisticas(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            ids = await veinticinco(h)
            for i in range(30):
                await h.recuerdo(f"piano y violin {i}", minutos=100 + i)
            terms = h.memorias._term_hmacs("guitarra")  # noqa: SLF001
            sql, params = sql_active_by_terms(
                "max", terms, 20, sensitivities=tuple(s.value for s in AMBIENTAL),
                min_distinct_terms=1, ids=tuple(ids[:5])) or ("", ())
            for analizar in (False, True):
                plan = await self._plan(h, sql, params, analizar=analizar)
                assert plan
                assert not any(line.startswith("SCAN") for line in plan), plan
                assert not any("AUTOMATIC" in line for line in plan), plan


class TestControles:
    async def test_sin_restriccion_la_consulta_no_cambia(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            ids = await veinticinco(h)
            refs = await h.memorias.resolve("guitarra", allowed=AMBIENTAL, require_all_terms=True)
            assert [r.id for r in refs] == list(reversed(ids))[:20]
            sql, _ = sql_active_by_terms("max", (b"t",), 20) or ("", ())
            assert "m.id IN" not in sql


class TestRepresentacion:
    async def test_la_referencia_no_muestra_id_ni_etiqueta(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            memoria = await h.recuerdo("clases de guitarra los martes")
            ref = (await h.memorias.resolve("guitarra", allowed=AMBIENTAL))[0]
            for texto in (repr(ref), str(ref)):
                assert memoria not in texto and "guitarra" not in texto
