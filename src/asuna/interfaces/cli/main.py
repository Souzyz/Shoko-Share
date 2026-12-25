"""CLI mínima de ASUNA: `python -m asuna chat`.

Conversación de texto real sobre el circuito completo (Persona, sesión,
memoria working, presupuesto, frontera segura y el proveedor configurado).
Muestra únicamente la respuesta de ASUNA; los avisos operativos (offline,
presupuesto agotado, autenticación, respuesta no persistida) se dicen de
forma honesta y sin contenido privado.

Comandos: /exit, /new (sesión nueva sin borrar las anteriores), /status.
El identificador de sesión vive en `data/cli_session` (escritura atómica,
0600 en POSIX).

Bloque 3B: `python -m asuna scheduler [--once|--status]` (proceso del
scheduler, independiente del chat y del LLM) y `python -m asuna reminders
list|show|done|snooze|cancel|edit|history` (gestión determinista). Ambos
exigen la clave maestra ANTES de operar (el contenido va cifrado); sin
ella fallan con un mensaje claro y el chat general sigue disponible.
`--help` no abre la base ni la red.
"""

from __future__ import annotations

import argparse
import asyncio
import ipaddress
import os
import secrets
import sys
import uuid
from pathlib import Path
from zoneinfo import ZoneInfo

from pydantic import ValidationError

from asuna import __version__
from asuna.app import AppConfigurationError, AppContext, build_app
from asuna.config.factory import build_settings
from asuna.config.locations import LocationsError, current_locations
from asuna.config.settings import AsunaSettings
from asuna.logging_bootstrap import (
    ConfigurationInvalidError,
    bootstrap_stage1,
    bootstrap_stage2,
    safe_validation_summary,
)
from asuna.persona.install import PersonaInstallError, ensure_factory_persona
from asuna.core.context_assembler import ContextAssemblyError
from asuna.core.conversation import ConversationError
from asuna.core.limit_notices import INTERFACE_ALMOST
from asuna.core.session import InvalidTurnError, SessionError
from asuna.llm.budget import (
    BudgetExceededError,
    BudgetUnavailableError,
)
from asuna.llm.pricing import PricingError
from asuna.llm.providers.base import (
    LLMAuthenticationError,
    LLMConnectionError,
    LLMProviderError,
    LLMRateLimitError,
    LLMSpendLimitError,
    LLMTimeoutError,
)

SESSION_FILE_NAME = "cli_session"


def _write_atomic_private(path: Path, content: str) -> None:
    """Escritura atómica (temporal + os.replace) con 0600 en POSIX."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f".{path.name}.tmp-{uuid.uuid4().hex}")
    temp.write_text(content, encoding="utf-8")
    if os.name == "posix":
        os.chmod(temp, 0o600)
    os.replace(temp, path)


def load_or_create_session_id(data_dir: Path) -> str:
    path = data_dir / SESSION_FILE_NAME
    if path.is_file():
        stored = path.read_text(encoding="utf-8").strip()
        if stored:
            return stored
    return new_session_id(data_dir)


def new_session_id(data_dir: Path) -> str:
    """Crea y persiste un id nuevo. Las sesiones anteriores no se borran:
    solo cambia el puntero de la CLI."""
    session_id = f"cli-{uuid.uuid4().hex[:12]}"
    _write_atomic_private(data_dir / SESSION_FILE_NAME, session_id + "\n")
    return session_id


class ChatCli:
    """Lógica de la conversación por consola, separada del bucle de I/O
    para poder probarse sin stdin."""

    def __init__(self, app: AppContext, session_id: str) -> None:
        self._app = app
        self.session_id = session_id

    async def handle_line(self, raw_line: str) -> tuple[list[str], bool]:
        """Devuelve (líneas a imprimir, seguir_conversando)."""
        line = raw_line.strip()
        if not line:
            return [], True
        if line == "/exit":
            return ["Hasta luego."], False
        if line == "/new":
            self.session_id = new_session_id(
                self._app.settings.paths.data_dir
            )
            return [f"Sesión nueva: {self.session_id}"], True
        if line == "/status":
            return await self._status(), True
        return await self._converse(line), True

    async def _status(self) -> list[str]:
        snapshot = await self._app.budget.snapshot()
        if self._app.provider.name == "local":
            local = self._app.settings.local
            active_model = (
                f"{local.effective_profile().model} (perfil {local.perfil})"
            )
        else:
            active_model = self._app.settings.llm.model
        return [
            f"Proveedor: {self._app.provider.name}",
            f"Modelo configurado: {active_model}",
            f"Sesión: {self.session_id}",
            (
                f"Presupuesto hoy: {snapshot.daily_spent_mxn} de "
                f"{snapshot.daily_limit_mxn} MXN; mes: "
                f"{snapshot.monthly_spent_mxn} de "
                f"{snapshot.monthly_limit_mxn} MXN ({snapshot.status.value})"
            ),
        ]

    async def _converse(self, line: str) -> list[str]:
        try:
            reply = await self._app.conversation.handle(self.session_id, line)
        except BudgetExceededError as error:
            until = "el día 1" if error.period == "mes" else "mañana"
            return [
                f"Presupuesto agotado: no haré llamadas nuevas hasta {until}. "
                "Para seguir antes, sube ASUNA_BUDGET__MONTHLY_LIMIT_MXN en "
                "tu .env y reinicia. Con `asuna gastos` ves en qué se fue."
            ]
        except BudgetUnavailableError:
            return [
                "No pude apuntar un gasto, así que dejé de hacer llamadas; "
                "revisa la base y reinicia antes de continuar."
            ]
        except LLMSpendLimitError as error:
            return [
                f"{error} Revísalo en la página de facturación del proveedor."
            ]
        except LLMAuthenticationError:
            return [
                "OpenAI rechazó la autenticación: revisa ASUNA_LLM__API_KEY "
                "en tu archivo .env local."
            ]
        except LLMConnectionError:
            if self._app.provider.name == "local":
                # Con proveedor local, "sin conexión" no significa sin
                # internet: significa que el runtime no está corriendo.
                return [
                    "No pude conectar con el runtime local: verifica que "
                    "esté iniciado (p. ej. Ollama) en la dirección loopback "
                    "configurada. Tu mensaje no se envió."
                ]
            return [
                "No pude conectar con el proveedor: parece que no hay "
                "internet (modo offline). Tu mensaje no se envió ni se cobró."
            ]
        except LLMTimeoutError:
            return [
                "El proveedor tardó demasiado y corté la llamada; tu mensaje "
                "no quedó guardado. Intenta de nuevo."
            ]
        except LLMRateLimitError:
            return [
                "El proveedor aplicó límite de tasa (429); espera un momento "
                "e intenta de nuevo."
            ]
        except InvalidTurnError as error:
            return [f"Mensaje no válido: {error}"]
        except (
            ConversationError,
            ContextAssemblyError,
            SessionError,
            LLMProviderError,
        ) as error:
            # Mensajes de dominio: seguros por construcción.
            return [f"No pude completar el intercambio: {error}"]

        lines = [reply.text]
        if not reply.complete:
            lines.append(
                "Aviso: la respuesta quedó INCOMPLETA (el proveedor la "
                "cortó); no se guardó en la sesión."
            )
        elif not reply.persisted:
            lines.append(
                "Aviso: esta respuesta NO quedó guardada en la sesión "
                f"({reply.persistence_error})."
            )
        if not reply.usage_recorded:
            lines.append(
                "Aviso: el costo de esta llamada NO quedó registrado; el "
                "presupuesto está en fail-closed hasta revisarlo."
            )
        if self._app.budget.take_warning():
            lines.append(f"Aviso: {INTERFACE_ALMOST}")
        return lines


_KEY_REQUIRED_MESSAGE = (
    "Los recordatorios requieren la clave maestra de cifrado y no está "
    "configurada (ASUNA_MASTER_KEY o ASUNA_MASTER_KEY_FILE). El chat "
    "general funciona sin ella; genera una con `asuna key generate` y "
    "consérvala tú. ASUNA jamás la genera sola."
)


def _load_key_or_none(settings: AsunaSettings):
    from asuna.security.secrets import MissingMasterKeyError, load_master_key

    try:
        return load_master_key(settings)
    except MissingMasterKeyError:
        return None


async def _open_reminder_stack(settings: AsunaSettings, key: bytes):
    """(db, service, crypto) con migraciones aplicadas."""
    from asuna.core.reminders.service import ReminderService
    from asuna.security.crypto import FieldCrypto
    from asuna.storage.db import Database
    from asuna.storage.migrations_runner import apply_migrations
    from asuna.storage.repos.pending_actions import PendingActionsRepo
    from asuna.storage.repos.reminders import RemindersRepo

    db = Database(settings.paths.db_file)
    try:
        await apply_migrations(db)
        crypto = FieldCrypto(key)
        service = ReminderService(
            RemindersRepo(db),
            PendingActionsRepo(db),
            crypto,
            timezone_name=settings.timezone,
            ttl_minutes=settings.ttl.pending_action_minutes,
            show_toast_content=settings.notifications.show_content,
        )
        return db, service, crypto
    except BaseException:
        await db.close()
        raise


async def run_scheduler(
    settings: AsunaSettings,
    *,
    once: bool = False,
    status: bool = False,
    adapter=None,
) -> int:
    """Proceso del scheduler: `python -m asuna scheduler`. No usa LLM."""
    from asuna.interfaces.notifications.factory import (
        build_notification_adapter,
    )
    from asuna.scheduler.service import SchedulerService
    from asuna.security.crypto import FieldCrypto
    from asuna.storage.db import Database
    from asuna.storage.migrations_runner import apply_migrations
    from asuna.storage.repos.job_runs import JobRunsRepo
    from asuna.storage.repos.reminders import RemindersRepo

    key = _load_key_or_none(settings)
    if key is None:
        print(_KEY_REQUIRED_MESSAGE, file=sys.stderr)
        return 2
    db = Database(settings.paths.db_file)
    active_adapter = (
        adapter
        if adapter is not None
        else build_notification_adapter(settings.notifications)
    )
    try:
        await apply_migrations(db)
        repo = RemindersRepo(db)
        scheduler = SchedulerService(
            repo,
            JobRunsRepo(db),
            FieldCrypto(key),
            active_adapter,
            timezone_name=settings.timezone,
            lease_seconds=settings.scheduler.lease_seconds,
            max_attempts=settings.scheduler.max_attempts,
            poll_cap_s=settings.scheduler.poll_cap_s,
            show_content=settings.notifications.show_content,
        )
        if status:
            active = await repo.list_by_status(
                ("scheduled", "claimed", "delivered")
            )
            print(f"Recordatorios activos: {len(active)}")
            next_fire = await repo.min_next_fire()
            if next_fire is None:
                print("Próximo vencimiento: ninguno")
            else:
                print(f"Próximo vencimiento (UTC): {next_fire.isoformat()}")
            print(f"Backend de notificaciones: {active_adapter.name}")
            return 0
        if once:
            result = await scheduler.run_once()
            print(
                "Pasada única: reclamados="
                f"{result.claimed}, enviados={result.submitted}, "
                f"duplicados={result.duplicates}, "
                f"fallos={result.failed_attempts}, "
                f"leases recuperados={result.recovered_leases}"
            )
            # Código != 0 si hubo fallos de entrega (decisión 5): un
            # recordatorio pendiente de reintento no se reporta como éxito.
            # El conteo seguro ya se imprimió; 3 distingue de la clave
            # ausente (2). Sin contenido personal en la salida.
            return 3 if result.failed_attempts > 0 else 0
        print(
            "Scheduler de ASUNA corriendo (Ctrl+C para salir). Backend: "
            f"{active_adapter.name}"
        )
        stop = asyncio.Event()
        await scheduler.run_forever(stop)
        return 0
    finally:
        await db.close()
        await active_adapter.close()


def _print_view(view) -> None:
    print(f"[{view.id[:8]}] ({view.status}) {view.content}")
    print(f"    Próximo: {view.local_line}")
    print(f"    Recurrencia: {view.recurrence_line}")


async def _resolve_id(service, prefix: str) -> str:
    from asuna.core.reminders.models import ReminderError

    views = await service.list_reminders(include_finished=True)
    matches = [v.id for v in views if v.id.startswith(prefix)]
    if len(matches) != 1:
        raise ReminderError(
            f"Identificador ambiguo o inexistente: {prefix!r} "
            f"({len(matches)} coincidencias). Usa `reminders list --todos`."
        )
    return matches[0]


async def run_reminders(settings: AsunaSettings, args) -> int:
    """Gestión determinista: `python -m asuna reminders ...`. Sin LLM."""
    from asuna.core.reminders.models import ReminderError
    from asuna.core.reminders.service import ProposalIncompleteError

    key = _load_key_or_none(settings)
    if key is None:
        print(_KEY_REQUIRED_MESSAGE, file=sys.stderr)
        return 2
    db, service, _ = await _open_reminder_stack(settings, key)
    try:
        command = args.reminders_command
        try:
            if command == "list":
                views = await service.list_reminders(
                    include_finished=getattr(args, "todos", False)
                )
                if not views:
                    print("Sin recordatorios.")
                for view in views:
                    _print_view(view)
                return 0
            reminder_id = await _resolve_id(service, args.id)
            if command == "show":
                _print_view(await service.get_view(reminder_id))
                return 0
            if command == "history":
                for event in await service.history(reminder_id):
                    extra = (
                        f" (omitidas: {event.missed_count})"
                        if event.missed_count
                        else ""
                    )
                    print(
                        f"{event.occurred_at.isoformat()} "
                        f"{event.event_kind}{extra}"
                    )
                return 0
            if command == "done":
                await service.complete(reminder_id)
                print(f"Completado: {reminder_id[:8]}")
                return 0
            if command == "snooze":
                await service.snooze(reminder_id, args.minutos)
                print(
                    f"Pospuesto {args.minutos} min: {reminder_id[:8]}"
                )
                return 0
            if command == "cancel":
                if not args.si:
                    _print_view(await service.get_view(reminder_id))
                    print(
                        "Confirmación requerida: reejecuta con --si para "
                        "cancelarlo."
                    )
                    return 1
                await service.cancel(reminder_id)
                print(f"Cancelado: {reminder_id[:8]}")
                return 0
            if command == "edit":
                if not args.si:
                    for line in await service.edit_preview(
                        reminder_id, args.texto
                    ):
                        print(line)
                    print(
                        "Confirmación requerida: reejecuta con --si para "
                        "aplicar la edición."
                    )
                    return 1
                evidence = await service.edit_apply(reminder_id, args.texto)
                print(f"Editado: nuevo id {evidence.action_id[:8]}")
                return 0
            print(f"Comando desconocido: {command}", file=sys.stderr)
            return 1
        except ProposalIncompleteError as error:
            print(f"Falta información: {error.question.value}")
            return 1
        except ReminderError as error:
            # Mensajes de dominio: seguros por construcción.
            print(str(error), file=sys.stderr)
            return 1
    finally:
        await db.close()


async def _open_memory_service(settings: AsunaSettings, key: bytes):
    from asuna.core.memory.service import MemoryService
    from asuna.security.crypto import FieldCrypto
    from asuna.security.keyed_digest import KeyedDigest
    from asuna.storage.db import Database
    from asuna.storage.migrations_runner import apply_migrations
    from asuna.storage.repos.memories import MemoriesRepo
    from asuna.storage.repos.memory_exclusions import MemoryExclusionsRepo
    from asuna.storage.repos.memory_selections import MemorySelectionsRepo
    from asuna.storage.repos.proposal_reservations import (
        ProposalReservationsRepo,
    )

    db = Database(settings.paths.db_file)
    try:
        await apply_migrations(db)
        mem = settings.memory_functional
        service = MemoryService(
            MemoriesRepo(db),
            MemoryExclusionsRepo(db),
            ProposalReservationsRepo(db),
            FieldCrypto(key),
            KeyedDigest(key),
            owner_id=settings.identity.owner_id,
            proposal_ttl_minutes=mem.proposal_ttl_minutes,
            exclusion_days=mem.exclusion_days,
            max_proposals_per_hour=mem.max_proposals_per_hour,
            review_days=mem.review_days,
            selections=MemorySelectionsRepo(db),
        )
        return db, service
    except BaseException:
        await db.close()
        raise


def _is_yes(text: str) -> bool:
    return text.strip().lower() in ("si", "sí", "s", "confirmo")


async def _run_memory_correct(service, args) -> int:
    """Corrección por CLI: el contenido nuevo se pide INTERACTIVAMENTE (nunca
    por argumento, para no dejarlo en el historial del shell ni en la lista
    de procesos). `reader`/`asker` inyectables para pruebas."""
    from asuna.core.memory.models import MemoryError

    target = await service._resolve_prefix(args.id)  # existencia + prefijo
    reader = getattr(args, "reader", None) or (lambda prompt: input(prompt))
    asker = getattr(args, "asker", None) or (lambda prompt: input(prompt))
    new_content = reader("Nuevo contenido: ").strip()
    if not new_content:
        print("Sin contenido: no se corrigió nada.", file=sys.stderr)
        return 1
    session = f"cli-correct:{target.id}"
    try:
        outcome = await service.propose_correction(session, target.id, new_content)
    except MemoryError as error:
        print(str(error), file=sys.stderr)
        return 1
    for line in outcome.preview_lines:
        print(line)
    # Confirmación: una vez, o reforzada (dos) si el contenido es sensible.
    confirms = 2 if outcome.reinforced else 1
    for i in range(confirms):
        prompt = (
            "Confírmalo otra vez (si/no): "
            if i == 1
            else "¿Confirmas la corrección? (si/no): "
        )
        if not _is_yes(asker(prompt)):
            await service.cancel_proposal(session)
            print("Cancelado; nada cambió.")
            return 1
        result = await service.confirm(session)
    print("Listo, lo corregí.")
    return 0



_LINKS_SESSION = "cli-links"
_LINKS_CONFIRM_HINT = (
    "Confirma con:  python -m asuna memories links confirm\n"
    "O rechaza con: python -m asuna memories links reject"
)
_LINKS_OUTCOMES = {
    "no_proposal": "No hay ninguna propuesta de enlace pendiente.",
    "expired": "La propuesta expiró; propónla de nuevo.",
    "endpoint_changed": (
        "Uno de los recuerdos cambió desde la vista previa; no relacioné nada. "
        "Propónlo de nuevo para revisarlo."
    ),
    "endpoint_gone": "Uno de los recuerdos ya no existe; no relacioné nada.",
    "already_exists": "Esos dos recuerdos ya estaban relacionados.",
    "discordant": "La propuesta no es íntegra; no relacioné nada. Recházala.",
    "pair_mismatch": "La propuesta no es íntegra; no relacioné nada. Recházala.",
    "link_gone": "Ese enlace ya no existe; no lo reconfirmé.",
    "link_changed": "Ese enlace cambió; no lo reconfirmé. Propón la reconfirmación de nuevo.",
    "target_discordant": (
        "El enlace que quieres reconfirmar no es íntegro; no lo reconfirmé ni lo "
        "reparé. Rechaza la propuesta con: python -m asuna memories links reject"
    ),
}


async def _run_memory_links(db, memory_service, settings: AsunaSettings, key: bytes, args) -> int:
    """Enlaces explícitos entre recuerdos por identificador (M2-B1). Sin LLM,
    sin lenguaje natural: la propuesta y la confirmación son dos comandos, y
    toda mutación se confirma (`confirm` o `--si`)."""
    from asuna.core.memory.links import (
        ENDPOINT_UNAVAILABLE_MESSAGE,
        MemoryLinkService,
    )
    from asuna.core.memory.models import MemoryError, MemoryNotFoundError
    from asuna.security.crypto import FieldCrypto
    from asuna.security.keyed_digest import KeyedDigest
    from asuna.storage.repos.memories import MemoriesRepo
    from asuna.storage.repos.memory_links import MemoryLinksRepo
    from asuna.storage.repos.proposal_reservations import (
        ProposalReservationsRepo,
    )

    mem = settings.memory_functional
    links = MemoryLinkService(
        MemoryLinksRepo(db), MemoriesRepo(db), ProposalReservationsRepo(db),
        FieldCrypto(key), KeyedDigest(key), owner_id=settings.identity.owner_id,
        proposal_ttl_minutes=mem.proposal_ttl_minutes,
        max_proposals_per_hour=mem.max_proposals_per_hour,
    )

    async def recuerdo_por_prefijo(prefix: str) -> str:
        # Un prefijo inexistente o ambiguo recibe el MISMO mensaje que un
        # extremo no revelable: la resolución no distingue casos.
        try:
            return (await memory_service._resolve_prefix(prefix)).id  # noqa: SLF001
        except MemoryNotFoundError as error:
            raise MemoryError(ENDPOINT_UNAVAILABLE_MESSAGE) from error

    command = args.links_command
    try:
        if command == "propose":
            a = await recuerdo_por_prefijo(args.a)
            b = await recuerdo_por_prefijo(args.b)
            outcome = await links.propose(_LINKS_SESSION, a, b)
            for line in outcome.preview_lines:
                print(line)
            print(_LINKS_CONFIRM_HINT)
            return 0
        if command == "reconfirm":
            link_id = await links.resolve_prefix(args.id)
            outcome = await links.propose_reconfirmation(_LINKS_SESSION, link_id)
            for line in outcome.preview_lines:
                print(line)
            print(_LINKS_CONFIRM_HINT)
            return 0
        if command == "confirm":
            result = await links.confirm(_LINKS_SESSION)
            if result.kind in ("activated", "reconfirmed"):
                verbo = ("Listo, los relacioné." if result.kind == "activated"
                         else "Listo, reconfirmé la relación.")
                print(f"{verbo} Enlace {result.link_id}")
                if result.estado_posterior == "retirado":
                    print("Aviso: justo después el enlace se retiró (por ejemplo, "
                          "porque se olvidó uno de los recuerdos).")
                elif result.estado_posterior == "desactualizado":
                    print("Aviso: justo después el enlace dejó de estar vigente "
                          f"({result.view.motivo}).")
                return 0
            print(_LINKS_OUTCOMES.get(result.kind, "No relacioné nada."))
            return 1
        if command == "reject":
            if await links.reject(_LINKS_SESSION):
                print("Cancelado; nada cambió.")
                return 0
            print(_LINKS_OUTCOMES["no_proposal"])
            return 1
        if command == "list":
            page = await links.list(limit=max(1, int(getattr(args, "limit", 20) or 20)))
            if not page.views:
                print("Sin enlaces.")
            for view in page.views:
                estado = "vigente" if view.vigente else f"desactualizado ({view.motivo})"
                print(f"[{view.link_id[:8]}] {view.kind.value} · {estado} · {view.date}")
                print(f"    A [{view.a.memory_id[:8]}] {view.a.label}")
                print(f"    B [{view.b.memory_id[:8]}] {view.b.label}")
            if page.next is not None:
                print("(hay más enlaces; amplía --limit)")
            return 0
        if command == "unlink":
            if not args.si:
                print(
                    "Confirmación requerida: reejecuta con --si para "
                    "desvincularlos."
                )
                return 1
            link_id = await links.resolve_prefix(args.id)
            await links.unlink(link_id)
            print("Listo, los desvinculé. Los recuerdos siguen guardados.")
            return 0
        print(f"Comando desconocido: links {command}", file=sys.stderr)
        return 1
    except MemoryError as error:
        print(str(error), file=sys.stderr)
        return 1


async def run_memories(settings: AsunaSettings, args) -> int:
    """Gestión determinista de memoria: `python -m asuna memories ...`."""
    from asuna.core.memory.models import MemoryError
    from asuna.storage.repos.memory_exclusions import MemoryExclusionsRepo

    key = _load_key_or_none(settings)
    if key is None:
        print(_KEY_REQUIRED_MESSAGE, file=sys.stderr)
        return 2
    db, service = await _open_memory_service(settings, key)
    try:
        command = args.memories_command
        try:
            if command == "list":
                summaries = await service.summaries()
                if not summaries:
                    print("Sin recuerdos guardados.")
                for s in summaries:
                    review = f" [revisar: {s.review_due}]" if s.review_due else ""
                    print(
                        f"[{s.id[:8]}] ({s.sensitivity.value}/"
                        f"{s.category_general.value}) {s.label}{review}"
                    )
                return 0
            if command == "show":
                view = await service.show(args.id, reveal_sensitive=args.si)
                print(f"[{view.id[:8]}] ({view.sensitivity.value})")
                print(f"    {view.content}")
                return 0
            if command == "forget":
                if not args.si:
                    print(
                        "Confirmación requerida: reejecuta con --si para "
                        "olvidarlo de forma permanente."
                    )
                    return 1
                await service.forget_by_prefix(args.id)
                print("Listo, lo olvidé.")
                return 0
            if command == "correct":
                return await _run_memory_correct(service, args)
            if command == "exclusions":
                exrepo = MemoryExclusionsRepo(db)
                if getattr(args, "clear", False):
                    n = await exrepo.clear(settings.identity.owner_id)
                    print(f"Exclusiones eliminadas: {n}")
                    return 0
                metas = await exrepo.list_meta(settings.identity.owner_id)
                if not metas:
                    print("Sin exclusiones.")
                for m in metas:
                    print(
                        f"[{m.id[:8]}] {m.category_general} "
                        f"rechazado={m.rejected_at.date().isoformat()} "
                        f"expira={m.expires_at.date().isoformat()}"
                    )
                return 0
            if command == "links":
                return await _run_memory_links(db, service, settings, key, args)
            print(f"Comando desconocido: {command}", file=sys.stderr)
            return 1
        except MemoryError as error:
            print(str(error), file=sys.stderr)
            return 1
    finally:
        await db.close()


async def run_chat(settings: AsunaSettings) -> int:
    app = await build_app(settings)
    try:
        session_id = load_or_create_session_id(settings.paths.data_dir)
        cli = ChatCli(app, session_id)
        print("ASUNA lista. Comandos: /exit, /new, /status")
        while True:
            try:
                raw = await asyncio.to_thread(input, "Tú: ")
            except (EOFError, KeyboardInterrupt):
                print()
                break
            lines, keep_going = await cli.handle_line(raw)
            for line in lines:
                print(line)
            if not keep_going:
                break
        return 0
    finally:
        await app.close()


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


async def run_glasses(settings: AsunaSettings) -> int:
    """Servicio de la app del iPhone: `python -m asuna glasses serve`."""
    import uvicorn

    from asuna.interfaces.api.gastos import add_spending_routes
    from asuna.interfaces.api.glasses import create_glasses_app
    from asuna.interfaces.api.shoko import add_shoko_routes
    from asuna.interfaces.presentation.facade import PresentationFacade

    glasses = settings.glasses
    if glasses.token is None:
        print(
            "Falta la clave de las gafas: genera una con `asuna glasses "
            "token` y ponla en ASUNA_GLASSES__TOKEN.",
            file=sys.stderr,
        )
        return 2
    app = await build_app(settings, for_phone=True)
    if not app.conversation.photos_available:
        print(
            "Aviso: el proveedor configurado no puede ver fotos. El chat sí "
            "funciona; para las fotos elige uno con visión.",
            file=sys.stderr,
        )
    if app.memory_service is None:
        print("Aviso: sin clave maestra no hay recuerdos.", file=sys.stderr)
    if not _is_loopback(glasses.host):
        print(
            "Aviso: el servicio habla HTTP sin cifrar y quedará visible en la "
            "red. Es más seguro dejarlo en 127.0.0.1 detrás de un túnel HTTPS.",
            file=sys.stderr,
        )
    print(f"Servicio del iPhone en http://{glasses.host}:{glasses.port}")
    key = _load_key_or_none(settings)
    chores: asyncio.Task | None = None

    async def close() -> None:
        if chores is not None:
            chores.cancel()
            await asyncio.gather(chores, return_exceptions=True)
        await app.close()

    service = create_glasses_app(
        app.conversation, glasses, on_close=close, budget=app.budget)
    facade = PresentationFacade.from_app(app)
    add_shoko_routes(
        service, app.conversation, facade, glasses.session_id,
        memories=app.memory_service is not None, zone=ZoneInfo(settings.timezone))
    add_spending_routes(service, facade, settings.pricing)
    if key is not None:
        from asuna.interfaces.api.memoria import add_memory_routes
        from asuna.shared_memory.composition import build_shared_memory, nightly

        shared = build_shared_memory(settings, app.db, key)
        service.state.door.devices = shared.devices
        add_memory_routes(
            service, shared.store, timezone_name=settings.timezone, backups=shared.backups,
            notes=shared.notes)
        if shared.backups is None:
            print("Aviso: la memoria no se está respaldando. Mira `asuna memoria estado`.",
                  file=sys.stderr)
        chores = asyncio.create_task(nightly(shared, settings, key))
    # `app.close` va en el ciclo de vida del servidor: uvicorn relanza la señal
    # de apagado al terminar y lo que quedara para después no llegaría a correr.
    server = uvicorn.Server(uvicorn.Config(
        service, host=glasses.host, port=glasses.port, access_log=False, log_level="warning",
    ))
    service.state.door.is_closing = lambda: server.should_exit
    await server.serve()
    return 0


_AUTOSTART_STATUS_TEXT = {
    "enabled": "Inicio con Windows: ACTIVADO (acceso administrado por ASUNA).",
    "off": "Inicio con Windows: desactivado.",
    "foreign": (
        "Inicio con Windows: hay un acceso ASUNA.lnk que ASUNA no administra; "
        "no se toca. Revísalo tú si no lo reconoces."
    ),
}
_AUTOSTART_ON_TEXT = {
    "enabled": "Listo: ASUNA arrancará al iniciar sesión en Windows.",
    "conflict": (
        "No se activó: ya existe un ASUNA.lnk ajeno (o un enlace/reparse) en la "
        "carpeta de Inicio. No lo sobrescribo; retíralo tú si quieres activarlo."
    ),
}
_AUTOSTART_OFF_TEXT = {
    "disabled": "Listo: ASUNA ya no arrancará con Windows.",
    "already_off": "El inicio con Windows ya estaba desactivado.",
    "left_foreign": (
        "No había un acceso administrado por ASUNA; el ASUNA.lnk existente no es "
        "nuestro (ajeno, enlace o destino distinto) y se dejó intacto."
    ),
}


def run_autostart(args, manager=None) -> int:  # noqa: ANN001
    """Inicio con Windows: `autostart --on|--off|--status`. No abre base,
    proveedor, clave ni logging: `--status` no crea logs ni modifica nada.
    `manager` es inyectable para probar sin tocar la carpeta de Inicio real."""
    if manager is None:
        from asuna.interfaces.desktop.autostart import (
            AutostartUnavailableError,
            default_manager,
        )

        try:
            manager = default_manager()
        except AutostartUnavailableError as error:
            # Desarrollo o sin APPDATA: negativa tipada y segura, cero escritura.
            print(f"Inicio con Windows no disponible: {error}", file=sys.stderr)
            return 0 if args.status else 1
    if args.status:
        print(_AUTOSTART_STATUS_TEXT[manager.status()])
        return 0
    if args.on:
        result = manager.enable()
        print(_AUTOSTART_ON_TEXT[result])
        return 0 if result == "enabled" else 1
    result = manager.disable()
    print(_AUTOSTART_OFF_TEXT[result])
    return 0


def _load_settings_for_run() -> AsunaSettings:
    """Prepara una ejecución REAL: resuelve las ubicaciones del proceso, arranca
    el logging en dos etapas y construye Settings. Ante configuración inválida
    registra un resumen SEGURO (tipo + nombres de campos, jamás valores ni el
    error crudo) y relanza `ConfigurationInvalidError`. Se llama SOLO dentro de
    las ramas de ejecución real, tras `parse_args`: `--help` nunca llega aquí."""
    locations = current_locations()
    log = bootstrap_stage1(locations)
    try:
        settings = build_settings(locations=locations)
    except ValidationError as error:
        fields = safe_validation_summary(error)
        log.error(
            "Configuración inválida (%s); campos afectados: %s",
            type(error).__name__,
            ", ".join(fields) or "(raíz)",
        )
        raise ConfigurationInvalidError(fields) from None
    except ValueError as error:
        # Fuente de configuración rechazada (p. ej. defaults.yaml): su mensaje
        # podría arrastrar valores, así que solo se registra el tipo.
        log.error("Configuración inválida (%s).", type(error).__name__)
        raise ConfigurationInvalidError(()) from None
    bootstrap_stage2(settings)
    # Primer arranque: instala la Persona de fábrica si aún no existe. Un fallo
    # degrada (PersonaLoader dará luego un error claro si de veras falta).
    try:
        if ensure_factory_persona(settings.paths.persona_dir):
            log.info("Persona de fábrica instalada en el primer arranque.")
    except (PersonaInstallError, OSError):
        log.warning("No se pudo instalar la Persona de fábrica; se continúa.")
    return settings


def build_parser() -> argparse.ArgumentParser:
    """Parser completo de la CLI, sin efectos: ni Settings, ni base, ni
    logging. `main()` lo usa; las pruebas lo auditan."""
    parser = argparse.ArgumentParser(
        prog="asuna", description="ASUNA — asistente personal del usuario"
    )
    # `--version` responde y sale DURANTE el parseo: jamás resuelve
    # ubicaciones, ni abre base, clave, proveedor, logging o `data/`.
    parser.add_argument(
        "--version", action="version", version=f"ASUNA {__version__}"
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("chat", help="Conversación de texto con ASUNA")
    subparsers.add_parser(
        "gastos", help="Cuánto va del tope del mes, y cuánto fue de voz (sin LLM)"
    )

    scheduler_parser = subparsers.add_parser(
        "scheduler",
        help="Proceso del scheduler de recordatorios (sin LLM)",
    )
    scheduler_parser.add_argument(
        "--once", action="store_true", help="Una sola pasada y salir"
    )
    scheduler_parser.add_argument(
        "--status", action="store_true", help="Diagnóstico sin entregar"
    )

    reminders_parser = subparsers.add_parser(
        "reminders", help="Gestión determinista de recordatorios (sin LLM)"
    )
    reminders_sub = reminders_parser.add_subparsers(
        dest="reminders_command", required=True
    )
    list_parser = reminders_sub.add_parser("list", help="Listar activos")
    list_parser.add_argument(
        "--todos", action="store_true", help="Incluir terminados"
    )
    for name, help_text in (
        ("show", "Ver un recordatorio"),
        ("history", "Historial de eventos"),
        ("done", "Marcar completado"),
    ):
        sub = reminders_sub.add_parser(name, help=help_text)
        sub.add_argument("id", help="Id (o prefijo único)")
    snooze_parser = reminders_sub.add_parser("snooze", help="Posponer")
    snooze_parser.add_argument("id", help="Id (o prefijo único)")
    snooze_parser.add_argument("minutos", type=int)
    cancel_parser = reminders_sub.add_parser(
        "cancel", help="Cancelar (requiere --si)"
    )
    cancel_parser.add_argument("id", help="Id (o prefijo único)")
    cancel_parser.add_argument(
        "--si", action="store_true", help="Confirmación explícita"
    )
    edit_parser = reminders_sub.add_parser(
        "edit", help="Editar con nueva confirmación (requiere --si)"
    )
    edit_parser.add_argument("id", help="Id (o prefijo único)")
    edit_parser.add_argument("texto", help="Nuevo contenido y horario")
    edit_parser.add_argument(
        "--si", action="store_true", help="Confirmación explícita"
    )

    desktop_parser = subparsers.add_parser(
        "desktop", help="Interfaz Desktop de ASUNA (Windows)"
    )
    desktop_parser.add_argument(
        "--screenshots",
        metavar="DIR",
        help=(
            "Genera las capturas del checkpoint visual (fachada falsa, sin "
            "datos reales) en DIR y sale, sin abrir la interfaz."
        ),
    )

    key_parser = subparsers.add_parser(
        "key", help="Utilidades de la clave maestra (sin guardar nada)"
    )
    key_sub = key_parser.add_subparsers(dest="key_command", required=True)
    key_sub.add_parser(
        "generate",
        help=(
            "Genera y MUESTRA una clave Fernet nueva. Solo la imprime: "
            "instalarla y respaldarla es decisión del usuario."
        ),
    )

    glasses_parser = subparsers.add_parser(
        "glasses", help="Servicio para la app del iPhone: chat, recuerdos y fotos"
    )
    glasses_sub = glasses_parser.add_subparsers(
        dest="glasses_command", required=True
    )
    glasses_sub.add_parser(
        "token", help="Genera y MUESTRA una clave de emparejamiento nueva"
    )
    glasses_sub.add_parser("serve", help="Atiende a la app del iPhone")

    from asuna.interfaces.cli.memoria import add_memory_parser

    add_memory_parser(subparsers)

    autostart_parser = subparsers.add_parser(
        "autostart", help="Inicio con Windows administrado por ASUNA"
    )
    autostart_group = autostart_parser.add_mutually_exclusive_group(required=True)
    autostart_group.add_argument(
        "--on", action="store_true", help="Activar el inicio con Windows"
    )
    autostart_group.add_argument(
        "--off", action="store_true", help="Desactivar el inicio administrado"
    )
    autostart_group.add_argument(
        "--status", action="store_true", help="Estado, sin modificar nada"
    )

    memories_parser = subparsers.add_parser(
        "memories", help="Gestión de la memoria personal (sin LLM)"
    )
    memories_sub = memories_parser.add_subparsers(
        dest="memories_command", required=True
    )
    memories_sub.add_parser("list", help="Inventario seguro")
    show_mem = memories_sub.add_parser("show", help="Ver un recuerdo")
    show_mem.add_argument("id", help="Id (o prefijo único)")
    show_mem.add_argument(
        "--si", action="store_true", help="Revelar contenido sensible"
    )
    forget_mem = memories_sub.add_parser(
        "forget", help="Olvidar (requiere --si)"
    )
    forget_mem.add_argument("id", help="Id (o prefijo único)")
    forget_mem.add_argument(
        "--si", action="store_true", help="Confirmación explícita"
    )
    correct_mem = memories_sub.add_parser(
        "correct", help="Corregir (el contenido se pide de forma interactiva)"
    )
    correct_mem.add_argument("id", help="Id (o prefijo único)")
    excl = memories_sub.add_parser(
        "exclusions", help="Listar o limpiar exclusiones"
    )
    excl.add_argument(
        "--clear", action="store_true", help="Eliminar todas las exclusiones"
    )
    links_parser = memories_sub.add_parser(
        "links", help="Enlaces explícitos entre recuerdos, por identificador (sin LLM)"
    )
    links_sub = links_parser.add_subparsers(dest="links_command", required=True)
    propose_link = links_sub.add_parser(
        "propose", help="Proponer «relacionado_con» entre dos recuerdos"
    )
    propose_link.add_argument("a", help="Id (o prefijo único) del primer recuerdo")
    propose_link.add_argument("b", help="Id (o prefijo único) del segundo recuerdo")
    links_sub.add_parser("confirm", help="Confirmar la propuesta pendiente")
    links_sub.add_parser("reject", help="Rechazar la propuesta pendiente")
    list_links = links_sub.add_parser("list", help="Listar enlaces activos (acotado)")
    list_links.add_argument("--limit", type=int, default=20, help="Máximo de enlaces")
    unlink = links_sub.add_parser("unlink", help="Desvincular (requiere --si)")
    unlink.add_argument("id", help="Id (o prefijo único) del enlace")
    unlink.add_argument("--si", action="store_true", help="Confirmación explícita")
    reconfirm = links_sub.add_parser(
        "reconfirm", help="Proponer la reconfirmación de un enlace desactualizado"
    )
    reconfirm.add_argument("id", help="Id (o prefijo único) del enlace")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        # Ejecuciones reales: se resuelven ubicaciones, se arranca el logging en
        # dos etapas y se construye Settings DENTRO de cada rama, tras
        # `parse_args`, para que `--help` y las operaciones informativas no
        # toquen Settings ni creen logs/directorios.
        if args.command == "chat":
            settings = _load_settings_for_run()
            return asyncio.run(run_chat(settings))
        if args.command == "gastos":
            from asuna.interfaces.cli.spending import run_spending

            return asyncio.run(run_spending(_load_settings_for_run()))
        if args.command == "scheduler":
            settings = _load_settings_for_run()
            return asyncio.run(
                run_scheduler(settings, once=args.once, status=args.status)
            )
        if args.command == "reminders":
            settings = _load_settings_for_run()
            return asyncio.run(run_reminders(settings, args))
        if args.command == "memories":
            settings = _load_settings_for_run()
            return asyncio.run(run_memories(settings, args))
        if args.command == "key":
            # `key generate` SOLO imprime la clave (más salto final) y sale:
            # no carga `.env`, Settings, locations, base, logging, proveedor
            # ni scheduler; no crea directorios ni archivos; cero red. La
            # clave jamás viaja a logs ni a stderr.
            from asuna.security.secrets import generate_master_key

            print(generate_master_key())
            return 0
        if args.command == "glasses":
            if args.glasses_command == "token":
                # Igual que `key generate`: solo imprime, no guarda nada.
                print(secrets.token_urlsafe(32))
                return 0
            settings = _load_settings_for_run()
            return asyncio.run(run_glasses(settings))
        if args.command == "memoria":
            from asuna.interfaces.cli.memoria import run_memory

            only_prints = getattr(args, "respaldo_command", None) == "clave"
            return asyncio.run(
                run_memory(None if only_prints else _load_settings_for_run(), args))
        if args.command == "autostart":
            # No abre base, proveedor, clave ni logging: gestión local del acceso.
            return run_autostart(args)
        if args.command == "desktop":
            if getattr(args, "screenshots", None):
                from asuna.interfaces.desktop.screenshots import render_all

                saved = render_all(args.screenshots)
                print(f"Capturas generadas: {len(saved)} en {args.screenshots}")
                return 0
            from asuna.interfaces.desktop.app import run_desktop

            return run_desktop()
    except KeyboardInterrupt:
        print("\nHasta luego.")
        return 0
    except LocationsError as error:
        # Ubicación de datos indeterminable (mensaje ya seguro, sin valores).
        print(f"No se pudo arrancar: {error}", file=sys.stderr)
        return 2
    except ConfigurationInvalidError as error:
        # Mensaje SEGURO: solo nombres de campos; ningún valor de entrada.
        detalle = ", ".join(error.fields) if error.fields else "(configuración general)"
        print(
            "Configuración inválida. Revisa estos campos: "
            f"{detalle}. Ningún otro dato se muestra por seguridad.",
            file=sys.stderr,
        )
        return 2
    except (AppConfigurationError, PricingError) as error:
        print(f"Configuración incompleta: {error}", file=sys.stderr)
        return 2
    return 1
