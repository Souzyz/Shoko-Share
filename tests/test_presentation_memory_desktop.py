"""C8.2: fachada de memoria discreta y tipada.

- `propose_memory_correction` mapea EXCEPCIONES CONOCIDAS a estados cerrados;
  jamás transporta str(exception), contenido, IDs visibles ni versiones.
- La pseudo-sesión `memoria-ui` queda aislada de las sesiones de Conversación
  (reserva por (owner, session)); el rate-limit sí es GLOBAL por owner.
- La cancelación compensatoria usa `MemoryService.cancel`: sin `_open`, sin
  exclusión de 90 días, libera la reserva.
- `revision_line` llega YA formateada en humano; Qt nunca ve ISO.
- El perfil DESKTOP_SHARED vela personal/private/highly_sensitive.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest

from asuna.core.memory.models import (
    CredentialInMemoryError,
    MemoryClass,
    MemoryConflictError,
    MemoryNotFoundError,
    PendingProposalExistsError,
    ProposalRateLimitedError,
    Sensitivity,
)
from asuna.interfaces.presentation.dtos import (
    MemoryCorrectionResult,
    MemoryDetailDTO,
    MemoryDisclosureProfile,
)
from asuna.interfaces.presentation.facade import (
    MEMORY_UI_SESSION,
    PresentationFacade,
)
from asuna.interfaces.presentation.refs import CandidateRef
from test_memory_service import NOW, Clock, make_db, service_for
from test_memory_versioned_correction import (
    count,
    exhaust_rate_limit,
    make_active,
)


def facade_for(svc) -> PresentationFacade:  # noqa: ANN001
    return PresentationFacade(
        provider_name="nube", conversation=None, session=None, budget=None,
        memory_service=svc, timezone_name="America/Mexico_City",
        clock=Clock(NOW),
    )


def ref_for(memory_id: str, version: int = 0) -> CandidateRef:
    return CandidateRef(
        memory_id=memory_id, row_version=version,
        sensitivity="everyday", category="cotidiano",
    )


class _RaisingService:
    """Servicio falso que lanza una excepción conocida al proponer."""

    def __init__(self, exc: Exception) -> None:
        self._exc = exc

    async def propose_correction_if_version(self, *a, **k):  # noqa: ANN002, ANN003
        raise self._exc


class TestClosedMapping:
    async def test_each_known_exception_maps(self) -> None:
        from asuna.core.memory.models import InvalidMemoryContentError

        cases = [
            (MemoryNotFoundError("x"), "gone"),
            (MemoryConflictError("x"), "stale"),
            (CredentialInMemoryError("x"), "credential_rejected"),
            (InvalidMemoryContentError("x"), "invalid_content"),
            (ProposalRateLimitedError("x"), "rate_limited"),
            (PendingProposalExistsError("x"), "pending_exists"),
        ]
        for exc, expected in cases:
            facade = facade_for(_RaisingService(exc))
            result = await facade.propose_memory_correction(
                ref_for("m1"), "texto nuevo"
            )
            assert result.kind == expected
            assert result.tarjeta is None

    async def test_unavailable_when_closing_or_absent(self) -> None:
        facade = facade_for(None)  # sin servicio de memoria
        assert (
            await facade.propose_memory_correction(ref_for("m1"), "t")
        ).kind == "unavailable"
        facade2 = facade_for(_RaisingService(MemoryNotFoundError("x")))
        facade2.begin_closing()
        assert (
            await facade2.propose_memory_correction(ref_for("m1"), "t")
        ).kind == "unavailable"

    def test_result_carries_no_message_nor_content(self) -> None:
        # Estados cerrados: SIN campo de mensaje arbitrario; repr sin tarjeta.
        assert set(MemoryCorrectionResult.model_fields) == {"kind", "tarjeta"}
        result = MemoryCorrectionResult(kind="gone")
        assert repr(result) == "MemoryCorrectionResult(kind='gone')"
        assert str(result) == repr(result)


class TestRealService:
    async def test_memoria_ui_isolated_from_chat(self, tmp_path: Path) -> None:
        db = await make_db(tmp_path)
        try:
            svc = service_for(db, Clock(NOW))
            target = await make_active(
                svc, db, "vive en la colonia Centro", Sensitivity.EVERYDAY
            )
            facade = facade_for(svc)
            result = await facade.propose_memory_correction(
                ref_for(target), "vive en la colonia Roma Norte"
            )
            assert result.kind == "ok" and result.tarjeta is not None
            assert result.tarjeta.ref.session_id == MEMORY_UI_SESSION
            assert result.tarjeta.ref.action_kind == "correct"
            # Ninguna sesión de chat ve la tarjeta de memoria-ui.
            assert await facade.get_pending_confirmation("chat-1") is None
            # Y el chat conserva su propio candado de reserva (aislado).
            from test_memory_service import candidate

            outcome = await svc.propose("chat-1", candidate("dato de chat"))
            assert outcome.stage == "preview"
        finally:
            await db.close()

    async def test_rate_limit_is_global_by_owner(self, tmp_path: Path) -> None:
        db = await make_db(tmp_path)
        try:
            svc = service_for(db, Clock(NOW))
            target = await make_active(
                svc, db, "contenido para corregir", Sensitivity.EVERYDAY
            )
            await exhaust_rate_limit(db, NOW)  # 2 mostradas en sesiones de chat
            facade = facade_for(svc)
            result = await facade.propose_memory_correction(
                ref_for(target), "contenido corregido"
            )
            assert result.kind == "rate_limited"  # el cupo es por OWNER
        finally:
            await db.close()

    async def test_cancel_compensatory_no_open_no_exclusion(
        self, tmp_path: Path
    ) -> None:
        db = await make_db(tmp_path)
        try:
            svc = service_for(db, Clock(NOW))
            target = await make_active(
                svc, db, "contenido original", Sensitivity.EVERYDAY
            )
            facade = facade_for(svc)
            assert (
                await facade.propose_memory_correction(ref_for(target), "nuevo")
            ).kind == "ok"
            # TRAMPA: la cancelación compensatoria jamás abre el sobre.
            opened: list[str] = []
            original = svc._open
            svc._open = lambda row: (opened.append(row.id), original(row))[1]
            await facade.cancel_memory_ui_pending_best_effort()
            assert opened == []
            svc._open = original
            # Sin exclusión de 90 días (el usuario no rechazó nada).
            assert await count(db, "memory_exclusions") == 0
            # La reserva quedó liberada: se puede proponer de nuevo.
            assert (
                await facade.propose_memory_correction(ref_for(target), "otro")
            ).kind == "ok"
        finally:
            await db.close()

    async def test_cancel_failure_is_isolated(self) -> None:
        class BoomService:
            async def cancel(self, session_id: str) -> None:
                raise RuntimeError("boom")

        facade = facade_for(BoomService())
        await facade.cancel_memory_ui_pending_best_effort()  # no propaga

    async def test_revision_line_formatted(self, tmp_path: Path) -> None:
        db = await make_db(tmp_path)
        try:
            svc = service_for(db, Clock(NOW))
            await make_active(
                svc, db, "dato muy sensible", Sensitivity.HIGHLY_SENSITIVE,
                category="salud",
                review_due_at=datetime(2026, 10, 18, tzinfo=timezone.utc),
            )
            facade = facade_for(svc)
            groups = await facade.get_memory_inventory(
                MemoryDisclosureProfile.DESKTOP_SHARED
            )
            fila = groups[0].filas[0]
            assert fila.revision_line == "Revisar antes del 18 de octubre de 2026"
            assert "2026-10-18" not in (fila.revision_line or "")
        finally:
            await db.close()

    async def test_desktop_profile_veils_personal(self, tmp_path: Path) -> None:
        db = await make_db(tmp_path)
        try:
            svc = service_for(db, Clock(NOW))
            ids = {
                "everyday": await make_active(
                    svc, db, "café de olla sin azúcar", Sensitivity.EVERYDAY
                ),
                "personal": await make_active(
                    svc, db, "los martes juega fútbol", Sensitivity.PERSONAL
                ),
                "private": await make_active(
                    svc, db, "dato privado", Sensitivity.PRIVATE,
                    category="finanzas",
                ),
            }
            facade = facade_for(svc)
            opened: list[str] = []
            original = svc._open
            svc._open = lambda row: (opened.append(row.id), original(row))[1]

            groups = await facade.get_memory_inventory(
                MemoryDisclosureProfile.DESKTOP_SHARED
            )
            filas = {
                f.candidate.memory_id: f for g in groups for f in g.filas
            }
            assert filas[ids["everyday"]].etiqueta.startswith("café de olla")
            assert filas[ids["everyday"]].protegido is False
            for key in ("personal", "private"):
                assert filas[ids[key]].etiqueta == ""
                assert filas[ids[key]].protegido is True
            assert opened == [ids["everyday"]]  # personal/private sin abrir

            # Perfil ambient (default): conducta compartida intacta.
            opened.clear()
            groups = await facade.get_memory_inventory()
            filas = {
                f.candidate.memory_id: f for g in groups for f in g.filas
            }
            assert filas[ids["personal"]].etiqueta.startswith("los martes")
            assert filas[ids["personal"]].protegido is False
            assert ids["personal"] in opened
        finally:
            await db.close()


class TestPostCommitIntegrity:
    async def test_card_retrieval_failure_compensates(
        self, tmp_path: Path
    ) -> None:
        import asyncio

        db = await make_db(tmp_path)
        try:
            svc = service_for(db, Clock(NOW))
            target = await make_active(
                svc, db, "contenido base a", Sensitivity.EVERYDAY
            )
            facade = facade_for(svc)
            original = facade.get_pending_confirmation

            async def boom(session_id: str):  # noqa: ANN202
                raise RuntimeError("card boom")

            facade.get_pending_confirmation = boom
            result = await facade.propose_memory_correction(
                ref_for(target), "contenido nuevo"
            )
            assert result.kind == "unavailable"
            facade.get_pending_confirmation = original
            # La propuesta creada NO quedó viva; sin exclusión; reintentable.
            assert await facade.get_pending_confirmation("memoria-ui") is None
            assert await count(db, "proposal_reservations") == 0
            assert await count(db, "memory_exclusions") == 0
            assert (
                await facade.propose_memory_correction(ref_for(target), "otro")
            ).kind == "ok"
        finally:
            await db.close()

    async def test_card_none_compensates(self, tmp_path: Path) -> None:
        db = await make_db(tmp_path)
        try:
            svc = service_for(db, Clock(NOW))
            target = await make_active(
                svc, db, "contenido base b", Sensitivity.EVERYDAY
            )
            facade = facade_for(svc)
            original = facade.get_pending_confirmation

            async def none_card(session_id: str):  # noqa: ANN202
                return None

            facade.get_pending_confirmation = none_card
            result = await facade.propose_memory_correction(
                ref_for(target), "contenido nuevo"
            )
            assert result.kind == "stale"
            facade.get_pending_confirmation = original
            assert await count(db, "memories WHERE status='proposed'") == 0
            assert await count(db, "proposal_reservations") == 0
        finally:
            await db.close()

    async def test_cancellation_between_commit_and_card(
        self, tmp_path: Path
    ) -> None:
        import asyncio

        db = await make_db(tmp_path)
        try:
            svc = service_for(db, Clock(NOW))
            target = await make_active(
                svc, db, "contenido base c", Sensitivity.EVERYDAY
            )
            facade = facade_for(svc)
            original = facade.get_pending_confirmation
            entered = asyncio.Event()
            gate = asyncio.Event()

            async def gated(session_id: str):  # noqa: ANN202
                entered.set()
                await gate.wait()
                return await original(session_id)

            facade.get_pending_confirmation = gated
            task = asyncio.ensure_future(
                facade.propose_memory_correction(ref_for(target), "nuevo")
            )
            await entered.wait()   # el commit YA ocurrió; leyendo tarjeta
            task.cancel()          # cancelación exterior commit→tarjeta
            gate.set()
            with pytest.raises(asyncio.CancelledError):
                await task
            facade.get_pending_confirmation = original
            # Cero propuesta/reserva huérfana; sin exclusión.
            assert await count(db, "memories WHERE status='proposed'") == 0
            assert await count(db, "proposal_reservations") == 0
            assert await count(db, "memory_exclusions") == 0
        finally:
            await db.close()

    async def test_invalid_content_lengths(self, tmp_path: Path) -> None:
        db = await make_db(tmp_path)
        try:
            svc = service_for(db, Clock(NOW))
            target = await make_active(
                svc, db, "contenido base d", Sensitivity.EVERYDAY
            )
            facade = facade_for(svc)
            largo = await facade.propose_memory_correction(
                ref_for(target), "x" * 2001
            )
            assert largo.kind == "invalid_content"
            vacio = await facade.propose_memory_correction(
                ref_for(target), "   "
            )
            assert vacio.kind == "invalid_content"
            assert await count(db, "memories WHERE status='proposed'") == 0
        finally:
            await db.close()

    async def test_invalid_profile_fail_closed(self, tmp_path: Path) -> None:
        db = await make_db(tmp_path)
        try:
            svc = service_for(db, Clock(NOW))
            await make_active(
                svc, db, "los martes juega fútbol", Sensitivity.PERSONAL
            )
            facade = facade_for(svc)
            for invalido in ("ambient", "desktop_shared", object(), None):
                with pytest.raises(ValueError) as exc:
                    await facade.get_memory_inventory(invalido)
                # Error seguro: jamás contenido ni fallback ambiental.
                assert "los martes" not in str(exc.value)
        finally:
            await db.close()

    def test_result_card_invariants(self) -> None:
        import pydantic

        from asuna.interfaces.presentation.refs import PendingActionRef
        from asuna.interfaces.presentation.dtos import ConfirmCardDTO

        card = ConfirmCardDTO(
            ref=PendingActionRef(
                capability_kind="memory", session_id="memoria-ui",
                action_id="a1", row_version=0, action_kind="correct",
            ),
            lineas=("x",),
        )
        with pytest.raises(pydantic.ValidationError):
            MemoryCorrectionResult(kind="ok")            # ok EXIGE tarjeta
        with pytest.raises(pydantic.ValidationError):
            MemoryCorrectionResult(kind="stale", tarjeta=card)  # prohibida


class TestCompensationUnderCancellation:
    """La compensación post-commit corre PROTEGIDA: cancelar la tarea (una o
    varias veces) mientras `MemoryService.cancel` está bloqueado NO la
    interrumpe; la limpieza termina, la `CancelledError` se propaga solo AL
    FINAL (jamás se absorbe para devolver un resultado normal) y quedan cero
    propuestas, reservas y exclusiones."""

    async def _run_blocked_cancel(
        self, tmp_path: Path, card_behavior: str, caplog  # noqa: ANN001
    ) -> None:
        import asyncio

        from asuna.interfaces.presentation.dtos import ConfirmCardDTO
        from asuna.interfaces.presentation.refs import PendingActionRef

        db = await make_db(tmp_path)
        try:
            svc = service_for(db, Clock(NOW))
            target = await make_active(
                svc, db, "contenido compensable", Sensitivity.EVERYDAY
            )
            facade = facade_for(svc)

            async def card(session_id: str):  # noqa: ANN202
                if card_behavior == "raise":
                    raise RuntimeError("card boom")
                if card_behavior == "none":
                    return None
                return ConfirmCardDTO(          # tarjeta de OTRA sesión
                    ref=PendingActionRef(
                        capability_kind="memory", session_id="otra-sesion",
                        action_id="a1", row_version=0, action_kind="correct",
                    ),
                    lineas=("x",),
                )

            original_cancel = svc.cancel
            entered = asyncio.Event()
            gate = asyncio.Event()
            completed: list[bool] = []

            async def blocked_cancel(session_id: str):  # noqa: ANN202
                entered.set()
                await gate.wait()               # MemoryService.cancel bloqueado
                await original_cancel(session_id)
                completed.append(True)

            facade.get_pending_confirmation = card
            svc.cancel = blocked_cancel
            task = asyncio.ensure_future(
                facade.propose_memory_correction(ref_for(target), "nuevo")
            )
            await entered.wait()    # el commit YA ocurrió; compensación en curso
            for _ in range(3):      # cancelaciones repetidas
                task.cancel()
                await asyncio.sleep(0)
            assert not task.done()  # la limpieza resiste; sigue viva
            gate.set()              # se libera el bloqueo
            with pytest.raises(asyncio.CancelledError):
                await task          # se propaga SOLO después de la limpieza
            svc.cancel = original_cancel
            assert completed == [True]  # la limpieza TERMINÓ, una sola vez
            assert await count(db, "memories WHERE status='proposed'") == 0
            assert await count(db, "proposal_reservations") == 0
            assert await count(db, "memory_exclusions") == 0
            assert "contenido compensable" not in caplog.text
            assert "nuevo" not in caplog.text
        finally:
            await db.close()

    async def test_cancel_during_card_exception_compensation(
        self, tmp_path: Path, caplog  # noqa: ANN001
    ) -> None:
        await self._run_blocked_cancel(tmp_path, "raise", caplog)

    async def test_cancel_during_card_none_compensation(
        self, tmp_path: Path, caplog  # noqa: ANN001
    ) -> None:
        await self._run_blocked_cancel(tmp_path, "none", caplog)

    async def test_cancel_during_invalid_card_compensation(
        self, tmp_path: Path, caplog  # noqa: ANN001
    ) -> None:
        await self._run_blocked_cancel(tmp_path, "invalid", caplog)

    async def test_invalid_card_without_cancel_keeps_closed_result(
        self, tmp_path: Path
    ) -> None:
        """Sin cancelación, la compensación normal conserva su resultado
        CERRADO (tarjeta inválida → unavailable) y nada queda vivo."""
        from asuna.interfaces.presentation.dtos import ConfirmCardDTO
        from asuna.interfaces.presentation.refs import PendingActionRef

        db = await make_db(tmp_path)
        try:
            svc = service_for(db, Clock(NOW))
            target = await make_active(
                svc, db, "contenido ajeno", Sensitivity.EVERYDAY
            )
            facade = facade_for(svc)

            async def foreign_card(session_id: str):  # noqa: ANN202
                return ConfirmCardDTO(
                    ref=PendingActionRef(
                        capability_kind="memory", session_id="otra-sesion",
                        action_id="a1", row_version=0, action_kind="correct",
                    ),
                    lineas=("x",),
                )

            facade.get_pending_confirmation = foreign_card
            result = await facade.propose_memory_correction(
                ref_for(target), "nuevo"
            )
            assert result.kind == "unavailable"
            assert await count(db, "memories WHERE status='proposed'") == 0
            assert await count(db, "proposal_reservations") == 0
            assert await count(db, "memory_exclusions") == 0
        finally:
            await db.close()


class TestNoVsCancelSemantics:
    async def test_cancel_no_exclusion_reject_yes_exclusion(
        self, tmp_path: Path
    ) -> None:
        from asuna.interfaces.presentation.results import CommandStatus

        db = await make_db(tmp_path)
        try:
            svc = service_for(db, Clock(NOW))
            target = await make_active(
                svc, db, "contenido semantica", Sensitivity.EVERYDAY
            )
            facade = facade_for(svc)
            # «Cancelar»: cancelación explícita tipada SIN exclusión.
            r1 = await facade.propose_memory_correction(
                ref_for(target), "primer intento"
            )
            assert r1.kind == "ok"
            assert await facade.cancel_memory_correction() == "ok"
            assert await count(db, "memory_exclusions") == 0
            # «No»: rechazo REAL con exclusión legítima de 90 días.
            r2 = await facade.propose_memory_correction(
                ref_for(target), "segundo intento"
            )
            assert r2.kind == "ok"
            res = await facade.reject_pending_action(r2.tarjeta.ref)
            assert res.status is CommandStatus.OK
            assert await count(db, "memory_exclusions") == 1
        finally:
            await db.close()

    async def test_cancel_typed_unavailable_when_closing(self) -> None:
        facade = facade_for(_RaisingService(RuntimeError("x")))
        facade.begin_closing()
        assert await facade.cancel_memory_correction() == "unavailable"


class TestRevisionLineRealPath:
    async def test_reveal_carries_same_human_line(self, tmp_path: Path) -> None:
        from asuna.interfaces.presentation.results import CommandStatus

        db = await make_db(tmp_path)
        try:
            svc = service_for(db, Clock(NOW))
            await make_active(
                svc, db, "dato de salud muy sensible",
                Sensitivity.HIGHLY_SENSITIVE, category="salud",
                review_due_at=datetime(2026, 10, 18, tzinfo=timezone.utc),
            )
            facade = facade_for(svc)
            groups = await facade.get_memory_inventory(
                MemoryDisclosureProfile.DESKTOP_SHARED
            )
            fila = groups[0].filas[0]
            esperado = "Revisar antes del 18 de octubre de 2026"
            assert fila.revision_line == esperado
            # Revelación REAL reforzada: el detalle conserva la MISMA línea.
            primero = await facade.reveal_memory(fila.candidate)
            assert primero.status is CommandStatus.REINFORCE_NEEDED
            segundo = await facade.reveal_memory(
                fila.candidate, reinforced_ok=True
            )
            assert segundo.status is CommandStatus.OK
            assert segundo.detalle.revision_line == esperado
            # Qt jamás recibe ISO crudo en la línea humana.
            assert "2026-10" not in (segundo.detalle.revision_line or "")
        finally:
            await db.close()


class TestHonestDocstring:
    def test_detail_docstring_does_not_promise_windows_lock(self) -> None:
        doc = MemoryDetailDTO.__doc__ or ""
        assert "bloquear Windows" not in doc
        assert "NO se detecta" in doc
