"""Matriz adversarial del `StatusController` (C9.4): visibilidad, copy
cerrada byte-idéntica a la Rev 2, coalescing, última lectura buena, fallo
cerrado, parcialidad, cancelación/cierre y cero cifras en repr/logs."""

from __future__ import annotations

import asyncio

import pytest

from asuna.interfaces.desktop.controllers.status import (
    BANNER_FALLO,
    BANNER_PARCIAL,
    PIE_ACTUALIZADO,
    PIE_ULTIMA_LECTURA,
    RESUMEN_ATENCION,
    RESUMEN_CALMA,
    RESUMEN_CARGANDO,
    RESUMEN_SIN_CONEXION,
    StatusController,
    StatusSnapshot,
    StatusState,
)
from asuna.interfaces.presentation.dtos import (
    BudgetDTO,
    ProviderStatusDTO,
    StatusDTO,
)
from asuna.interfaces.presentation.events import EventBus, EventKind
from asuna.interfaces.presentation.runtime import (
    AvisosEstado,
    StatusCompleteness,
    VigilanciaEstado,
)


def dto(
    proveedor: str = "nube",
    disponibilidad: str = "disponible",
    vigilancia: VigilanciaEstado = VigilanciaEstado.ACTIVA,
    avisos: AvisosEstado = AvisosEstado.PREPARADOS,
    gasto: str = "permitido",
    completitud: StatusCompleteness = StatusCompleteness.COMPLETO,
    cifrado: bool = True,
    gastado_dia: str = "4.2",
    limite_dia: str = "30",
) -> StatusDTO:
    return StatusDTO(
        proveedor=ProviderStatusDTO(
            proveedor=proveedor, disponibilidad=disponibilidad
        ),
        presupuesto=BudgetDTO(
            estado=gasto, dia="2026-07-22", mes="2026-07",
            gastado_dia_mxn=gastado_dia, limite_dia_mxn=limite_dia,
            gastado_mes_mxn="58.7", limite_mes_mxn="300",
        ),
        cifrado_protegido=cifrado, runtime_local="no_disponible",
        vigilancia=vigilancia, avisos=avisos, completitud=completitud,
        zona_horaria="America/Mexico_City",
        consultado_iso="2026-07-22T18:00:00+00:00",
    )


class FakeView:
    def __init__(self) -> None:
        self.snapshots: list[StatusSnapshot] = []
        self.purges = 0

    def render(self, snapshot: StatusSnapshot) -> None:
        self.snapshots.append(snapshot)

    def purge(self) -> None:
        self.purges += 1

    @property
    def last(self) -> StatusSnapshot:
        return self.snapshots[-1]


class Tracker:
    def __init__(self) -> None:
        self.tasks: list[asyncio.Task] = []

    def spawn(self, coro):  # noqa: ANN001
        task = asyncio.ensure_future(coro)
        self.tasks.append(task)
        return task

    def all_done(self) -> bool:
        return all(t.done() for t in self.tasks)


class FakeFacade:
    def __init__(self, value: StatusDTO | None = None) -> None:
        self._events = EventBus()
        self.value = value if value is not None else dto()
        self.calls = 0
        self.gate: asyncio.Event | None = None
        self.raises: Exception | None = None
        # Lectura LENTA de cancelar: la primera cancelación no la mata; sigue
        # esperando la compuerta (simula I/O que tarda en morir, para probar
        # cierres genuinamente bloqueados drenando lecturas).
        self.slow_cancel = False

    @property
    def events(self) -> EventBus:
        return self._events

    async def get_status(self) -> StatusDTO:
        self.calls += 1
        if self.gate is not None:
            try:
                await self.gate.wait()
            except asyncio.CancelledError:
                if self.slow_cancel:
                    await asyncio.shield(self._wait_gate())
                raise
        if self.raises is not None:
            raise self.raises
        return self.value

    async def _wait_gate(self) -> None:
        assert self.gate is not None
        await self.gate.wait()


def build(f: FakeFacade):
    view = FakeView()
    tr = Tracker()
    ctrl = StatusController(f, view, tr.spawn)
    return ctrl, view, tr


async def drain(tr: Tracker, rounds: int = 10) -> None:
    for _ in range(rounds):
        await asyncio.sleep(0)


async def shown(f: FakeFacade):
    ctrl, view, tr = build(f)
    ctrl.start()
    ctrl.on_shown()
    await drain(tr)
    return ctrl, view, tr


class TestVisibility:
    async def test_arranca_oculto_sin_consultas(self) -> None:
        f = FakeFacade()
        ctrl, view, tr = build(f)
        ctrl.start()
        await drain(tr)
        assert f.calls == 0
        assert view.snapshots == []

    async def test_on_shown_una_carga_idempotente(self) -> None:
        f = FakeFacade()
        ctrl, view, tr = build(f)
        ctrl.start()
        ctrl.on_shown()
        ctrl.on_shown()
        await drain(tr)
        assert f.calls == 1
        assert view.last.contexto == RESUMEN_CALMA
        assert view.last.pie == PIE_ACTUALIZADO

    async def test_oculto_cero_consultas_y_purga(self) -> None:
        f = FakeFacade()
        ctrl, view, tr = await shown(f)
        ctrl.on_hidden()
        assert view.purges == 1
        antes = f.calls
        f.events.emit(EventKind.PROVIDER_AVAILABILITY_CHANGED)
        f.events.emit(EventKind.RUNTIME_STATE_CHANGED)
        f.events.emit(EventKind.REMINDERS_CHANGED)
        f.events.emit(EventKind.BUDGET_CHANGED)
        ctrl.refresh()
        await drain(tr)
        assert f.calls == antes
        renders = len(view.snapshots)
        await drain(tr)
        assert len(view.snapshots) == renders  # cero renders oculto


class TestCopyCerrada:
    async def _last(self, value: StatusDTO) -> StatusSnapshot:
        f = FakeFacade(value)
        _ctrl, view, _tr = await shown(f)
        return view.last

    async def test_calma_nube(self) -> None:
        snap = await self._last(dto())
        assert snap.contexto == RESUMEN_CALMA
        assert snap.banner is None
        assert [t.titulo for t in snap.tarjetas] == [
            "CONVERSACIÓN", "RECORDATORIOS Y AVISOS", "MEMORIA",
            "CUIDADO DEL GASTO",
        ]
        conv = snap.tarjetas[0]
        assert conv.frase == "Converso contigo a través de la nube."
        assert conv.metas == ("Respondió en nuestra última conversación.",)
        assert snap.tarjetas[1].frase == (
            "Vigilo tus recordatorios en esta computadora."
        )
        assert "Los avisos del sistema están preparados." in (
            snap.tarjetas[1].metas
        )
        assert snap.tarjetas[2].frase == (
            "Tus recuerdos están cifrados y protegidos en esta computadora."
        )
        assert snap.tarjetas[3].frase == (
            "Vamos bien: el uso de la nube está dentro de los límites que "
            "elegiste."
        )
        # Jamás disponibilidad en presente.
        todo = " ".join(
            [snap.contexto] + [t.frase for t in snap.tarjetas]
            + [m for t in snap.tarjetas for m in t.metas]
        )
        assert "Disponible ahora" not in todo
        assert "activos" not in todo

    async def test_local_ultima_senal(self) -> None:
        snap = await self._last(dto(proveedor="local"))
        assert snap.tarjetas[0].frase == (
            "Converso contigo desde esta computadora, sin salir de ella."
        )

    async def test_sin_conexion_nube(self) -> None:
        snap = await self._last(dto(disponibilidad="sin_conexion"))
        assert snap.contexto == RESUMEN_SIN_CONEXION
        assert snap.banner is None  # D sin banner
        assert snap.tarjetas[0].frase == (
            "No pude conectar con la nube en nuestro último intento."
        )

    async def test_local_sin_responder(self) -> None:
        snap = await self._last(
            dto(proveedor="local", disponibilidad="sin_conexion")
        )
        assert snap.tarjetas[0].frase == (
            "El modelo local no respondió en nuestro último intento."
        )
        assert snap.contexto == RESUMEN_SIN_CONEXION

    async def test_nube_no_disponible_o1(self) -> None:
        snap = await self._last(dto(disponibilidad="no_disponible"))
        assert snap.tarjetas[0].frase == (
            "El servicio de conversación no respondió en nuestro último "
            "intento."
        )
        assert snap.contexto == RESUMEN_ATENCION
        assert snap.detalles.conversacion == (
            "Nube · último intento sin respuesta"
        )

    async def test_desconocida(self) -> None:
        snap = await self._last(dto(disponibilidad="desconocida"))
        assert snap.tarjetas[0].frase == (
            "Todavía no tengo una señal reciente de la conversación."
        )
        assert snap.contexto == RESUMEN_CALMA
        assert snap.detalles.conversacion == "Sin señal reciente"

    async def test_vigilancia_detenida_banner_y_punto(self) -> None:
        snap = await self._last(dto(vigilancia=VigilanciaEstado.DETENIDA))
        assert snap.contexto == RESUMEN_ATENCION
        assert snap.banner == "La vigilancia de recordatorios está detenida."
        assert snap.tarjetas[1].punto_ambar is True

    async def test_aviso_no_aceptado(self) -> None:
        snap = await self._last(
            dto(avisos=AvisosEstado.ULTIMO_INTENTO_NO_ACEPTADO)
        )
        assert snap.contexto == RESUMEN_ATENCION
        assert snap.banner == (
            "Windows no aceptó el último aviso que intenté mostrar."
        )
        assert "Tus recordatorios siguen visibles aquí." in (
            snap.tarjetas[1].metas
        )

    async def test_advertencia_calma_con_punto(self) -> None:
        snap = await self._last(dto(gasto="advertencia"))
        assert snap.contexto == RESUMEN_CALMA  # advertencia NO rompe la calma
        assert snap.banner is None
        assert snap.tarjetas[3].punto_ambar is True
        assert snap.tarjetas[3].frase == (
            "Nos estamos acercando a uno de los límites que elegiste."
        )

    async def test_bloqueado_atencion(self) -> None:
        snap = await self._last(dto(gasto="bloqueado"))
        assert snap.contexto == RESUMEN_ATENCION
        assert snap.banner == (
            "Alcanzamos uno de los límites; dejé de usar la nube para cuidar "
            "tu gasto."
        )
        # Sin atribución de periodo causante.
        todo = snap.tarjetas[3].frase + " ".join(snap.tarjetas[3].metas)
        assert "este mes" not in todo and "de hoy" not in todo

    async def test_parcial_banner(self) -> None:
        snap = await self._last(
            dto(
                avisos=AvisosEstado.DESCONOCIDOS,
                completitud=StatusCompleteness.PARCIAL,
            )
        )
        assert snap.contexto == RESUMEN_ATENCION
        assert snap.banner == BANNER_PARCIAL

    async def test_desconocidos_normal_sin_parcial(self) -> None:
        snap = await self._last(dto(avisos=AvisosEstado.DESCONOCIDOS))
        assert snap.contexto == RESUMEN_CALMA  # estado NORMAL, no parcial
        assert snap.banner is None

    async def test_jerarquia_banner_unico(self) -> None:
        snap = await self._last(dto(
            vigilancia=VigilanciaEstado.DETENIDA, gasto="bloqueado",
            avisos=AvisosEstado.ULTIMO_INTENTO_NO_ACEPTADO,
            completitud=StatusCompleteness.PARCIAL,
        ))
        assert snap.banner == "La vigilancia de recordatorios está detenida."
        assert snap.contexto == RESUMEN_ATENCION

    async def test_jamas_calma_con_problema(self) -> None:
        casos = (
            dto(vigilancia=VigilanciaEstado.DETENIDA),
            dto(avisos=AvisosEstado.ULTIMO_INTENTO_NO_ACEPTADO),
            dto(gasto="bloqueado"),
            dto(disponibilidad="sin_conexion"),
            dto(disponibilidad="no_disponible"),
            dto(completitud=StatusCompleteness.PARCIAL),
        )
        for caso in casos:
            snap = await self._last(caso)
            assert snap.contexto != RESUMEN_CALMA

    async def test_detalles_formato_fijo(self) -> None:
        snap = await self._last(dto())
        assert snap.detalles.gasto_dia == "$4.20 de $30.00 MXN"
        assert snap.detalles.gasto_mes == "$58.70 de $300.00 MXN"
        assert snap.detalles.zona == "America/Mexico_City"
        assert snap.detalles.actualizado == "hace un momento"
        assert snap.detalles.conversacion == "Nube · última señal disponible"
        assert "%" not in snap.detalles.gasto_dia


class TestRefresh:
    async def test_refresh_doble_coalescido(self) -> None:
        f = FakeFacade()
        ctrl, view, tr = await shown(f)
        f.gate = asyncio.Event()
        ctrl.refresh()
        ctrl.refresh()          # coalesce: jamás dos lecturas paralelas
        ctrl.refresh()
        f.gate.set()
        await drain(tr, rounds=20)
        # 1 (shown) + 1 (refresh en vuelo) + 1 (pendiente coalescida) = 3.
        assert f.calls == 3
        assert tr.all_done()

    async def test_actualizando_conserva_tarjetas(self) -> None:
        f = FakeFacade()
        ctrl, view, tr = await shown(f)
        f.gate = asyncio.Event()
        ctrl.refresh()
        transitorio = view.last
        assert transitorio.actualizando is True
        assert len(transitorio.tarjetas) == 4  # última lectura conservada
        f.gate.set()
        await drain(tr, rounds=20)
        assert view.last.actualizando is False

    async def test_fallo_conserva_ultima_lectura(self) -> None:
        f = FakeFacade()
        ctrl, view, tr = await shown(f)
        f.raises = RuntimeError("TRAMPA-status")
        ctrl.refresh()
        await drain(tr)
        snap = view.last
        assert snap.banner == BANNER_FALLO
        assert len(snap.tarjetas) == 4      # última lectura buena
        assert snap.pie == PIE_ULTIMA_LECTURA
        assert snap.contexto == RESUMEN_CALMA

    async def test_primera_carga_fallida_error_sin_datos(self) -> None:
        f = FakeFacade()
        f.raises = RuntimeError("boom")
        ctrl, view, tr = await shown(f)
        snap = view.last
        assert snap.banner == BANNER_FALLO
        assert snap.tarjetas == ()          # ninguna tarjeta inventada
        assert snap.contexto == RESUMEN_CARGANDO
        assert snap.cargando is True
        # Reintento manual posible y funcional.
        f.raises = None
        ctrl.refresh()
        await drain(tr)
        assert len(view.last.tarjetas) == 4

    async def test_evento_visible_recarga_coalescida(self) -> None:
        f = FakeFacade()
        ctrl, view, tr = await shown(f)
        antes = f.calls
        f.events.emit(EventKind.BUDGET_CHANGED)
        await drain(tr)
        assert f.calls == antes + 1
        f.gate = asyncio.Event()
        ctrl.refresh()
        f.events.emit(EventKind.REMINDERS_CHANGED)   # en vuelo → pendiente
        f.events.emit(EventKind.RUNTIME_STATE_CHANGED)
        f.gate.set()
        await drain(tr, rounds=20)
        assert tr.all_done()


class TestCancelacionYCierre:
    async def test_cancelacion_repetida_durante_refresh(self) -> None:
        f = FakeFacade()
        ctrl, view, tr = await shown(f)
        f.gate = asyncio.Event()
        ctrl.refresh()
        await drain(tr, rounds=2)
        worker = tr.tasks[-1]
        for _ in range(3):
            worker.cancel()
            await asyncio.sleep(0)
        f.gate.set()
        await drain(tr)
        assert worker.cancelled()
        # La última lectura buena sigue disponible para un reintento.
        ctrl.refresh()
        await drain(tr)
        assert len(view.last.tarjetas) == 4
        assert tr.all_done()

    async def test_on_hidden_cancela_lecturas(self) -> None:
        f = FakeFacade()
        ctrl, view, tr = await shown(f)
        f.gate = asyncio.Event()
        ctrl.refresh()
        await drain(tr, rounds=2)
        ctrl.on_hidden()
        f.gate.set()
        await drain(tr)
        assert tr.all_done()
        assert view.purges == 1

    async def test_aclose_reentrante_y_espera(self) -> None:
        f = FakeFacade()
        ctrl, view, tr = await shown(f)
        f.gate = asyncio.Event()
        ctrl.refresh()
        await drain(tr, rounds=2)
        closer = asyncio.ensure_future(ctrl.aclose())
        await drain(tr, rounds=2)
        f.gate.set()
        await drain(tr, rounds=20)
        assert closer.done() and closer.exception() is None
        assert ctrl.state is StatusState.CLOSED
        assert tr.all_done()
        await ctrl.aclose()  # reentrante: no-op

    async def test_cancelacion_repetida_durante_aclose(self) -> None:
        f = FakeFacade()
        ctrl, view, tr = await shown(f)
        f.gate = asyncio.Event()
        ctrl.refresh()
        await drain(tr, rounds=2)
        closer = asyncio.ensure_future(ctrl.aclose())
        await drain(tr, rounds=2)
        for _ in range(3):
            closer.cancel()
            await asyncio.sleep(0)
        f.gate.set()
        await drain(tr, rounds=20)
        assert closer.done()
        assert ctrl.state is StatusState.CLOSED  # el cierre COMPLETÓ
        assert tr.all_done()


class TestPrivacidadYRepr:
    async def test_snapshot_repr_sin_cifras(self) -> None:
        f = FakeFacade()
        _ctrl, view, _tr = await shown(f)
        snap = view.last
        for texto in (repr(snap), str(snap), repr(snap.detalles)):
            assert "4.20" not in texto
            assert "58.70" not in texto
            assert "30.00" not in texto

    async def test_logs_solo_tipos(self, caplog) -> None:  # noqa: ANN001
        f = FakeFacade()
        ctrl, view, tr = await shown(f)
        f.raises = RuntimeError("CIFRA-SECRETA-4.20")
        ctrl.refresh()
        await drain(tr)
        assert "RuntimeError" in caplog.text
        assert "CIFRA-SECRETA-4.20" not in caplog.text

    async def test_no_toca_brasa_ni_mutaciones(self) -> None:
        """El controlador no conoce set_ember ni métodos de mutación: solo
        get_status y events (verificación estructural con fake estricto)."""
        f = FakeFacade()
        ctrl, view, tr = await shown(f)
        ctrl.refresh()
        await drain(tr)
        # El FakeFacade SOLO expone get_status/events: si el controlador
        # llamara cualquier sonda/toast/reinicio, habría AttributeError.
        assert f.calls >= 2


class TestCierreConcurrente:
    """Microcommit 2 de auditoría C9: todos los aclose concurrentes esperan
    la MISMA limpieza compartida; nada retorna antes de CLOSED."""

    async def test_dos_aclose_concurrentes_esperan_ambos(self) -> None:
        f = FakeFacade()
        ctrl, view, tr = await shown(f)
        f.gate = asyncio.Event()
        f.slow_cancel = True         # la lectura tarda en morir: cierre REAL
        ctrl.refresh()
        await drain(tr, rounds=2)
        c1 = asyncio.ensure_future(ctrl.aclose())
        c2 = asyncio.ensure_future(ctrl.aclose())
        await drain(tr, rounds=4)
        # La lectura sigue bloqueada: NINGUNO retorna antes de CLOSED.
        assert not c1.done() and not c2.done()
        assert ctrl.state is StatusState.CLOSING
        f.gate.set()
        await drain(tr, rounds=20)
        assert c1.done() and c1.exception() is None
        assert c2.done() and c2.exception() is None
        assert ctrl.state is StatusState.CLOSED
        assert tr.all_done()
        assert not ctrl._tasks

    async def test_cancelar_un_caller_no_cancela_la_limpieza(self) -> None:
        f = FakeFacade()
        ctrl, view, tr = await shown(f)
        bus = f.events
        unsubs: list[object] = []
        original_unsub = bus.unsubscribe

        def spy_unsub(kind, cb):  # noqa: ANN001
            unsubs.append(kind)
            original_unsub(kind, cb)

        bus.unsubscribe = spy_unsub  # type: ignore[method-assign]
        f.gate = asyncio.Event()
        f.slow_cancel = True         # la lectura tarda en morir: cierre REAL
        ctrl.refresh()
        await drain(tr, rounds=2)
        purges_antes = view.purges
        c1 = asyncio.ensure_future(ctrl.aclose())
        c2 = asyncio.ensure_future(ctrl.aclose())
        await drain(tr, rounds=2)
        for _ in range(3):           # cancelaciones repetidas de UN caller
            c1.cancel()
            await asyncio.sleep(0)
        assert ctrl.state is StatusState.CLOSING  # la limpieza sigue viva
        assert not c2.done()          # el otro caller NO retorna antes
        f.gate.set()
        await drain(tr, rounds=20)
        assert c2.done() and c2.exception() is None
        assert ctrl.state is StatusState.CLOSED
        # El caller cancelado recibe SU CancelledError tras la limpieza.
        with pytest.raises(asyncio.CancelledError):
            await c1
        # Purga y desuscripciones: exactamente UNA vez cada una.
        assert view.purges == purges_antes + 1
        assert len(unsubs) == 4 and len(set(unsubs)) == 4
        assert not ctrl._tasks
        assert tr.all_done()

    async def test_refresh_y_eventos_durante_closing_ignorados(self) -> None:
        f = FakeFacade()
        ctrl, view, tr = await shown(f)
        f.gate = asyncio.Event()
        f.slow_cancel = True         # mantiene CLOSING mientras drena
        ctrl.refresh()
        await drain(tr, rounds=2)
        closer = asyncio.ensure_future(ctrl.aclose())
        await drain(tr, rounds=2)
        assert ctrl.state is StatusState.CLOSING
        llamadas = f.calls
        renders = len(view.snapshots)
        ctrl.refresh()
        f.events.emit(EventKind.BUDGET_CHANGED)
        f.events.emit(EventKind.RUNTIME_STATE_CHANGED)
        await drain(tr, rounds=2)
        assert f.calls == llamadas          # cero consultas
        assert len(view.snapshots) == renders  # cero renders
        f.gate.set()
        await drain(tr, rounds=20)
        assert closer.done()
        assert ctrl.state is StatusState.CLOSED

    async def test_aclose_tras_closed_no_op(self) -> None:
        f = FakeFacade()
        ctrl, view, tr = await shown(f)
        await ctrl.aclose()
        assert ctrl.state is StatusState.CLOSED
        purges = view.purges
        await ctrl.aclose()          # no-op: sin segunda purga
        await ctrl.aclose()
        assert view.purges == purges


class TestFailClosed:
    """Microcommit 3 de auditoría C9: validación CERRADA del DTO en la
    frontera del controlador; jamás copy optimista sin respaldo."""

    async def test_presupuesto_desconocido_jamas_vamos_bien(self) -> None:
        f = FakeFacade(dto(gasto="raro"))
        _ctrl, view, _tr = await shown(f)
        snap = view.last
        assert snap.tarjetas == ()          # ERROR_SIN_DATOS: sin tarjetas
        assert snap.banner == BANNER_FALLO
        blob = " ".join(
            [s.contexto for s in view.snapshots]
            + [t.frase for s in view.snapshots for t in s.tarjetas]
        )
        assert "Vamos bien" not in blob

    async def test_cifrado_false_jamas_protegidos(self) -> None:
        f = FakeFacade(dto(cifrado=False))
        _ctrl, view, _tr = await shown(f)
        snap = view.last
        assert snap.tarjetas == ()
        assert snap.banner == BANNER_FALLO
        blob = " ".join(
            t.frase for s in view.snapshots for t in s.tarjetas
        )
        assert "cifrados y protegidos" not in blob

    async def test_cifras_invalidas_fallan_cerradamente(self) -> None:
        casos = (
            dto(gastado_dia="NaN"),
            dto(gastado_dia="Infinity"),
            dto(gastado_dia="-1"),
            dto(limite_dia="0"),
            dto(limite_dia="-5"),
            dto(gastado_dia="no-numero"),
        )
        for caso in casos:
            f = FakeFacade(caso)
            _ctrl, view, _tr = await shown(f)
            snap = view.last
            assert snap.tarjetas == ()
            assert snap.banner == BANNER_FALLO
            blob = " ".join(
                (s.detalles.gasto_dia if s.detalles else "")
                for s in view.snapshots
            )
            assert "NaN" not in blob and "Infinity" not in blob

    async def test_dto_invalido_conserva_ultima_lectura_buena(self) -> None:
        f = FakeFacade()
        ctrl, view, tr = await shown(f)
        assert len(view.last.tarjetas) == 4
        f.value = dto(gasto="raro")          # lectura inválida posterior
        ctrl.refresh()
        await drain(tr)
        snap = view.last
        assert snap.banner == BANNER_FALLO
        assert len(snap.tarjetas) == 4       # última lectura BUENA conservada
        assert snap.pie == PIE_ULTIMA_LECTURA
        assert snap.tarjetas[3].frase.startswith("Vamos bien")  # la válida
        # _last_dto no fue pisado: un refresh posterior sigue funcionando.
        f.value = dto(gasto="advertencia")
        ctrl.refresh()
        await drain(tr)
        assert view.last.tarjetas[3].frase.startswith("Nos estamos acercando")

    async def test_log_solo_motivo_cerrado(self, caplog) -> None:  # noqa: ANN001
        f = FakeFacade(dto(gastado_dia="123-secreta-456"))
        _ctrl, _view, _tr = await shown(f)
        assert "cifra_no_numerica" in caplog.text
        assert "123-secreta-456" not in caplog.text

    async def test_tarea_inesperada_siempre_observada(self, caplog) -> None:  # noqa: ANN001
        import logging

        f = FakeFacade()
        ctrl, _view, tr = await shown(f)

        async def boom() -> None:
            raise RuntimeError("TRAMPA-tarea-privada")

        with caplog.at_level(logging.ERROR):
            ctrl._launch(boom())
            await drain(tr)
        # El observador consumió la excepción (sin never retrieved) y
        # registró SOLO el tipo.
        assert "RuntimeError" in caplog.text
        assert "TRAMPA-tarea-privada" not in caplog.text
        assert tr.all_done()
        assert not ctrl._tasks
