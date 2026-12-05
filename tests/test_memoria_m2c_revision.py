"""M2-C · correctivo: revisión lógica de invalidación, separada del corte.

Carrera reproducida por Pixel sobre `b606612` (+ docs `34fbfdc`): `cutoff_at`
es un MÁXIMO temporal, no una versión de invalidación. Compararlo antes y
después de recuperar no detecta una mutación confirmada cuyo instante es
igual o anterior al corte ya existente: A se olvida con t1, B con t2 > t1,
B confirma primero (corte = t2) y A confirma después, durante la
recuperación; el corte sigue en t2 y el marcador antiguo de A se enviaba.

Dos conceptos separados:

- **Corte temporal** (`cutoff_at`): qué antigüedad se excluye del contexto.
  Su semántica no cambia.
- **Revisión de invalidación** (`revision`): sube en 1, en la MISMA sentencia
  y transacción que avanza el corte, con cada mutación confirmada que
  invalida contexto (olvido, corrección, restauración), aunque su instante
  sea igual o anterior al corte. Una transacción revertida, un conflicto o un
  olvido que no borra nada no la mueven.

`ConversationService` lee corte y revisión en UNA sentencia antes de cargar
el contexto reutilizable, y la revisión otra vez tras recuperar. Si cambió,
descarta en ese turno lo que no puede certificar: recuerdos, historial,
resumen y notas working. No borra nada guardado ni el mensaje actual.

Clases: `TestRegresiones` usa solo API del padre (falla allí por CONDUCTA);
`TestAceptacionRevision` usa la API nueva (allí no existe: aceptación, no
regresión); `TestControles` pasa en los dos. Compuertas deterministas con
eventos de asyncio; sin esperas ni SQL directo para fabricar la carrera.
"""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import timedelta
from pathlib import Path

import pytest

from test_memoria_m2c_aceptacion import BASE, DIGEST, Arnes, tras
from test_memoria_m2c_invalidacion import MARCA, conversacion, peticion

from asuna.core.memory.models import MemoryAccessContext, MemoryConflictError
from asuna.core.memory.retrieval import MemoryRetrievalService
from asuna.core.memory.service import MemoryService
from asuna.memory.store import WorkingMemoryService
from asuna.storage.db import Database
from asuna.storage.migrations_runner import apply_migrations
from asuna.storage.repos import memories as repo_memorias
from asuna.storage.repos.context_cutoff import ContextCutoffRepo
from asuna.storage.repos.memories import MemoriesRepo
from asuna.storage.repos.memory_exclusions import MemoryExclusionsRepo
from asuna.storage.repos.memory_records import MemoryRecordsRepo
from asuna.storage.repos.memory_selections import MemorySelectionsRepo
from asuna.storage.repos.proposal_reservations import ProposalReservationsRepo
from asuna.storage.timefmt import to_utc_iso

T1 = BASE + timedelta(minutes=10)
T2 = BASE + timedelta(minutes=20)
T3 = BASE + timedelta(hours=1)
PREGUNTA = "¿pongo jazz hoy?"


def solo_en_el_mensaje_actual(provider, actual: str) -> None:  # noqa: ANN001
    """El marcador aparece ÚNICAMENTE en el mensaje actual del usuario (último), ni
    en system ni en ningún otro mensaje de la petición real."""
    request = provider.captured_requests[-1]
    assert MARCA not in request.system
    con_marca = [m.content for m in request.messages if MARCA in m.content]
    assert con_marca == ([actual] if MARCA in actual else [])
    assert request.messages[-1].content == actual


async def durante_la_recuperacion(recuperacion: MemoryRetrievalService, accion) -> None:  # noqa: ANN001
    """Compuerta: la acción termina (confirma) justo después de que M1 lea sus
    filas y antes de devolverlas al recuperador."""
    tras(recuperacion._memories, "find_active_by_terms", accion)  # noqa: SLF001


# ---------------------------------------------------------------------------
# 1 · Regresiones: solo API del padre; fallan allí por conducta
# ---------------------------------------------------------------------------


class TestRegresiones:
    async def test_olvido_en_t1_confirmado_despues_de_otro_en_t2(self, tmp_path: Path) -> None:
        """La secuencia de Pixel: A(t1) → B(t2), confirmación B → A, reloj
        siempre creciente, cuota llena (`max_retrieved=1`) y lector M2-C."""
        async with Arnes(tmp_path, max_retrieved=1) as h:
            a = await h.recuerdo(f"me gusta el jazz del sabado {MARCA}")
            b = await h.recuerdo("la tienda de discos de la esquina")
            eventos: list[str] = []
            capturado, liberar = asyncio.Event(), asyncio.Event()
            original = h.memorias._memories.forget_one  # noqa: SLF001

            async def forget_one(owner_id, memory_id, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003, ANN202
                if memory_id == a:
                    eventos.append("inicio A (t1 ya capturado)")
                    capturado.set()
                    await liberar.wait()
                resultado = await original(owner_id, memory_id, *args, **kwargs)
                eventos.append(f"confirma {'A' if memory_id == a else 'B'}")
                return resultado

            h.memorias._memories.forget_one = forget_one  # noqa: SLF001
            h.clock.m = T1
            olvido_a = asyncio.ensure_future(h.memorias.forget_by_id(a))
            await capturado.wait()
            h.clock.m = T2
            eventos.append("inicio B")
            await h.memorias.forget_by_id(b)
            corte_antes = await ContextCutoffRepo(h.db).get("max")

            async def liberar_y_esperar() -> None:
                liberar.set()
                await olvido_a

            await durante_la_recuperacion(h.recuperacion, liberar_y_esperar)
            conv, provider = conversacion(h, tmp_path)
            await conv.handle("s1", PREGUNTA, now=T3)

            assert eventos == ["inicio A (t1 ya capturado)", "inicio B", "confirma B", "confirma A"]
            assert T1 < T2 < T3
            assert await h.db.fetch_one("SELECT id FROM memories WHERE id = ?", (a,)) is None
            assert await ContextCutoffRepo(h.db).get("max") == corte_antes == T2
            assert provider.call_count == 1
            solo_en_el_mensaje_actual(provider, PREGUNTA)  # el marcador antiguo NO se envía

    async def test_dos_invalidaciones_con_el_mismo_instante(self, tmp_path: Path) -> None:
        # Cuota llena: sin instantánea, solo protege la frontera conversacional.
        async with Arnes(tmp_path, max_retrieved=1) as h:
            a = await h.recuerdo(f"me gusta el jazz del sabado {MARCA}")
            otro = await h.recuerdo("un recuerdo cualquiera")
            h.clock.m = T2
            await h.memorias.forget_by_id(otro)  # corte = T2
            await durante_la_recuperacion(h.recuperacion, lambda: h.memorias.forget_by_id(a))  # también T2
            conv, provider = conversacion(h, tmp_path)
            await conv.handle("s1", PREGUNTA, now=T3)
            solo_en_el_mensaje_actual(provider, PREGUNTA)

    async def test_correccion_real_con_instante_anterior(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path, max_retrieved=1) as h:
            a = await h.recuerdo(f"me gusta el jazz del sabado {MARCA}")
            otro = await h.recuerdo("un recuerdo cualquiera")
            h.clock.m = T2
            await h.memorias.forget_by_id(otro)

            async def corregir_en_t1() -> None:
                h.clock.m = T1
                await h.corregir(a, "me gusta el jazz del domingo")

            await durante_la_recuperacion(h.recuperacion, corregir_en_t1)
            conv, provider = conversacion(h, tmp_path)
            await conv.handle("s1", PREGUNTA, now=T3)
            solo_en_el_mensaje_actual(provider, PREGUNTA)
            assert "jazz del domingo" not in "\n".join(peticion(provider))  # tampoco se sustituye

    async def test_recuperacion_sin_expansion_de_enlaces(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a = await h.recuerdo(f"me gusta el jazz del sabado {MARCA}")
            otro = await h.recuerdo("un recuerdo cualquiera")
            h.clock.m = T2
            await h.memorias.forget_by_id(otro)
            m1 = MemoryRetrievalService(MemoriesRepo(h.db), h.crypto, DIGEST)

            async def olvidar_en_t1() -> None:
                h.clock.m = T1
                await h.memorias.forget_by_id(a)

            await durante_la_recuperacion(m1, olvidar_en_t1)
            conv, provider = conversacion(h, tmp_path, recuperacion=m1)
            await conv.handle("s1", PREGUNTA, now=T3)
            solo_en_el_mensaje_actual(provider, PREGUNTA)

    async def test_sin_candidatos_de_enlaces_tras_la_instantanea(self, tmp_path: Path) -> None:
        """A sin enlaces: el descubrimiento no deja candidatos y la instantánea
        lo ve intacto; el olvido (instante anterior al corte) confirma DESPUÉS
        de la instantánea y antes de la comprobación final."""
        async with Arnes(tmp_path) as h:
            a = await h.recuerdo(f"me gusta el jazz del sabado {MARCA}")
            otro = await h.recuerdo("un recuerdo cualquiera")
            h.clock.m = T2
            await h.memorias.forget_by_id(otro)

            async def olvidar_en_t1() -> None:
                h.clock.m = T1
                await h.memorias.forget_by_id(a)

            tras(h.lector, "snapshot", olvidar_en_t1)
            conv, provider = conversacion(h, tmp_path)
            await conv.handle("s1", PREGUNTA, now=T3)
            solo_en_el_mensaje_actual(provider, PREGUNTA)

    async def test_historial_resumen_y_working_precargados_no_reintroducen_el_marcador(self, tmp_path: Path) -> None:
        """Reaplicar una fecha que no cambió no basta: el olvido tiene un
        instante ANTERIOR al corte vigente, así que filtrar otra vez por el
        corte dejaría pasar el historial y la nota que llevan el marcador."""
        async with Arnes(tmp_path) as h:
            a = await h.recuerdo(f"me gusta el jazz del sabado {MARCA}")
            otro = await h.recuerdo("un recuerdo cualquiera")
            h.clock.m = BASE + timedelta(minutes=5)
            await h.memorias.forget_by_id(otro)  # corte = BASE+5
            conv, provider = conversacion(h, tmp_path, guion=[f"Anotado: {MARCA}.", "Vale."])
            await conv.handle("s1", f"apunta que {MARCA} va con el jazz", now=BASE + timedelta(minutes=30))
            await WorkingMemoryService(MemoryRecordsRepo(h.db), ttl_hours=36).remember(
                f"nota temporal {MARCA}", now=BASE + timedelta(minutes=40))

            async def olvidar_con_instante_anterior() -> None:
                h.clock.m = BASE + timedelta(minutes=1)
                await h.memorias.forget_by_id(a)

            await durante_la_recuperacion(h.recuperacion, olvidar_con_instante_anterior)
            actual = f"¿pongo jazz hoy? y lo de {MARCA}"
            await conv.handle("s1", actual, now=T3)
            solo_en_el_mensaje_actual(provider, actual)  # el mensaje actual se conserva
            assert provider.call_count == 2
            # La conversación guardada sigue intacta: no se borró nada.
            fila = await h.db.fetch_one("SELECT recent_turns FROM session_state WHERE session_id = 's1'")
            assert fila["recent_turns"].count(MARCA) >= 3


    async def test_la_lectura_inicial_precede_al_contexto_reutilizable(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            await h.recuerdo(f"me gusta el jazz del sabado {MARCA}")
            conv, provider = conversacion(h, tmp_path)
            sentencias: list[str] = []
            await h.db.run(lambda conn: conn.set_trace_callback(sentencias.append))
            await conv.handle("s1", PREGUNTA, now=T3)
            await h.db.run(lambda conn: conn.set_trace_callback(None))

            def primera(fragmento: str) -> int:
                return next(i for i, s in enumerate(sentencias) if fragmento in s)

            cortes = [i for i, s in enumerate(sentencias) if "FROM context_cutoffs" in s]
            assert len(cortes) == 2
            assert cortes[0] < primera("FROM session_state") and cortes[0] < primera("FROM memory_records")
            assert cortes[1] > primera("memory_terms")  # la final, tras recuperar


# ---------------------------------------------------------------------------
# 2 · Aceptación de la revisión (API nueva)
# ---------------------------------------------------------------------------


class TestAceptacionRevision:
    async def test_la_revision_sube_con_cada_invalidacion_aunque_el_instante_no_avance(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            repo = ContextCutoffRepo(h.db)
            assert (await repo.get_state("max")) == (None, 0)
            a, b, c = [await h.recuerdo(t) for t in ("uno jazz", "dos jazz", "tres jazz")]
            h.clock.m = T2
            await h.memorias.forget_by_id(a)
            assert await repo.get_state("max") == (T2, 1)
            await h.memorias.forget_by_id(b)            # mismo instante
            assert await repo.get_state("max") == (T2, 2)
            h.clock.m = T1
            await h.corregir(c, "tres jazz corregido")  # instante anterior
            assert await repo.get_state("max") == (T2, 3)

    async def test_corte_y_revision_en_una_sola_sentencia(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            sentencias: list[str] = []
            await h.db.run(lambda conn: conn.set_trace_callback(sentencias.append))
            await ContextCutoffRepo(h.db).get_state("max")
            await h.db.run(lambda conn: conn.set_trace_callback(None))
            leidas = [s for s in sentencias if "context_cutoffs" in s]
            assert len(leidas) == 1 and "cutoff_at" in leidas[0] and "revision" in leidas[0]

    async def test_rollback_conflicto_y_olvido_sin_cambios_no_mueven_la_revision(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        async with Arnes(tmp_path) as h:
            repo = ContextCutoffRepo(h.db)
            a = await h.recuerdo("uno jazz")
            b = await h.recuerdo("dos jazz")
            await h.memorias.forget_by_id(b)
            inicial = await repo.get_state("max")
            # Rollback: la transacción del olvido falla DESPUÉS de avanzar el corte.
            def falla(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
                raise sqlite3.OperationalError("fallo inyectado")

            monkeypatch.setattr(repo_memorias, "delete_links_by_endpoint_on_conn", falla)
            try:
                await h.memorias.forget_by_id(a)
            except sqlite3.OperationalError:
                pass
            monkeypatch.undo()
            assert await repo.get_state("max") == inicial
            assert await h.db.fetch_one("SELECT id FROM memories WHERE id = ?", (a,)) is not None
            # Conflicto: versión obsoleta.
            try:
                await h.memorias.forget(a, expected_version=99)
            except Exception:  # noqa: BLE001 - MemoryConflictError
                pass
            assert await repo.get_state("max") == inicial
            # Sin cambios reales: olvidos colectivos que no borran nada.
            from asuna.core.memory.models import CategoryGeneral

            assert await h.memorias.forget_category(CategoryGeneral.SALUD) == 0
            assert await h.memorias.forget_period(T3 + timedelta(days=30), T3 + timedelta(days=31)) == 0
            assert await repo.get_state("max") == inicial

    async def test_una_correccion_rechazada_por_conflicto_no_mueve_la_revision(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            repo = ContextCutoffRepo(h.db)
            a = await h.recuerdo("uno jazz")
            await h.memorias.propose_correction("s1", a, "uno jazz bis")
            await h.corregir(a, "uno jazz otro", session="s2")  # gana otra corrección
            tras_la_primera = await repo.get_state("max")
            with pytest.raises(MemoryConflictError):
                r = await h.memorias.confirm("s1")
                if r.kind == "reinforced_needed":
                    await h.memorias.confirm("s1")
            assert await repo.get_state("max") == tras_la_primera

    async def test_aislamiento_por_propietario(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            repo = ContextCutoffRepo(h.db)
            ajeno = await h.recuerdo("el disco de Ana", owner="ana")
            ana = MemoryService(MemoriesRepo(h.db), MemoryExclusionsRepo(h.db), ProposalReservationsRepo(h.db),
                                h.crypto, DIGEST, owner_id="ana", selections=MemorySelectionsRepo(h.db),
                                clock=h.clock)
            await ana.forget_by_id(ajeno)
            assert (await repo.get_state("ana")).revision == 1
            assert await repo.get_state("max") == (None, 0)

    async def test_la_migracion_es_aditiva_y_conserva_bases_existentes(self, tmp_path: Path) -> None:
        import shutil

        from asuna.storage.migrations_runner import PACKAGED_MIGRATIONS_DIR

        previas = tmp_path / "hasta_0015"
        previas.mkdir()
        for p in sorted(PACKAGED_MIGRATIONS_DIR.glob("*.sql")):
            if int(p.name[:4]) <= 15:
                shutil.copy(p, previas / p.name)
        nuevas = tmp_path / "hasta_0018"
        shutil.copytree(previas, nuevas)
        for p in sorted(PACKAGED_MIGRATIONS_DIR.glob("*.sql")):
            if 16 <= int(p.name[:4]) <= 18:
                shutil.copy(p, nuevas / p.name)
        db = Database(tmp_path / "vieja.db")
        try:
            await apply_migrations(db, migrations_dir=previas)
            instante = to_utc_iso(BASE + timedelta(minutes=5))
            await db.execute("INSERT INTO context_cutoffs (owner_id, cutoff_at, updated_at)"
                             " VALUES ('max', ?, ?)", (instante, instante))
            assert await apply_migrations(db, migrations_dir=nuevas) == [
                "0016_revision_de_contexto.sql", "0017_memory_link_clarifications.sql",
                "0018_confirm_ledger_enlaces.sql"]
            estado = await ContextCutoffRepo(db).get_state("max")
            assert estado.revision == 0 and estado.cutoff_at == BASE + timedelta(minutes=5)
            await ContextCutoffRepo(db).advance("max", BASE)  # instante anterior: el corte no retrocede
            assert await ContextCutoffRepo(db).get_state("max") == (BASE + timedelta(minutes=5), 1)
        finally:
            await db.close()


# ---------------------------------------------------------------------------
# 3 · Controles: pasan en los dos árboles
# ---------------------------------------------------------------------------


class TestControles:
    async def test_sin_invalidacion_la_peticion_legitima_se_conserva(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a = await h.recuerdo(f"me gusta el jazz del sabado {MARCA}")
            conv, provider = conversacion(h, tmp_path, guion=["Hola.", "Vale."])
            await conv.handle("s1", "hola, hablemos de musica", now=BASE + timedelta(minutes=30))
            await WorkingMemoryService(MemoryRecordsRepo(h.db), ttl_hours=36).remember(
                "nota temporal de prueba", now=BASE + timedelta(minutes=40))
            await conv.handle("s1", PREGUNTA, now=T3)
            texto = "\n".join(peticion(provider))
            assert MARCA in texto and "hablemos de musica" in texto and "nota temporal de prueba" in texto

    async def test_una_invalidacion_de_otro_propietario_no_descarta_nada(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            await h.recuerdo(f"me gusta el jazz del sabado {MARCA}")
            ajeno = await h.recuerdo("el disco de Ana", owner="ana")
            ana = MemoryService(MemoriesRepo(h.db), MemoryExclusionsRepo(h.db), ProposalReservationsRepo(h.db),
                                h.crypto, DIGEST, owner_id="ana", selections=MemorySelectionsRepo(h.db),
                                clock=h.clock)
            await durante_la_recuperacion(h.recuperacion, lambda: ana.forget_by_id(ajeno))
            conv, provider = conversacion(h, tmp_path)
            await conv.handle("s1", PREGUNTA, now=T3)
            assert MARCA in "\n".join(peticion(provider))

    async def test_el_turno_siguiente_trae_el_recuerdo_independiente_valido(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a = await h.recuerdo(f"me gusta el jazz del sabado {MARCA}", minutos=2)
            c = await h.recuerdo("el jazz de los lunes", minutos=1)
            otro = await h.recuerdo("un recuerdo cualquiera")
            h.clock.m = T2
            await h.memorias.forget_by_id(otro)
            original = h.recuperacion._memories.find_active_by_terms  # noqa: SLF001

            async def olvidar_en_t1() -> None:
                h.clock.m = T1
                await h.memorias.forget_by_id(a)

            await durante_la_recuperacion(h.recuperacion, olvidar_en_t1)
            conv, provider = conversacion(h, tmp_path)
            await conv.handle("s1", PREGUNTA, now=T3)
            h.recuperacion._memories.find_active_by_terms = original  # noqa: SLF001
            await conv.handle("s2", PREGUNTA, now=T3 + timedelta(minutes=1))
            siguiente = "\n".join(peticion(provider))
            assert "el jazz de los lunes" in siguiente and MARCA not in siguiente
            assert await MemoryRetrievalService(MemoriesRepo(h.db), h.crypto, DIGEST).retrieve(
                MemoryAccessContext(owner_id="max"), "jazz") != ()
