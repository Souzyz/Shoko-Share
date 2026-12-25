"""Composición de la aplicación ASUNA desde Settings.

Único lugar donde se arma el circuito conversacional real:
Database → migraciones → servicios → gateway → ConversationService.
Cambiar de proveedor (fake ↔ openai) es exactamente una línea de
configuración: nada del núcleo, la persona ni la memoria cambia.

Reglas:
- La clave de API solo llega por el sistema de secretos existente
  (`ASUNA_LLM__API_KEY` vía Settings/SecretStr). Este módulo jamás la
  registra ni la incluye en errores.
- El cliente de OpenAI se construye con `max_retries=0`: los reintentos no
  existen en ninguna capa.
- Fail-closed de costos: con proveedor openai, el `CostCalculator` se
  construye al componer la aplicación; un modelo sin tarifa impide arrancar.
- Al arrancar se purga la memoria working vencida (contrato de Cimientos).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from asuna.config.settings import AsunaSettings
from asuna.core.conversation import ConversationService
from asuna.core.reminders.capability import ReminderCapability
from asuna.core.reminders.service import ReminderService
from asuna.core.scope_guard import ScopeCategory, ScopeGuard
from asuna.core.session import SessionService
from asuna.security.crypto import FieldCrypto
from asuna.shutdown_trace import hito
from asuna.security.secrets import (
    MasterKey,
    MissingMasterKeyError,
    load_master_key,
)
from asuna.llm.budget import BudgetService
from asuna.llm.gateway import LLMGateway
from asuna.llm.pricing import CostCalculator
from asuna.llm.routing import ModelLadder
from asuna.llm.providers.base import LLMProvider
from asuna.llm.providers.fake import FakeProvider
from asuna.llm.providers.local import LocalProvider
from asuna.llm.providers.openai import OpenAIProvider
from asuna.memory.store import WorkingMemoryService
from asuna.persona.loader import PersonaLoader
from asuna.storage.db import Database
from asuna.storage.migrations_runner import apply_migrations
from asuna.storage.repos.memory_records import MemoryRecordsRepo
from asuna.storage.repos.pending_actions import PendingActionsRepo
from asuna.storage.repos.proposal_reservations import ProposalReservationsRepo
from asuna.storage.repos.reminders import RemindersRepo
from asuna.storage.repos.session_state import SessionStateRepo
from asuna.storage.repos.usage_costs import UsageCostsRepo

logger = logging.getLogger(__name__)


class AppConfigurationError(RuntimeError):
    """La configuración no permite componer la aplicación."""


def _resolve_key_bytes(
    settings: AsunaSettings, master_key: MasterKey | None
) -> bytes | None:
    """Material de la clave para los constructores de cifrado. Con `master_key`
    FIJADO (arranque Desktop) se usa ese valor exacto SIN releer el archivo; sin
    él (CLI) se resuelve una vez, y su ausencia deshabilita la capacidad."""
    if master_key is not None:
        return master_key.material()
    try:
        return load_master_key(settings)
    except MissingMasterKeyError:
        return None


def build_local_provider(settings: AsunaSettings) -> LocalProvider:
    """Proveedor local en loopback (la validación de local.base_url ya
    rechazó cualquier dirección LAN o remota). Sin clave de API ni red al
    construirlo: el cliente solo conecta al primer pedido."""
    import httpx

    profile = settings.local.effective_profile()
    # trust_env=False (CL-3): sin él, HTTP_PROXY/HTTPS_PROXY del entorno
    # montarían un proxy y la petición a 127.0.0.1 saldría por él.
    # follow_redirects=False: una redirección jamás sale de loopback.
    client = httpx.AsyncClient(
        base_url=settings.local.base_url,
        trust_env=False,
        follow_redirects=False,
    )
    return LocalProvider(
        client,
        profile.model,
        think=profile.think,
        keep_alive=profile.keep_alive,
        options=profile.generation_options(),
        max_response_tokens=profile.max_response_tokens,
        max_response_chars=profile.max_response_chars,
        connect_timeout_s=profile.connect_timeout_s,
        fallback_model=settings.local.fallback_model,
        stream=settings.local.stream,
    )


def build_provider(settings: AsunaSettings) -> LLMProvider:
    """Construye el proveedor activo según configuración."""
    if settings.llm.provider == "fake":
        return FakeProvider()
    if settings.llm.provider == "local":
        return build_local_provider(settings)
    if settings.llm.provider == "openai":
        key = (
            settings.llm.api_key.get_secret_value().strip()
            if settings.llm.api_key is not None
            else ""
        )
        if not key:
            raise AppConfigurationError(
                "provider=openai requiere una clave de API en la variable "
                "ASUNA_LLM__API_KEY (archivo .env fuera de Git o entorno). "
                "La clave nunca va en YAML, SQLite, logs ni archivos "
                "versionados."
            )
        import ssl
        from openai import AsyncOpenAI, DefaultAsyncHttpxClient

        # Respect the OS trust store (including Windows-managed roots), with
        # hostname/certificate verification still enabled. No TLS bypass.
        client = AsyncOpenAI(api_key=key, max_retries=0,
                             http_client=DefaultAsyncHttpxClient(verify=ssl.create_default_context()))
        return OpenAIProvider(client, settings.llm.model)
    raise AppConfigurationError(
        f"Proveedor no soportado todavía: {settings.llm.provider!r}."
    )


@dataclass
class ReminderStack:
    capability: "ReminderCapability"
    service: "ReminderService"


def build_reminder_capability(
    settings: AsunaSettings,
    db: Database,
    scope_guard: ScopeGuard,
    master_key: MasterKey | None = None,
) -> ReminderStack | None:
    """Capacidad de recordatorios (Bloque 3B). Decisión 1 del usuario: exige la
    clave maestra para cifrar contenido. Sin clave, el chat general sigue
    funcionando y REMINDER_INTENT conserva la plantilla del ScopeGuard;
    JAMÁS se genera una clave automáticamente. Una clave INVÁLIDA sí
    detiene el arranque (nunca se ignora en silencio). Con `master_key` fijado
    usa esa clave EXACTA del boot sin releer el archivo."""
    key = _resolve_key_bytes(settings, master_key)
    if key is None:
        return None
    crypto = FieldCrypto(key)
    service = ReminderService(
        RemindersRepo(db),
        PendingActionsRepo(db),
        crypto,
        timezone_name=settings.timezone,
        ttl_minutes=settings.ttl.pending_action_minutes,
        show_toast_content=settings.notifications.show_content,
        owner_id=settings.identity.owner_id,
        # Coordinación global de propuestas (memoria + recordatorios).
        reservations=ProposalReservationsRepo(db),
    )
    capability = ReminderCapability(
        service,
        is_reminder_intent=lambda text: (
            scope_guard.classify(text).category
            is ScopeCategory.REMINDER_INTENT
        ),
    )
    return ReminderStack(capability=capability, service=service)


@dataclass
class MemoryStack:
    capability: "MemoryCapability"
    retrieval: "MemoryRetrievalService"
    cutoff_repo: "ContextCutoffRepo"
    service: "MemoryService"
    # Enlaces explícitos (M2-B1): compuesto con la misma clave y base. La CLI
    # los crea, confirma, rechaza, reconfirma y desvincula por id; la
    # conversación (M2-D1) solo propone, confirma o rechaza la relación que
    # el usuario pide de forma explícita, a través de la capacidad. La recuperación
    # los LEE (M2-C, un salto) con su propio lector de solo lectura.
    links: "MemoryLinkService | None" = None


def build_memory_stack(
    settings: AsunaSettings, db: Database, master_key: MasterKey | None = None
) -> "MemoryStack | None":
    """Capacidad de memoria funcional. Exige la clave maestra (cifrado
    obligatorio). Sin clave, las intenciones de memoria caen a conversación
    normal; una clave inválida detiene el arranque (no se ignora). Con
    `master_key` fijado usa esa clave EXACTA del boot sin releer el archivo."""
    from asuna.core.memory.capability import MemoryCapability
    from asuna.core.memory.links import MemoryLinkService
    from asuna.core.memory.retrieval import MemoryRetrievalService
    from asuna.core.memory.semantic import MemorySemanticRetrieval
    from asuna.core.memory.semantic_encoder import EncoderUnavailable, LocalOnnxMemoryEncoder
    from asuna.core.memory.service import MemoryService
    from asuna.security.keyed_digest import KeyedDigest
    from asuna.storage.repos.context_cutoff import ContextCutoffRepo
    from asuna.storage.repos.memories import MemoriesRepo
    from asuna.storage.repos.memory_exclusions import MemoryExclusionsRepo
    from asuna.storage.repos.memory_link_expansion import LinkExpansionReader
    from asuna.storage.repos.memory_links import MemoryLinksRepo
    from asuna.storage.repos.memory_selections import MemorySelectionsRepo
    from asuna.storage.repos.memory_semantic import MemorySemanticRepo

    key = _resolve_key_bytes(settings, master_key)
    if key is None:
        return None
    crypto = FieldCrypto(key)
    digest = KeyedDigest(key)
    owner = settings.identity.owner_id
    mem = settings.memory_functional
    service = MemoryService(
        MemoriesRepo(db),
        MemoryExclusionsRepo(db),
        ProposalReservationsRepo(db),
        crypto,
        digest,
        owner_id=owner,
        proposal_ttl_minutes=mem.proposal_ttl_minutes,
        exclusion_days=mem.exclusion_days,
        max_proposals_per_hour=mem.max_proposals_per_hour,
        review_days=mem.review_days,
        selections=MemorySelectionsRepo(db),
    )
    semantic = None
    if mem.semantic_enabled:
        directory = mem.semantic_model_dir or (
            settings.paths.data_dir / "models" / "memory" / "paraphrase-multilingual-MiniLM-L12-v2")
        try:
            encoder = LocalOnnxMemoryEncoder(directory, threads=2)
            semantic = MemorySemanticRetrieval(
                MemorySemanticRepo(db), crypto, encoder, min_score=mem.semantic_min_score)
        except EncoderUnavailable:
            # Missing local assets preserve lexical retrieval; no implicit download.
            pass
    retrieval = MemoryRetrievalService(
        MemoriesRepo(db),
        crypto,
        digest,
        max_retrieved=mem.max_retrieved,
        max_retrieval_chars=mem.max_retrieval_chars,
        # M2-C: relacionados de un salto por enlaces explícitos y vigentes,
        # con las mismas puertas, cupo y presupuesto (solo lectura).
        links=LinkExpansionReader(db),
        semantic=semantic,
    )
    links = MemoryLinkService(
        MemoryLinksRepo(db), MemoriesRepo(db), ProposalReservationsRepo(db),
        crypto, digest, owner_id=owner,
        proposal_ttl_minutes=mem.proposal_ttl_minutes,
        max_proposals_per_hour=mem.max_proposals_per_hour,
    )
    return MemoryStack(
        # M2-D1: el mismo servicio de enlaces, para las peticiones explícitas.
        capability=MemoryCapability(service, owner, links=links),
        retrieval=retrieval,
        cutoff_repo=ContextCutoffRepo(db),
        service=service,
        links=links,
    )


def build_cost_calculator(
    settings: AsunaSettings, provider: LLMProvider
) -> CostCalculator | None:
    """Calculador de costos para proveedores facturables. Fail-closed: un
    modelo sin tarifa configurada impide componer la aplicación. El
    proveedor local no factura: sin calculador, el gateway registra sus
    filas con costo 0 MXN (telemetría de tokens y latencia, no dinero)."""
    if provider.name != "openai":
        return None
    return CostCalculator(settings.pricing, settings.llm.model)


def build_ladder(settings: AsunaSettings) -> ModelLadder | None:
    llm = settings.llm
    if llm.hard_model is None:
        return None
    return ModelLadder(llm.model, llm.hard_model, llm.best_model)


@dataclass
class AppContext:
    settings: AsunaSettings
    db: Database
    provider: LLMProvider
    budget: BudgetService
    conversation: ConversationService
    # Servicios expuestos aditivamente para la capa de presentación (Desktop).
    # None cuando falta la clave maestra (memoria/recordatorios deshabilitados).
    session: "SessionService | None" = None
    memory_service: "MemoryService | None" = None
    reminder_service: "ReminderService | None" = None
    document_service: "DocumentService | None" = None
    routine_service: "RoutineService | None" = None
    notion_service: object | None = None
    local_notes_service: object | None = None
    notes_worker: object | None = None
    agenda_service: object | None = None
    # Manos: servicio de tareas en la PC (None sin clave, desactivado o fuera
    # de Windows). Se cierra PRIMERO: detiene su tarea y sus procesos.
    hands_service: object | None = None
    # Proveedor local propio de la investigación web (solo con chat openai y
    # research_model=local). None cuando se reutiliza el gateway principal.
    research_provider: LLMProvider | None = None

    async def close(self) -> None:
        """Cierra proveedor y Database intentando SIEMPRE ambos, aunque uno
        falle. La cancelación se propaga sin tragarse el cierre de la base."""
        provider_error: BaseException | None = None
        hito("appcontext.proveedor.inicio")
        closers = ([self.hands_service.aclose] if self.hands_service is not None else [])
        closers += ([self.local_notes_service.aclose] if self.local_notes_service is not None else [])
        closers.append(self.provider.close)
        if self.research_provider is not None and self.research_provider is not self.provider:
            closers.append(self.research_provider.close)
        for close in closers:
            try:
                await close()
            except BaseException as error:
                # Try every owned closer and the database even after cancellation.
                provider_error = provider_error or error
        hito("appcontext.proveedor.fin")
        hito("appcontext.db.inicio")
        await self.db.close()
        hito("appcontext.db.fin")
        if provider_error is not None:
            raise provider_error


async def build_app(
    settings: AsunaSettings,
    provider: LLMProvider | None = None,
    master_key: MasterKey | None = None,
    budget_clock: Callable[[], datetime] | None = None,
    for_phone: bool = False,
) -> AppContext:
    """Compone la aplicación completa. `provider` es inyectable para pruebas.
    `master_key` FIJA la clave maestra del arranque: memoria y recordatorios la
    usan sin releer `ASUNA_MASTER_KEY_FILE`. Sin él (CLI/pruebas) se resuelve
    una vez por vía normal.

    `budget_clock` inyecta el reloj EXCLUSIVAMENTE del `BudgetService` (para
    pruebas de presupuesto deterministas, sin depender del calendario real).
    En producción es None y el presupuesto usa UTC real. NO es un reloj
    global de la aplicación: ningún otro componente lo recibe.

    `for_phone` compone el servicio del iPhone: sin Manos, porque la PC no está
    ahí, y sin crear recordatorios, porque el aviso no llegaría al teléfono."""
    db = Database(settings.paths.db_file)
    active_provider: LLMProvider | None = None
    research_provider: LLMProvider | None = None
    try:
        await apply_migrations(db)
        active_provider = (
            provider if provider is not None else build_provider(settings)
        )
        calculator = build_cost_calculator(settings, active_provider)
        ladder = build_ladder(settings)
        budget = BudgetService(
            UsageCostsRepo(db), settings.budget, settings.timezone,
            clock=budget_clock,
        )
        # El runtime local puede tardar mucho más que la nube (CPU, carga
        # del modelo): usa su propio timeout configurado.
        if active_provider.name == "local":
            # Techo del gateway = timeout de generación del perfil tipado
            # (la conexión tiene su propio plazo, más corto, dentro de él).
            default_timeout_s = (
                settings.local.effective_profile().generation_timeout_s
            )
        else:
            default_timeout_s = settings.llm.timeout_s
        gateway = LLMGateway(
            active_provider,
            default_timeout_s=default_timeout_s,
            budget=budget,
            cost_calculator=calculator,
            # El proveedor local no factura: exento del límite monetario
            # (un presupuesto agotado por la nube no lo bloquea), pero su
            # telemetría de costo 0 sí se registra. Sin fallback: la
            # exención jamás redirige la llamada a otro proveedor.
            enforce_monetary_budget=active_provider.name != "local",
            ladder=ladder,
        )
        # Investigación web con modelo local (decisión del usuario): solo cuando el
        # chat es openai se compone un proveedor local propio. Local y fake
        # reutilizan su gateway; research_model=chat conserva el original.
        # Mismo presupuesto (telemetría), sin calculador ni fallback de pago.
        research_gateway = gateway
        if (settings.web.configured and settings.web.research_model == "local"
                and active_provider.name == "openai"):
            research_provider = build_local_provider(settings)
            research_gateway = LLMGateway(
                research_provider,
                default_timeout_s=settings.local.effective_profile().generation_timeout_s,
                budget=budget,
                cost_calculator=None,
                enforce_monetary_budget=False,
            )
        working_memory = WorkingMemoryService(
            MemoryRecordsRepo(db),
            ttl_hours=settings.ttl.working_memory_hours,
            memory=settings.memory,
        )
        await working_memory.purge_expired()  # purga al arrancar
        session = SessionService(SessionStateRepo(db), session=settings.session)
        # Frontera determinista del núcleo: una instancia propia por
        # aplicación (sin singleton global mutable). La Persona mejora
        # el comportamiento; el ScopeGuard impone el límite real.
        scope_guard = ScopeGuard()
        memory_stack = build_memory_stack(settings, db, master_key)
        reminder_stack = build_reminder_capability(
            settings, db, scope_guard, master_key
        )
        from asuna.web.service import WebAllowance, WebService
        from asuna.documents.service import DocumentService
        from asuna.storage.repos.documents import DocumentsRepo

        document_key = _resolve_key_bytes(settings, master_key)
        documents = (DocumentService(DocumentsRepo(db), FieldCrypto(document_key),
            settings.identity.owner_id, settings.pdf) if document_key is not None else None)
        from asuna.routine.service import RoutineService
        from asuna.routine.brief import daily_brief
        from asuna.storage.repos.routine import RoutineRepo
        routine = (RoutineService(RoutineRepo(db), FieldCrypto(document_key),
            owner_id=settings.identity.owner_id, timezone_name=settings.timezone, settings=settings.routine)
            if document_key is not None and settings.routine.enabled else None)

        from asuna.agenda.service import AgendaService
        from asuna.storage.repos.agenda import AgendaRepo
        agenda = (AgendaService(AgendaRepo(db), FieldCrypto(document_key),
            owner_id=settings.identity.owner_id, timezone_name=settings.timezone, settings=settings.agenda)
            if document_key is not None and settings.agenda.enabled else None)

        async def daily_brief_at(moment):
            from zoneinfo import ZoneInfo

            reminders = (await reminder_stack.service.list_reminders_today(now=moment)
                         if reminder_stack is not None else None)
            lines = tuple(f"{item.content} — {item.local_line}" for item in reminders.items) if reminders else ()
            if routine is not None:
                snapshot = await routine.snapshot(now=moment, reminder_total=reminders.total if reminders else 0)
                local = daily_brief(snapshot, reminder_lines=lines, language="en")
            else:
                # Turning off editable tasks does not turn off confirmed
                # reminders or the separately configured calendar source.
                parts = ["Local tasks and study blocks are disabled in this configuration."]
                date_label = moment.astimezone(ZoneInfo(settings.timezone)).strftime("%d/%m/%Y")
                if reminders is None:
                    parts.append("Reminders are unavailable in this configuration.")
                elif reminders.total:
                    parts.append(f"Your reminders for {date_label}:")
                    parts.extend(f"• {line}" for line in lines[:10])
                    if reminders.total > len(lines[:10]):
                        parts.append("You can review the remaining reminders in Today.")
                else:
                    parts.append(f"You have no reminders for {date_label}.")
                local = "\n".join(parts)
            if agenda is not None:
                from asuna.agenda.brief import agenda_brief
                from asuna.agenda.models import AgendaError
                try:
                    published = await agenda.snapshot(day=moment.astimezone(ZoneInfo(settings.timezone)).date())
                    if published.connected and published.stale:
                        await agenda.sync()
                        published = await agenda.snapshot(day=published.day)
                    local += '\n\n' + agenda_brief(published)
                except AgendaError:
                    local += '\n\nI could not read the Brightspace calendar just now.'
            return local

        notion = None
        local_notes = None
        from asuna.worker_vm import WslStudyWorker
        notes_worker = WslStudyWorker(settings.worker_vm)
        if document_key is not None and settings.actions_local.enabled:
            from asuna.actions_local import LocalNotesExporter
            from asuna.storage.repos.actions_local import LocalExportsRepo
            local_notes = LocalNotesExporter(LocalExportsRepo(db), FieldCrypto(document_key),
                owner_id=settings.identity.owner_id, settings=settings.actions_local)
        if document_key is not None and settings.notion.enabled:
            from asuna.notion.auth import NotionTokenStorage
            from asuna.notion.client import NotionClient
            from asuna.notion.service import NotionNotesService
            from asuna.storage.repos.oauth_tokens import OAuthTokensRepo
            from asuna.storage.repos.notion_notes import NotionNotesRepo
            crypto = FieldCrypto(document_key)
            tokens = NotionTokenStorage(OAuthTokensRepo(db), crypto, settings.identity.owner_id)
            notion = NotionNotesService(NotionNotesRepo(db), crypto, NotionClient(tokens, settings.notion),
                tokens, owner_id=settings.identity.owner_id, settings=settings.notion)

        # Fotos de las gafas: mismo proveedor, presupuesto y tarifa que el
        # chat. Un proveedor sin visión deja la ruta apagada (fail-closed).
        photo_gateway = None
        if isinstance(active_provider, OpenAIProvider):
            photo_gateway = LLMGateway(active_provider.for_images(), budget=budget,
                                       cost_calculator=calculator, default_timeout_s=default_timeout_s,
                                       ladder=ladder)
        elif active_provider.supports_images:
            photo_gateway = gateway

        # Manos: tareas en la PC con autorización por tarea. Sin clave maestra,
        # desactivado o fuera de Windows no se ofrece (fail-closed).
        from asuna.hands.composition import build_hands
        from asuna.storage.repos.proposal_reservations import ProposalReservationsRepo
        image_gateway = None
        if (settings.hands.enabled and settings.hands.vision and document_key is not None
                and isinstance(active_provider, OpenAIProvider)):
            image_gateway = LLMGateway(active_provider.for_images(), budget=budget, cost_calculator=calculator,
                                       default_timeout_s=default_timeout_s)
        hands_pair = None if for_phone else build_hands(
            settings, db, document_key, gateway=gateway, provider=active_provider,
            reservations=ProposalReservationsRepo(db), budget=budget, image_gateway=image_gateway)
        hands_service = hands_pair[0] if hands_pair else None
        if hands_service is not None:
            try:
                await hands_service.reconcile()
            except Exception as error:  # noqa: BLE001 - el arranque sigue
                logger.warning("Manos: la reconciliación falló (%s)", type(error).__name__)

        async def app_flows_at():
            from asuna.core.capabilities.render import AppFlows

            # Configuration is local evidence, not a successful remote check.
            # Each boundary fails independently; no URL, event or token leaves
            # its service and cancellation still propagates to the caller.
            agenda_state = "no_disponible"
            if agenda is not None:
                try:
                    configured = await agenda.connected()
                    if configured is True:
                        agenda_state = "configurada"
                    elif configured is False:
                        agenda_state = "sin_configurar"
                except Exception:
                    pass
            notion_state = "no_disponible"
            if notion is not None:
                try:
                    configured = await notion.connected()
                    if configured is True:
                        notion_state = "conexion_configurada"
                    elif configured is False:
                        notion_state = "sin_conectar"
                except Exception:
                    pass
            return AppFlows(rutina=routine is not None, agenda_ics=agenda_state,
                            exportar_archivo=local_notes is not None, notion=notion_state,
                            manos=hands_service.available_routes() if hands_service is not None else (),
                            manos_navegador_personal=settings.hands.browser_mode == "personal")

        conversation = ConversationService(
            persona_loader=PersonaLoader(settings.paths.persona_dir),
            session=session,
            working_memory=working_memory,
            gateway=gateway,
            research_gateway=research_gateway,
            documents=documents,
            documents_local=active_provider.name in ("local", "fake"),
            daily_brief_provider=daily_brief_at if routine is not None or agenda is not None else None,
            app_flows_provider=app_flows_at,
            web=WebService(settings.web, WebAllowance(
                settings.paths.db_file.parent / "web-usage.sqlite3",
                settings.web.max_monthly_requests)),
            conversation=settings.conversation,
            scope_guard=scope_guard,
            # Capacidad de recordatorios: None sin clave maestra (la
            # plantilla del ScopeGuard se conserva).
            reminders=reminder_stack.capability if reminder_stack and not for_phone else None,
            # Capacidad de memoria: None sin clave maestra (las intenciones
            # de memoria caen a conversación normal).
            memories=memory_stack.capability if memory_stack else None,
            memory_retrieval=memory_stack.retrieval if memory_stack else None,
            cutoff_repo=memory_stack.cutoff_repo if memory_stack else None,
            owner_id=settings.identity.owner_id,
            max_memory_chars=settings.memory_functional.max_retrieval_chars,
            # C11.6: el interruptor configurado llega a la ÚNICA presencia
            # de Shoko del proceso. Con False, el mismo motor deja calma/0.
            presence_enabled=settings.presence.enabled,
            # `local.perfil.tool_policy` (CL-2) por fin efectiva: con
            # `none`, al modelo local no se le declara `suggest_memory`.
            # Los proveedores que no son locales no tienen perfil y
            # conservan el comportamiento previo.
            suggest_memory_tool=(
                settings.local.effective_profile().tool_policy != "none"
                if active_provider.name == "local"
                else True
            ),
            # M2-E: interruptor propio, desactivado por defecto. Se compone
            # con el anterior: si `suggest_memory` no se declara, tampoco
            # `suggest_link`.
            suggest_links_tool=settings.memory_functional.suggest_links,
            hands=hands_pair[1] if hands_pair else None,
            photo_gateway=photo_gateway,
        )
        return AppContext(
            settings=settings,
            db=db,
            provider=active_provider,
            budget=budget,
            conversation=conversation,
            session=session,
            memory_service=memory_stack.service if memory_stack else None,
            document_service=documents,
            routine_service=routine,
            notion_service=notion,
            local_notes_service=local_notes,
            notes_worker=notes_worker,
            agenda_service=agenda,
            hands_service=hands_service,
            reminder_service=(
                reminder_stack.service if reminder_stack else None
            ),
            research_provider=research_provider,
        )
    except BaseException:
        # Si la composición falla tras crear recursos, se intenta cerrar
        # SIEMPRE proveedor y Database. Ni una cancelación (BaseException)
        # durante provider.close impide cerrar la base, y ningún error
        # secundario de limpieza reemplaza al fallo original.
        for owned in (active_provider, research_provider):
            if owned is None:
                continue
            try:
                await owned.close()
            except BaseException:  # noqa: BLE001 - limpieza subordinada
                pass
        try:
            await db.close()
        except BaseException:  # noqa: BLE001 - limpieza subordinada
            pass
        raise
