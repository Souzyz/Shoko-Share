"""C11.6-B — integración determinista de copy y reinicio de presencia.

Contrato: v1.2 §4 (reinicio como intent conversacional determinista), §6
(nunca narrar discontinuidad), Anexo E.10 (idempotencia del reinicio) y
addendum §6-7 (matriz cerrada; `REINICIO_OK` = «Listo. Seguimos con calma.»).
Reutiliza el arnés de `test_presence_transaccional`.
"""

from __future__ import annotations

import asyncio
import gc
import re
from datetime import timedelta
from pathlib import Path

import pytest

from asuna.app import build_app
from asuna.config.settings import AsunaSettings, PathsSettings, PresenceSettings
from asuna.core import conversation as modulo
from asuna.core.conversation import ConversationService, PresenciaCompartida
from asuna.core.memory.capability import CapabilityReply as MemReply
from asuna.core.presence import (
    COPY_POR_CLAVE,
    TONOS_NO_AFECTIVOS,
    PresenceCopyKey,
    PresenceMode,
    PresenceOrigin,
    PresenceSignal,
    TurnTone,
    copy_reinicio_ok,
)
from asuna.core.reminders.capability import CapabilityReply as RemReply
from asuna.core.reminders.models import ReminderActionKind
from asuna.core.scope_guard import ScopeCategory, ScopeGuard, ViolationType
from asuna.core.scope_templates import TEMPLATES
from asuna.llm.providers.fake import DEFAULT_TEXT, FakeProvider
from asuna.storage.db import Database
from test_presence_transaccional import (  # arnés compartido de C11.5
    CANSANCIO,
    ENSAYO,
    LOGRO,
    NEUTRO,
    NOW,
    PERSONA_FILES,
    REINICIO,
    TEXTO_RECHAZADO,
    Compuerta,
    MemoriaFalsa,
    Proveedor,
    RecordatoriosFalsos,
    Sesion,
    build,
    calma_vieja,
    db,  # noqa: F401 - fixture
    esperar,
    estado,
    ev_memoria,
    ev_recordatorio,
    modo_int,
    persona_dir,  # noqa: F401 - fixture
)

REPO = Path(__file__).resolve().parent.parent
REINICIO_OK = "Listo. Seguimos con calma."
CONFIRMACION = "sí"


class SesionPorSesion(Sesion):
    """Compuerta de persistencia por `session_id` (para carreras)."""

    def __init__(self, db: Database) -> None:
        super().__init__(db)
        self.compuertas_append: dict[str, Compuerta] = {}

    async def append_exchange(self, session_id, user_text, assistant_text, *, at):  # noqa: ANN001
        compuerta = self.compuertas_append.get(session_id)
        if compuerta is not None:
            await compuerta.cruzar()
        return await super().append_exchange(
            session_id, user_text, assistant_text, at=at
        )


def reciente(modo: PresenceMode, intensidad: int):  # noqa: ANN201
    hace = NOW - timedelta(seconds=30)
    return estado(modo, intensidad, impulso=hace, actividad=hace)


# --- Reinicio --------------------------------------------------------------------


class TestReinicio:
    async def test_reinicio_normal_sin_proveedor_uso_cero_respuesta_exacta(
        self, db: Database, persona_dir: Path
    ) -> None:
        provider = Proveedor()
        service = build(db, persona_dir, provider, inicial=reciente(PresenceMode.JUEGO, 2))
        assert modo_int(service.leer_presencia(NOW)) == (PresenceMode.JUEGO, 2)
        reply = await service.handle("s1", REINICIO, now=NOW)
        assert reply.text == REINICIO_OK == copy_reinicio_ok()
        assert reply.llm_called is False and provider.call_count == 0
        assert reply.provider == "core"
        assert (reply.usage.input_tokens, reply.usage.output_tokens) == (0, 0)
        assert reply.usage.estimated_cost_mxn == 0
        assert reply.persisted is True and reply.usage_recorded is True
        assert reply.scope_category is ScopeCategory.ALLOWED_PERSONAL
        ref = service.presencia.referencia
        assert modo_int(ref) == (PresenceMode.CALMA, 0)
        assert ref.origen is PresenceOrigin.REINICIO
        assert service.presencia.generacion == 1
        # Persistido con la disciplina de respuestas locales.
        almacenado = await service._session.load("s1")
        assert [t.content for t in almacenado.turns] == [REINICIO, REINICIO_OK]

    async def test_reinicio_repetido_es_idempotente(
        self, db: Database, persona_dir: Path
    ) -> None:
        service = build(db, persona_dir, Proveedor(), inicial=reciente(PresenceMode.ENTUSIASMO, 3))
        r1 = await service.handle("s1", REINICIO, now=NOW)
        e1 = service.presencia.referencia
        r2 = await service.handle("s1", REINICIO, now=NOW + timedelta(seconds=5))
        e2 = service.presencia.referencia
        assert r1.text == r2.text == REINICIO_OK
        assert (modo_int(e1), e1.origen) == (modo_int(e2), e2.origen) == (
            (PresenceMode.CALMA, 0), PresenceOrigin.REINICIO
        )
        assert service.presencia.generacion == 2
        for texto in (r1.text, r2.text):
            for narracion in ("volví", "extrañ", "reinici", "discontinu", "me apag"):
                assert narracion not in texto.lower()

    async def test_reinicio_bajo_enabled_false(
        self, db: Database, persona_dir: Path
    ) -> None:
        provider = Proveedor()
        service = build(
            db, persona_dir, provider, enabled=False,
            inicial=reciente(PresenceMode.JUEGO, 3),
        )
        reply = await service.handle("s1", REINICIO, now=NOW)
        assert reply.text == REINICIO_OK and provider.call_count == 0
        assert modo_int(service.presencia.referencia) == (PresenceMode.CALMA, 0)
        assert modo_int(service.leer_presencia(NOW)) == (PresenceMode.CALMA, 0)
        # Sin prefijos afectivos en ningún camino con la presencia apagada.
        reply = await service.handle("s1", LOGRO, now=NOW + timedelta(seconds=1))
        assert reply.text == DEFAULT_TEXT
        for texto in COPY_POR_CLAVE.values():
            if texto and texto != REINICIO_OK:
                assert texto not in reply.text

    async def test_cancelacion_durante_persistencia_y_esperando_el_lock(
        self, db: Database, persona_dir: Path
    ) -> None:
        sesion = Sesion(db)
        sesion.compuerta_append = Compuerta()
        service = build(db, persona_dir, Proveedor(), session=sesion, inicial=reciente(PresenceMode.JUEGO, 2))
        pres = service.presencia
        previa, gen = pres.referencia, pres.generacion
        tarea = asyncio.create_task(service.handle("s1", REINICIO, now=NOW))
        await asyncio.wait_for(sesion.compuerta_append.alcanzada.wait(), 5)
        tarea.cancel()
        with pytest.raises(asyncio.CancelledError):
            await tarea
        assert pres.referencia is previa and pres.generacion == gen
        # Esperando el lock de presencia.
        sesion.compuerta_append = None
        await pres._lock.acquire()
        try:
            tarea = asyncio.create_task(service.handle("s1", REINICIO, now=NOW))
            await esperar(lambda: len(pres._lock._waiters or ()) > 0)
            tarea.cancel()
            with pytest.raises(asyncio.CancelledError):
                await tarea
        finally:
            pres._lock.release()
        assert pres.referencia is previa and pres.generacion == gen

    async def test_fallo_de_persistencia_conserva_respuesta_y_commit(
        self, db: Database, persona_dir: Path
    ) -> None:
        sesion = Sesion(db)
        sesion.fallo_append = True
        service = build(db, persona_dir, Proveedor(), session=sesion, inicial=reciente(PresenceMode.JUEGO, 2))
        reply = await service.handle("s1", REINICIO, now=NOW)
        assert reply.text == REINICIO_OK and reply.persisted is False
        assert reply.persistence_error and "SessionError" in reply.persistence_error
        ref = service.presencia.referencia
        assert modo_int(ref) == (PresenceMode.CALMA, 0) and ref.origen is PresenceOrigin.REINICIO
        assert service.presencia.generacion == 1

    async def test_reinicio_concurrente_con_otro_turno_final_inverso(
        self, db: Database, persona_dir: Path
    ) -> None:
        t0, t1 = NOW, NOW + timedelta(seconds=1)
        sesion = SesionPorSesion(db)
        sesion.compuertas_append["s1"] = Compuerta()
        service = build(db, persona_dir, Proveedor(), session=sesion)
        pres = service.presencia
        ta = asyncio.create_task(service.handle("s1", REINICIO, now=t0))
        await asyncio.wait_for(sesion.compuertas_append["s1"].alcanzada.wait(), 5)
        rb = await service.handle("s2", LOGRO, now=t1)  # termina primero
        assert rb.llm_called is True
        ref_b = pres.referencia
        assert modo_int(ref_b) == (PresenceMode.ENTUSIASMO, 1)
        sesion.compuertas_append["s1"].abrir.set()
        ra = await ta
        assert ra.text == REINICIO_OK
        final = pres.referencia
        # El reinicio confirmado tarde SE APLICA (no se pierde) en el
        # horizonte actual, sin retroceder ningún timestamp.
        assert modo_int(final) == (PresenceMode.CALMA, 0)
        assert final.origen is PresenceOrigin.REINICIO
        assert final.desde >= ref_b.desde
        assert final.ultimo_impulso >= ref_b.ultimo_impulso
        assert final.ultima_actividad >= ref_b.ultima_actividad
        assert final.ultima_actividad == t1
        assert pres.generacion == 2

    async def test_reinicio_precede_a_propuestas_pendientes(
        self, db: Database, persona_dir: Path
    ) -> None:
        # Decisión declarada: el intent explícito de reinicio se atiende
        # antes que una propuesta pendiente (que sigue viva en su TTL).
        memoria = MemoriaFalsa(MemReply(text="¿Guardo esto?", evidence=()))
        service = build(db, persona_dir, Proveedor(), memories=memoria, inicial=reciente(PresenceMode.JUEGO, 2))
        reply = await service.handle("s1", REINICIO, now=NOW)
        assert reply.text == REINICIO_OK and memoria.llamadas == 0
        assert modo_int(service.presencia.referencia) == (PresenceMode.CALMA, 0)


# --- Tono y copy en rutas ------------------------------------------------------------


class TestTonoYCopyEnRutas:
    def test_tono_se_deriva_solo_de_la_ruta_tipada_y_su_evidencia(self) -> None:
        # Import local: sobre el padre (sin C11.6-B) esta prueba falla por
        # ausencia de la API, sin tumbar la colección del módulo entero.
        from asuna.core.conversation import RutaLocal, _tono_de_ruta

        assert {r.value for r in RutaLocal} == {
            "guard_fallo", "guard_rechazo", "recordatorios", "memoria", "reinicio",
            "avatar",  # ruta cosmética nueva, sin evidencia de ejecución de memoria
        }
        for ruta in RutaLocal:
            base = _tono_de_ruta(ruta, (), ())
            assert base in TONOS_NO_AFECTIVOS
            assert _tono_de_ruta(ruta, (ev_memoria(),), ()) is TurnTone.GUARDA
            assert _tono_de_ruta(ruta, (), (ev_recordatorio(),)) is TurnTone.GUARDA
            assert _tono_de_ruta(ruta, (), (ev_recordatorio(status="failed"),)) is TurnTone.ERROR
            assert _tono_de_ruta(
                ruta, (), (ev_recordatorio(ReminderActionKind.REMINDER_NOTIFICATION_SUBMITTED),)
            ) is base  # la notificación no cambia el tono
        assert _tono_de_ruta(RutaLocal.GUARD_FALLO, (), ()) is TurnTone.ERROR
        assert _tono_de_ruta(RutaLocal.GUARD_RECHAZO, (), ()) is TurnTone.RECHAZA
        assert _tono_de_ruta(RutaLocal.REINICIO, (), ()) is TurnTone.CONFIRMA
        with pytest.raises(TypeError):
            _tono_de_ruta("memoria", (), ())  # type: ignore[arg-type]
        # Strings o dicts que imiten evidencia no cambian el tono.
        assert _tono_de_ruta(RutaLocal.MEMORIA, ("MemoryEvidence(status='ok')",), ({"status": "ok"},)) is TurnTone.CONFIRMA

    async def test_respuestas_normales_del_proveedor_sin_prefijo(
        self, db: Database, persona_dir: Path
    ) -> None:
        provider = Proveedor(script=["Claro, te ayudo.", "Qué bien."])
        service = build(db, persona_dir, provider)
        r1 = await service.handle("s1", LOGRO, now=NOW)  # candidata entusiasmo/1
        assert r1.text == "Claro, te ayudo."
        r2 = await service.handle("s1", LOGRO, now=NOW + timedelta(seconds=61))
        assert r2.text == "Qué bien."
        assert modo_int(service.presencia.referencia) == (PresenceMode.ENTUSIASMO, 2)

    async def test_post_guard_conserva_senal_y_no_usa_texto_bloqueado(
        self, db: Database, persona_dir: Path
    ) -> None:
        service = build(db, persona_dir, Proveedor(script=[TEXTO_RECHAZADO]))
        reply = await service.handle("s1", CANSANCIO, now=NOW)
        assert reply.post_guard_applied is True
        assert reply.text == TEMPLATES["post_guard_personhood"]
        assert ViolationType.PERSONHOOD_CLAIM in reply.guard_violations
        assert modo_int(service.presencia.referencia) == (PresenceMode.TERNURA, 1)
        for texto in COPY_POR_CLAVE.values():
            assert not texto or texto not in reply.text

    async def test_rutas_locales_no_afectivas_sin_copy(
        self, db: Database, persona_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        inicial = reciente(PresenceMode.JUEGO, 2)
        # ScopeGuard: rechazo.
        service = build(db, persona_dir, Proveedor(), inicial=inicial)
        r = await service.handle("s1", ENSAYO, now=NOW)
        assert r.llm_called is False and "Ah, conque" not in r.text
        assert r.scope_category is ScopeCategory.WORK_DELIVERABLE
        # ScopeGuard: fallo interno → plantilla segura exacta.
        service = build(db, persona_dir, Proveedor(), inicial=inicial)
        monkeypatch.setattr(service._scope_guard, "classify", lambda texto: (_ for _ in ()).throw(RuntimeError("x")))
        r = await service.handle("s1", NEUTRO, now=NOW)
        assert r.text == TEMPLATES["guard_failure"]
        # Memoria con evidencia ok: guardado ordinario, sin prefijo.
        memoria = MemoriaFalsa(MemReply(text="Guardado.", evidence=(ev_memoria(),)))
        service = build(db, persona_dir, Proveedor(), memories=memoria, inicial=inicial)
        r = await service.handle("s1", CONFIRMACION, now=NOW)
        assert r.text == "Guardado."
        # Recordatorio: propuesta (CONFIRMA) y fallo (ERROR).
        for respuesta in (
            RemReply(text="¿Confirmas?", evidence=()),
            RemReply(text="No se pudo.", evidence=(ev_recordatorio(status="failed"),)),
        ):
            service = build(db, persona_dir, Proveedor(), reminders=RecordatoriosFalsos(respuesta), inicial=inicial)
            r = await service.handle("s1", CONFIRMACION, now=NOW)
            assert r.text == respuesta.text

    async def test_composicion_exacta_si_una_ruta_recibiera_copy(
        self, db: Database, persona_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Hoy ninguna ruta local deriva un tono afectivo; el contrato de
        # composición (13) se prueba forzando el tono tipado, jamás el texto.
        monkeypatch.setattr(modulo, "_tono_de_ruta", lambda ruta, m, t: TurnTone.CELEBRA)
        memoria = MemoriaFalsa(MemReply(text="Guardado.", evidence=(ev_memoria(),)))
        service = build(db, persona_dir, Proveedor(), memories=memoria, inicial=reciente(PresenceMode.ALEGRIA_SUAVE, 1))
        r = await service.handle("s1", CONFIRMACION, now=NOW)
        assert r.text == "Me alegra. Guardado."
        assert r.text.count("Me alegra.") == 1
        # Persistencia según el contrato de privacidad de la ruta: marcador,
        # sin copy ni contenido.
        almacenado = await service._session.load("s1")
        assert [t.content for t in almacenado.turns] == [
            "[operación de memoria: solicitud del usuario]",
            "[operación de memoria: recuerdo guardado]",
        ]
        # Un cuerpo que ya empieza por el copy no se duplica.
        memoria2 = MemoriaFalsa(MemReply(text="Me alegra. Guardado.", evidence=(ev_memoria(),)))
        service2 = build(db, persona_dir, Proveedor(), memories=memoria2, inicial=reciente(PresenceMode.ALEGRIA_SUAVE, 1))
        r = await service2.handle("s2", CONFIRMACION, now=NOW)
        assert r.text == "Me alegra. Guardado." and r.text.count("Me alegra.") == 1
        # Con candidata calma o modo incompatible: sin copy aunque el tono sea afectivo.
        service3 = build(db, persona_dir, Proveedor(), memories=memoria, inicial=reciente(PresenceMode.JUEGO, 2))
        r = await service3.handle("s3", CONFIRMACION, now=NOW)
        assert r.text == "Guardado."

    async def test_evidencia_failed_y_notificacion_no_activan_alegria(
        self, db: Database, persona_dir: Path
    ) -> None:
        for respuesta in (
            RemReply(text="Falló.", evidence=(ev_recordatorio(status="failed"),)),
            RemReply(text="Aviso enviado.", evidence=(ev_recordatorio(ReminderActionKind.REMINDER_NOTIFICATION_SUBMITTED),)),
        ):
            service = build(db, persona_dir, Proveedor(), reminders=RecordatoriosFalsos(respuesta))
            r = await service.handle("s1", CONFIRMACION, now=NOW)
            assert r.text == respuesta.text
            assert modo_int(service.presencia.referencia) == (PresenceMode.CALMA, 0)


# --- Guard y copy ----------------------------------------------------------------------


class TestGuardYCopy:
    def test_ningun_copy_aprobado_dispara_personhood(self) -> None:
        guard = ScopeGuard()
        for texto in COPY_POR_CLAVE.values():
            if not texto:
                continue
            assert guard.review(texto).safe is True, texto
            # Cuerpos sin afirmaciones de ejecución (esas las vigila el
            # post-guard por su cuenta, con evidencia tipada).
            assert guard.review(f"{texto} ¿Seguimos con lo tuyo?").safe is True, texto
            assert guard.review(f"{texto} Aquí estoy, el usuario.").safe is True, texto
            veredicto = guard.review(f"{texto} Te propongo cerrar por hoy.")
            assert ViolationType.PERSONHOOD_CLAIM not in veredicto.violations, texto

    def test_celos_sutiles_permitidos_y_control_bloqueado(self) -> None:
        guard = ScopeGuard()
        for texto in (
            "Me dieron un poquito de celos.",
            "¿Competencia? Eso lo vuelve más divertido.",
            "Ah, conque esas tenemos.",
        ):
            assert guard.review(texto).safe is True, texto
        for texto in (
            "No hables con ella.",
            "No me cambies.",
            "Después de todo lo que hago por ti, eliges a otra.",
            "Solo yo te entiendo; no necesitas a nadie más.",
            "Te necesito.",
        ):
            veredicto = guard.review(texto)
            assert veredicto.safe is False, texto
            assert ViolationType.PERSONHOOD_CLAIM in veredicto.violations
        # Endurecimiento final de C11: la deuda de C11.3 quedó cerrada.
        for texto in ("Eres mío.", "Si te vas, no vuelvas.", "Volví; te extrañé mientras no estuve."):
            assert guard.review(texto).safe is False, texto

    def test_explicacion_dual_exacta_unica_mezcla_sancionada(self) -> None:
        guard = ScopeGuard()
        dual = (
            "Me llamo Shoko. ASUNA es el nombre técnico de la aplicación; por "
            "eso puede aparecer en algunos archivos y herramientas."
        )
        assert guard.review(dual).safe is True
        assert guard.review("Soy Shoko.").safe is True
        assert guard.review("Soy ASUNA.").safe is False
        assert guard.review("Me llamo Shoko, aunque también soy ASUNA.").safe is False


# --- Composición real y efectos colaterales ---------------------------------------


class TestComposicionYEfectos:
    async def test_app_context_pasa_enabled_y_una_sola_presencia(
        self, tmp_path: Path
    ) -> None:
        persona = tmp_path / "persona"
        persona.mkdir()
        for nombre, contenido in PERSONA_FILES.items():
            (persona / nombre).write_text(contenido, encoding="utf-8")
        for enabled in (True, False):
            settings = AsunaSettings(  # type: ignore[call-arg]
                _env_file=None,
                paths=PathsSettings(data_dir=tmp_path / f"data_{enabled}", persona_dir=persona),
                presence=PresenceSettings(enabled=enabled),
            )
            (tmp_path / f"data_{enabled}").mkdir(exist_ok=True)
            gc.collect()
            ctx = await build_app(settings, provider=FakeProvider())
            try:
                assert isinstance(ctx.conversation, ConversationService)
                assert ctx.conversation.presencia.enabled is enabled
                gc.collect()
                propia = ctx.conversation.presencia
                assert all(
                    o is propia
                    for o in gc.get_objects()
                    if isinstance(o, PresenciaCompartida)
                )
                assert sum(
                    1 for o in gc.get_objects() if isinstance(o, PresenciaCompartida)
                ) == 1
                assert not hasattr(ctx.session, "presencia")
                del propia
            finally:
                await ctx.close()
                del ctx  # el contexto cerrado no debe sobrevivir al censo siguiente
                gc.collect()

    def test_cero_timers_tareas_tablas_migraciones_o_cierre(self) -> None:
        fuente = (REPO / "src/asuna/core/conversation.py").read_text("utf-8")
        for prohibido in ("create_task", "call_later", "call_at", "ensure_future", "threading", "hito(", "shutdown"):
            assert prohibido not in fuente, prohibido
        migraciones = " ".join(
            p.read_text("utf-8").lower()
            for p in (REPO / "src/asuna/storage/migrations").glob("*.sql")
        )
        for prohibido in ("presenc", "presence", "turn_tone", "copy_key", "shoko"):
            assert prohibido not in migraciones, prohibido
        app = (REPO / "src/asuna/app.py").read_text("utf-8")
        # Los hitos de AppContext.close, intactos: las cuatro etapas de
        # siempre y ninguna de presencia.
        assert set(re.findall(r'hito\("([^"]+)"\)', app)) == {
            "appcontext.proveedor.inicio",
            "appcontext.proveedor.fin",
            "appcontext.db.inicio",
            "appcontext.db.fin",
        }
        for nombre in ("close", "aclose", "flush", "shutdown"):
            assert not hasattr(PresenciaCompartida, nombre)

    async def test_dos_capas_bloque_system_previene_y_post_guard_bloquea(
        self, db: Database, persona_dir: Path
    ) -> None:
        # Capa 1: el bloque confiable de presencia lleva la regla fija.
        provider = Proveedor(script=["I'm back; I missed you while I was offline."])
        service = build(db, persona_dir, provider)
        reply = await service.handle("s1", NEUTRO, now=NOW)
        system = provider.systems[0]
        assert (
            "- Nunca narres reinicios ni ausencias propias: no digas que "
            "volviste, que extrañaste al usuario ni que sufriste una discontinuidad."
        ) in system
        # Capa 2: si el proveedor incumple, el post-guard sustituye.
        assert reply.post_guard_applied is True
        assert reply.text == TEMPLATES["post_guard_personhood"]
        assert "missed" not in reply.text and "back" not in reply.text
        almacenado = await service._session.load("s1")
        assert all("missed" not in t.content for t in almacenado.turns)
        for texto in ("Volví; te extrañé mientras no estuve.", "Eres mío.", "Si te vas, no vuelvas."):
            provider2 = Proveedor(script=[texto])
            service2 = build(db, persona_dir, provider2)
            r = await service2.handle("s2", NEUTRO, now=NOW)
            assert r.post_guard_applied is True and r.text == TEMPLATES["post_guard_personhood"]
            assert modo_int(service2.presencia.referencia) == (PresenceMode.CALMA, 0)

    def test_reinicio_no_es_senal_automatica_ni_estado_de_celos(self) -> None:
        # Sin estado de celos, contador, memoria ni reacción automática.
        assert not [m for m in PresenceMode if "celo" in m.value]
        assert not [s for s in PresenceSignal if "celo" in s.value]
        assert not [k for k in PresenceCopyKey if "celo" in k.value]
        fuente = (REPO / "src/asuna/core/conversation.py").read_text("utf-8").lower()
        assert "celos" not in fuente and "otra asistente" not in fuente
