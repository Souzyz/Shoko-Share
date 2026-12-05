"""M2-C · correctivo: una invalidación detectada durante el turno no llega al
proveedor.

Bloqueo reproducido por Pixel sobre `7425dd5`: el contenido antiguo de un
directo llegaba al proveedor aunque la instantánea de la expansión ya hubiera
detectado que se olvidó o se corrigió.

**Decisión del usuario para este correctivo:** excepción a la conservación de M1.
Cuando una lectura posterior detecta que un recuerdo seleccionado fue
olvidado, corregido o dejó de estar autorizado, no se conserva su contenido
antiguo por paridad. La conservación de M1 sigue siendo obligatoria en los
casos estables.

Dos capas, ambas probadas con la petición real (`FakeProvider`):

- **Recuperación.** La instantánea corre siempre que corrió el descubrimiento
  y revalida TODOS los directos seleccionados (versión, sobre, puerta del
  turno y categoría). El que no esté intacto se retira, con todo relacionado
  que dependa de él. No se sustituye por su versión nueva: se omite en este
  turno. Los directos que siguen válidos conservan su orden.
- **Frontera con `ConversationService`.** En `b606612` se comparaba el corte
  antes y después de recuperar. Desde el correctivo siguiente se compara la
  **revisión de invalidación** (ver `test_memoria_m2c_revision.py`): si
  cambió, se descartan en ese turno los recuerdos, el historial, el resumen
  y las notas working. Sin reintentos. El mensaje actual del usuario no se toca.
  Estas pruebas siguen valiendo con el mecanismo nuevo.

Compuertas deterministas: la otra operación termina justo después de
`discover` y antes de `snapshot`, o justo después de la lectura de M1.
Datos ficticios, clave efímera, bases desechables.
"""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

from test_memoria_m2c_aceptacion import (
    BASE,
    DIGEST,
    PERSONA_FILES,
    Arnes,
    ids,
    tras,
    via,
)

from asuna.core.conversation import ConversationService
from asuna.core.memory.capability import MemoryCapability
from asuna.core.memory.models import MemoryAccessContext
from asuna.core.memory.retrieval import MemoryRetrievalService
from asuna.core.scope_guard import ScopeGuard
from asuna.core.session import SessionService
from asuna.llm.gateway import LLMGateway
from asuna.llm.providers.fake import FakeProvider
from asuna.memory.store import WorkingMemoryService
from asuna.persona.loader import PersonaLoader
from asuna.storage.repos.context_cutoff import ContextCutoffRepo
from asuna.storage.repos.memories import MemoriesRepo
from asuna.storage.repos.memory_records import MemoryRecordsRepo
from asuna.storage.repos.session_state import SessionStateRepo

MARCA = "zafiro73"  # marcador ficticio del contenido ANTIGUO de A
NUEVO = "me gusta el jazz del domingo"
PRIVADO = "vivo en la calle Reforma 100 y oigo jazz"


def conversacion(h: Arnes, tmp_path: Path, *, recuperacion: MemoryRetrievalService | None = None,
                 guion: list[str] | None = None, nombre: str = "persona") -> tuple[ConversationService, FakeProvider]:
    persona = tmp_path / nombre
    persona.mkdir(exist_ok=True)
    for n, c in PERSONA_FILES.items():
        (persona / n).write_text(c, encoding="utf-8")
    provider = FakeProvider(script=guion, capture_requests=True)
    conv = ConversationService(
        persona_loader=PersonaLoader(persona), session=SessionService(SessionStateRepo(h.db)),
        working_memory=WorkingMemoryService(MemoryRecordsRepo(h.db), ttl_hours=36),
        gateway=LLMGateway(provider), scope_guard=ScopeGuard(),
        memories=MemoryCapability(h.memorias, "max"),
        memory_retrieval=recuperacion or h.recuperacion,
        cutoff_repo=ContextCutoffRepo(h.db), owner_id="max")
    return conv, provider


def peticion(provider: FakeProvider) -> list[str]:
    """System y cada mensaje de la ÚLTIMA petición real, en orden."""
    request = provider.captured_requests[-1]
    return [request.system, *[m.content for m in request.messages]]


def espiar_instantanea(h: Arnes) -> list:
    vistas: list = []
    original = h.lector.snapshot

    async def espiar(*args: object, **kwargs: object):  # noqa: ANN202
        resultado = await original(*args, **kwargs)
        vistas.append(resultado)
        return resultado

    h.lector.snapshot = espiar
    return vistas


async def par_con_marca(h: Arnes) -> tuple[str, str]:
    a = await h.recuerdo(f"me gusta el jazz del sabado {MARCA}")
    b = await h.recuerdo("la tienda de discos de la esquina")
    await h.enlazar_por_servicio(a, b)
    return a, b


async def con_independiente(h: Arnes) -> tuple[str, str, str, str]:
    """A (con la marca, más reciente) ↔ B y un directo independiente D2 ↔ E."""
    a = await h.recuerdo(f"me gusta el jazz del sabado {MARCA}", minutos=3)
    b = await h.recuerdo("la tienda de discos de la esquina")
    d2 = await h.recuerdo("el jazz de los lunes", minutos=2)
    e = await h.recuerdo("el vinilo rayado")
    await h.enlazar_por_servicio(a, b, "s-ab")
    await h.enlazar_por_servicio(d2, e, "s-de")
    return a, b, d2, e


INVALIDACIONES = {
    "olvido": lambda h, a: h.memorias.forget_by_id(a),
    "correccion": lambda h, a: h.corregir(a, NUEVO),
    "sensibilidad_no_permitida": lambda h, a: h.corregir(a, PRIVADO),
}


# ---------------------------------------------------------------------------
# 1 · Reproducción con la petición real (entre `discover` y `snapshot`)
# ---------------------------------------------------------------------------


class TestReproduccionPeticionReal:
    async def _turno(self, tmp_path: Path, tipo: str) -> tuple[Arnes, FakeProvider, list, str, str]:
        h = Arnes(tmp_path)
        await h.__aenter__()
        a, b = await par_con_marca(h)
        vistas = espiar_instantanea(h)
        self.descubrir_original = h.lector.discover
        tras(h.lector, "discover", lambda: INVALIDACIONES[tipo](h, a))
        conv, provider = conversacion(h, tmp_path)
        await conv.handle("s1", "¿pongo jazz hoy?", now=BASE + timedelta(hours=1))
        return h, provider, vistas, a, b

    async def test_olvido_del_directo(self, tmp_path: Path) -> None:
        h, provider, vistas, a, _ = await self._turno(tmp_path, "olvido")
        try:
            assert vistas and a not in vistas[-1].directs_intact  # la instantánea lo detectó
            texto = "\n".join(peticion(provider))
            assert MARCA not in texto                              # y ya no llega
            assert "la tienda de discos" not in texto              # ni lo que dependía de él
        finally:
            await h.__aexit__()

    async def test_correccion_del_directo(self, tmp_path: Path) -> None:
        h, provider, vistas, a, _ = await self._turno(tmp_path, "correccion")
        try:
            assert vistas and a not in vistas[-1].directs_intact
            texto = "\n".join(peticion(provider))
            assert MARCA not in texto          # la versión anterior no llega
            assert NUEVO not in texto          # ni se sustituye sin una selección válida
            assert "la tienda de discos" not in texto
            # El turno siguiente, sin carreras (compuerta retirada), selecciona
            # la versión nueva.
            h.lector.discover = self.descubrir_original
            conv, provider2 = conversacion(h, tmp_path, nombre="persona2")
            await conv.handle("s2", "¿pongo jazz hoy?", now=BASE + timedelta(hours=2))
            siguiente = "\n".join(peticion(provider2))
            assert NUEVO in siguiente and MARCA not in siguiente
            assert "la tienda de discos" not in siguiente  # su enlace quedó desactualizado
        finally:
            await h.__aexit__()

    async def test_cambio_a_sensibilidad_no_permitida(self, tmp_path: Path) -> None:
        h, provider, vistas, a, _ = await self._turno(tmp_path, "sensibilidad_no_permitida")
        try:
            assert vistas and a not in vistas[-1].directs_intact
            texto = "\n".join(peticion(provider))
            assert MARCA not in texto and "Reforma" not in texto
            fila = await h.db.fetch_one("SELECT sensitivity FROM memories WHERE id = ?", (a,))
            assert fila["sensitivity"] not in ("everyday", "personal")
        finally:
            await h.__aexit__()


# ---------------------------------------------------------------------------
# 2 · Capa de recuperación: se retira el directo y lo que depende de él;
#     el independiente sigue, con su orden
# ---------------------------------------------------------------------------


class TestRecuperacion:
    async def _recuperar(self, tmp_path: Path, tipo: str) -> tuple[tuple, tuple[str, str, str, str], Arnes]:
        h = Arnes(tmp_path)
        await h.__aenter__()
        a, b, d2, e = await con_independiente(h)
        tras(h.lector, "discover", lambda: INVALIDACIONES[tipo](h, a))
        got = await h.recuperar("jazz")
        return got, (a, b, d2, e), h

    async def test_olvido(self, tmp_path: Path) -> None:
        got, (a, b, d2, e), h = await self._recuperar(tmp_path, "olvido")
        try:
            assert ids(got) == [d2, e] and via(got[1]) == d2
        finally:
            await h.__aexit__()

    async def test_correccion(self, tmp_path: Path) -> None:
        got, (a, b, d2, e), h = await self._recuperar(tmp_path, "correccion")
        try:
            assert ids(got) == [d2, e] and via(got[1]) == d2
            assert all(m.content != NUEVO for m in got)  # no se sustituye
        finally:
            await h.__aexit__()

    async def test_sensibilidad_no_permitida(self, tmp_path: Path) -> None:
        got, (a, b, d2, e), h = await self._recuperar(tmp_path, "sensibilidad_no_permitida")
        try:
            assert ids(got) == [d2, e] and via(got[1]) == d2
        finally:
            await h.__aexit__()

    async def test_deja_de_estar_autorizado_sin_cambiar_de_version(self, tmp_path: Path) -> None:
        """Alteración simulada del almacenamiento: la columna pasa a `private`
        con la misma versión y el mismo sobre. La puerta del turno, aplicada
        otra vez en la instantánea, lo detecta."""
        async with Arnes(tmp_path) as h:
            a, b, d2, e = await con_independiente(h)
            tras(h.lector, "discover", lambda: h.db.execute(
                "UPDATE memories SET sensitivity = 'private' WHERE id = ?", (a,)))
            got = await h.recuperar("jazz")
            assert ids(got) == [d2, e]

    async def test_el_olvido_tras_la_lectura_de_m1_tambien_lo_retira(self, tmp_path: Path) -> None:
        """Olvido justo después de la lectura de M1: el descubrimiento ya no
        encuentra enlaces de A, pero la instantánea corre igual y lo revalida."""
        async with Arnes(tmp_path) as h:
            a, b, d2, e = await con_independiente(h)
            tras(h.recuperacion._memories, "find_active_by_terms", lambda: h.memorias.forget_by_id(a))
            got = await h.recuperar("jazz")
            assert ids(got) == [d2, e]


# ---------------------------------------------------------------------------
# 3 · Frontera con ConversationService
# ---------------------------------------------------------------------------


class TestFronteraConversacion:
    async def test_un_directo_independiente_valido_se_omite_este_turno_y_vuelve(self, tmp_path: Path) -> None:
        """El corte avanzó durante la recuperación: el lote se descarta entero
        (no se sabe qué recuerdo cambió), incluido el directo D2 que sigue
        siendo válido. El turno siguiente, sin carreras, lo trae de nuevo."""
        async with Arnes(tmp_path) as h:
            a, b, d2, e = await con_independiente(h)
            original = h.lector.discover
            tras(h.lector, "discover", lambda: h.memorias.forget_by_id(a))
            conv, provider = conversacion(h, tmp_path)
            await conv.handle("s1", "¿pongo jazz hoy?", now=BASE + timedelta(hours=1))
            texto = "\n".join(peticion(provider))
            assert MARCA not in texto and "[recuerdos]" not in texto
            h.lector.discover = original
            await conv.handle("s2", "¿pongo jazz hoy?", now=BASE + timedelta(hours=2))
            siguiente = "\n".join(peticion(provider))
            assert "el jazz de los lunes" in siguiente and "el vinilo rayado" in siguiente
            assert MARCA not in siguiente

    async def test_historial_y_working_previos_no_reintroducen_el_dato(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a, _ = await par_con_marca(h)
            conv, provider = conversacion(h, tmp_path, guion=[f"Anotado: {MARCA}.", "Vale."])
            # Turno previo: el usuario y la respuesta mencionan la marca.
            await conv.handle("s1", f"apunta que {MARCA} va con el jazz", now=BASE + timedelta(minutes=30))
            # Nota working previa con la marca.
            await WorkingMemoryService(MemoryRecordsRepo(h.db), ttl_hours=36).remember(
                f"nota temporal {MARCA}", now=BASE + timedelta(minutes=40))

            async def olvidar_durante_la_recuperacion() -> None:
                h.clock.m = BASE + timedelta(minutes=59)  # el olvido ocurre durante este turno
                await h.memorias.forget_by_id(a)

            tras(h.lector, "discover", olvidar_durante_la_recuperacion)
            actual = f"¿pongo jazz hoy? y lo de {MARCA}"
            await conv.handle("s1", actual, now=BASE + timedelta(hours=1))
            partes = peticion(provider)
            con_marca = [p for p in partes if MARCA in p]
            # Solo el mensaje ACTUAL del usuario lleva la marca: ni el recuerdo, ni el
            # historial ni la nota working anteriores la reintroducen.
            assert con_marca == [actual]
            assert partes[-1] == actual
            assert "[recuerdos]" not in "\n".join(partes)

    async def test_el_camino_m1_sin_lector_tambien_queda_cubierto(self, tmp_path: Path) -> None:
        """Defecto HEREDADO de M1 (sin lectura posterior en la recuperación): el
        olvido llega tras la lectura de M1. La comprobación final de la
        frontera descarta el lote."""
        async with Arnes(tmp_path) as h:
            a, _ = await par_con_marca(h)
            m1 = MemoryRetrievalService(MemoriesRepo(h.db), h.crypto, DIGEST, max_retrieved=6,
                                        max_retrieval_chars=1500)
            tras(m1._memories, "find_active_by_terms", lambda: h.memorias.forget_by_id(a))
            conv, provider = conversacion(h, tmp_path, recuperacion=m1)
            await conv.handle("s1", "¿pongo jazz hoy?", now=BASE + timedelta(hours=1))
            assert MARCA not in "\n".join(peticion(provider))

    async def test_control_un_olvido_anterior_al_turno_no_descarta_nada(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a, b = await par_con_marca(h)
            otro = await h.recuerdo("un recuerdo cualquiera")
            await h.memorias.forget_by_id(otro)  # el corte avanza ANTES del turno
            conv, provider = conversacion(h, tmp_path)
            await conv.handle("s1", "¿pongo jazz hoy?", now=BASE + timedelta(hours=1))
            texto = "\n".join(peticion(provider))
            assert MARCA in texto and f"via=relacionado_con:{a}" in texto

    async def test_control_m1_estable_sin_cambios_de_corte(self, tmp_path: Path) -> None:
        async with Arnes(tmp_path) as h:
            a, b = await par_con_marca(h)
            conv, provider = conversacion(h, tmp_path)
            await conv.handle("s1", "¿pongo jazz hoy?", now=BASE + timedelta(hours=1))
            texto = "\n".join(peticion(provider))
            assert MARCA in texto and f"id={b} via=relacionado_con:{a}" in texto
            assert await MemoryRetrievalService(
                MemoriesRepo(h.db), h.crypto, DIGEST).retrieve(
                    MemoryAccessContext(owner_id="max"), "jazz") != ()
