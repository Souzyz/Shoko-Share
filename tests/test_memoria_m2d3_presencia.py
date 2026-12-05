"""M2-D3 c · recordar no empuja la presencia; ejecutar sí.

La comparación NO congela `ultimo_impulso` ni `origen` de forma absoluta: el
decaimiento legítimo los mueve. Se compara el turno de recuperación con un
turno EQUIVALENTE —mismo estado de partida, mismo instante, mismo texto— sin
evidencia de ejecución nueva, y se exige que el efecto sea idéntico. Los
controles simétricos comprueban que una ejecución de verdad sí produce su
impulso, de modo que la comparación no es vacua.

Dos umbrales del motor mandan en los instantes elegidos:
`PERMANENCIA_MIN_S` (6 s desde la corrección de uso real) y `DECAIMIENTO_S` (600 s por
escalón). Como la ventana del ledger dura lo mismo que el TTL de propuesta
(600 s), un escalón de decaimiento solo cae dentro de la ventana si el último
impulso es ANTERIOR a la confirmación; ese caso se construye a propósito.

Regresión: hasta `2cb7122` repetir «sí» devolvía la MISMA evidencia por el
canal de ejecución y la presencia subía una vez por repetición. Falla en el
padre por conducta.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

import pytest

from test_memoria_m2c_aceptacion import Arnes
from test_memoria_m2d_conversacion import conversacion, decir

from asuna.core.conversation import PresenciaCompartida, RutaLocal, _tono_de_ruta
from asuna.core.memory.models import MemoryActionKind
from asuna.core.presence.engine import DECAIMIENTO_S, PERMANENCIA_MIN_S
from asuna.core.presence.models import PresenceMode, PresenceState, TurnTone
from asuna.core.session import SessionService
from asuna.storage.repos.session_state import SessionStateRepo

CAFE = "Recuerda que me gusta el café de olla"
GIMNASIO = "Recuerda que los martes voy al gimnasio"
PERMANENCIA = timedelta(seconds=PERMANENCIA_MIN_S)
DECAIMIENTO = timedelta(seconds=DECAIMIENTO_S)


async def equivalente(
    inicial: PresenceState, texto: str, instante: datetime, *, ejecuta: bool
) -> PresenceState:
    """Un turno normal desde el MISMO estado, en el MISMO instante y con el
    MISMO texto; `ejecuta` dice si hubo evidencia de ejecución nueva."""
    otra = PresenciaCompartida(inicial=inicial)
    turno = otra.preparar(texto, instante)
    await otra.confirmar(turno, accion_confirmada=ejecuta)
    return otra.leer(instante)


class TestRecordarNoEsEjecutar:
    @pytest.mark.parametrize("espera", [
        PERMANENCIA / 2,                             # dentro de la permanencia
        PERMANENCIA + timedelta(seconds=30),         # ya pasada la permanencia
        timedelta(seconds=560),                      # casi al final de la ventana
    ])
    async def test_el_turno_recuperado_equivale_a_uno_sin_ejecucion(
        self, espera: timedelta, tmp_path: Path
    ) -> None:
        async with Arnes(tmp_path) as h:
            conv, provider = conversacion(h, tmp_path)
            await decir(conv, h, CAFE)
            r1 = await decir(conv, h, "sí")
            assert [e.action_kind for e in r1.memory_evidence] == [
                MemoryActionKind.MEMORY_SAVED]

            h.clock.m += espera
            antes = conv.presencia.leer(h.clock.m)
            r2 = await decir(conv, h, "sí")

            # La evidencia se recuerda, no se ejecuta, y es LA MISMA.
            assert r2.memory_evidence == ()
            assert r2.historical_memory_evidence == (r1.memory_evidence[0],)
            assert r2.llm_called is False and provider.call_count == 0

            # Y su efecto sobre la presencia es el de un turno normal.
            assert conv.presencia.leer(h.clock.m) == await equivalente(
                antes, "sí", h.clock.m, ejecuta=False)

    async def test_una_ejecucion_si_produce_su_impulso(self, tmp_path: Path) -> None:
        """Control: pasada la permanencia, el mismo turno CON evidencia de
        ejecución da un estado distinto. La comparación no es vacua."""
        async with Arnes(tmp_path) as h:
            conv, _ = conversacion(h, tmp_path)
            await decir(conv, h, CAFE)
            await decir(conv, h, "sí")
            h.clock.m += PERMANENCIA + timedelta(seconds=30)
            antes = conv.presencia.leer(h.clock.m)
            sin_ejecucion = await equivalente(antes, "sí", h.clock.m, ejecuta=False)
            con_ejecucion = await equivalente(antes, "sí", h.clock.m, ejecuta=True)
            assert con_ejecucion != sin_ejecucion
            assert con_ejecucion.modo is PresenceMode.ALEGRIA_SUAVE
            # Guardar por primera vez ya expresa alegría; otra ejecución
            # refuerza y recordar no. No dependemos de la espera antigua.
            assert sin_ejecucion.modo is PresenceMode.ALEGRIA_SUAVE
            assert sin_ejecucion.intensidad == antes.intensidad == 1
            assert con_ejecucion.intensidad == antes.intensidad + 1

    async def test_repetir_muchas_veces_no_acumula(self, tmp_path: Path) -> None:
        """La regresión concreta: tres repeticiones subían la intensidad."""
        async with Arnes(tmp_path) as h:
            conv, _ = conversacion(h, tmp_path)
            await decir(conv, h, CAFE)
            await decir(conv, h, "sí")
            for _ in range(3):
                h.clock.m += PERMANENCIA + timedelta(seconds=30)
                antes = conv.presencia.leer(h.clock.m)
                r = await decir(conv, h, "sí")
                assert r.memory_evidence == () and r.historical_memory_evidence
                assert conv.presencia.leer(h.clock.m) == await equivalente(
                    antes, "sí", h.clock.m, ejecuta=False)
            estado = conv.presencia.leer(h.clock.m)
            assert (estado.modo, estado.intensidad) == (PresenceMode.ALEGRIA_SUAVE, 1)

    async def test_una_ejecucion_nueva_en_la_conversacion_si_empuja(
        self, tmp_path: Path
    ) -> None:
        """La ruta de ejecución conserva su conducta: guardar OTRO recuerdo de
        verdad sí produce el impulso."""
        async with Arnes(tmp_path) as h:
            conv, _ = conversacion(h, tmp_path)
            await decir(conv, h, CAFE)
            await decir(conv, h, "sí")
            h.clock.m += PERMANENCIA + timedelta(seconds=30)
            await decir(conv, h, GIMNASIO)
            antes = conv.presencia.leer(h.clock.m)
            r = await decir(conv, h, "sí")
            assert [e.action_kind for e in r.memory_evidence] == [
                MemoryActionKind.MEMORY_SAVED]
            ahora = conv.presencia.leer(h.clock.m)
            assert ahora == await equivalente(antes, "sí", h.clock.m, ejecuta=True)
            assert ahora != await equivalente(antes, "sí", h.clock.m, ejecuta=False)
            assert ahora.modo is PresenceMode.ALEGRIA_SUAVE


class TestAlrededorDelDecaimiento:
    """Un escalón de decaimiento cae dentro de la ventana solo si el último
    impulso es anterior a la confirmación. Se construye así a propósito para
    comprobar los dos lados del umbral."""

    async def _preparar(self, h: Arnes, tmp_path: Path):  # noqa: ANN202
        conv, _ = conversacion(h, tmp_path, guion=["Ahí voy."] * 4)
        await decir(conv, h, "hola")                       # inicializa la presencia
        h.clock.m += PERMANENCIA + timedelta(seconds=1)
        await decir(conv, h, "¡lo logré, terminé el proyecto!")   # impulso textual
        impulso = h.clock.m
        estado = conv.presencia.leer(h.clock.m)
        assert estado.intensidad >= 1 and estado.ultimo_impulso == impulso
        # La confirmación debe caer DENTRO de la permanencia del entusiasmo
        # para no sustituir su impulso; 30 s ya no es dentro del umbral nuevo.
        h.clock.m += PERMANENCIA / 2
        await decir(conv, h, CAFE)
        r = await decir(conv, h, "sí")                     # abre la ventana
        assert r.memory_evidence
        assert conv.presencia.leer(h.clock.m).ultimo_impulso == impulso
        return conv, impulso

    @pytest.mark.parametrize("lado", ["antes", "despues"])
    async def test_el_turno_recuperado_decae_como_uno_normal(
        self, lado: str, tmp_path: Path
    ) -> None:
        async with Arnes(tmp_path) as h:
            conv, impulso = await self._preparar(h, tmp_path)
            objetivo = impulso + DECAIMIENTO + (
                timedelta(seconds=-30) if lado == "antes" else timedelta(seconds=1))
            assert objetivo > h.clock.m
            h.clock.m = objetivo
            antes = conv.presencia.leer(h.clock.m)
            if lado == "antes":
                assert antes.intensidad >= 1        # todavía no ha decaído
            r = await decir(conv, h, "sí")
            assert r.memory_evidence == () and r.historical_memory_evidence
            # El decaimiento legítimo ocurre igual que en un turno normal.
            assert conv.presencia.leer(h.clock.m) == await equivalente(
                antes, "sí", h.clock.m, ejecuta=False)

    async def test_pasado_el_umbral_la_intensidad_baja(self, tmp_path: Path) -> None:
        """Comprueba que el lado «después» no es el mismo estado: el
        decaimiento se aplica de verdad, y recordar no lo impide."""
        async with Arnes(tmp_path) as h:
            conv, impulso = await self._preparar(h, tmp_path)
            h.clock.m = impulso + DECAIMIENTO - timedelta(seconds=30)
            antes = conv.presencia.leer(h.clock.m)
            h.clock.m = impulso + DECAIMIENTO + timedelta(seconds=1)
            r = await decir(conv, h, "sí")
            assert r.historical_memory_evidence
            despues = conv.presencia.leer(h.clock.m)
            assert despues.intensidad < antes.intensidad


class TestTonoYMarcador:
    async def test_el_turno_recuperado_no_lleva_tono_de_guardado(
        self, tmp_path: Path
    ) -> None:
        """`_tono_de_ruta` deriva `GUARDA` de la evidencia de EJECUCIÓN. Con el
        canal histórico, el turno recuperado toma el tono base de la ruta."""
        async with Arnes(tmp_path) as h:
            conv, _ = conversacion(h, tmp_path)
            await decir(conv, h, CAFE)
            r1 = await decir(conv, h, "sí")
            h.clock.m += timedelta(seconds=30)
            r2 = await decir(conv, h, "sí")
            assert _tono_de_ruta(RutaLocal.MEMORIA, r1.memory_evidence, ()) is TurnTone.GUARDA
            assert _tono_de_ruta(RutaLocal.MEMORIA, r2.memory_evidence, ()) is TurnTone.CONFIRMA
            assert r2.historical_memory_evidence  # la evidencia sigue ahí, en su canal

    async def test_el_turno_recuperado_se_persiste(self, tmp_path: Path) -> None:
        """«Solo lectura» se refiere a la operación y su registro: la
        conversación registra el turno como cualquier otro."""
        async with Arnes(tmp_path) as h:
            conv, _ = conversacion(h, tmp_path)
            await decir(conv, h, CAFE)
            await decir(conv, h, "sí")
            antes = len((await SessionService(SessionStateRepo(h.db)).load("s1")).turns)
            h.clock.m += timedelta(seconds=30)
            r = await decir(conv, h, "sí")
            assert r.persisted
            snap = await SessionService(SessionStateRepo(h.db)).load("s1")
            assert len(snap.turns) == antes + 2  # el turno del usuario y la respuesta
            # Marcador genérico: este turno no guardó nada.
            assert snap.turns[-1].content == "[operación de memoria: interacción]"
