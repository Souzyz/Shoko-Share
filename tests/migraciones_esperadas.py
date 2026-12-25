"""Expectativas explícitas del esquema publicado, compartidas por las pruebas.

Solo para tests: nada de `src/` lo importa. Las listas se mantienen A MANO y
a propósito no se derivan del directorio de migraciones ni de la base bajo
prueba: fijan el historial ya publicado (nombre y orden de cada migración) y
las tablas que debe tener el esquema. Una migración nueva obliga a editar este
archivo en una revisión visible, y renombrar, renumerar o quitar una publicada
hace fallar las pruebas que lo usan.

Se importa por nombre (`from migraciones_esperadas import ...`), como los
demás ayudantes de `tests/` (`hands_fakes`, `smoke_desktop_util`).
"""

from __future__ import annotations

# Historial publicado, en orden. El índice es número - 1.
MIGRACIONES_PUBLICADAS = [
    "0001_init.sql",
    "0002_memory_origin_ref_unique.sql",
    "0003_usage_costs_latency.sql",
    "0004_reminders.sql",
    "0005_memories.sql",
    "0006_proposal_coordination.sql",
    "0007_context_cutoff.sql",
    "0008_memory_selections.sql",
    "0009_confirm_ledger.sql",
    "0010_session_created_at.sql",
    "0011_pending_actions_row_version.sql",
    "0012_reminders_row_version.sql",
    "0013_paginacion_keyset.sql",
    "0014_indice_rango_memoria.sql",
    "0015_memory_links.sql",
    "0016_revision_de_contexto.sql",
    "0017_memory_link_clarifications.sql",
    "0018_confirm_ledger_enlaces.sql",
    "0019_conversation_documents.sql",
    "0020_study_spaces.sql",
    "0021_memory_semantic.sql",
    "0022_daily_routine.sql",
    "0023_brightspace_agenda.sql",
    "0024_local_exports.sql",
    "0025_notion_notes.sql",
    "0026_hands_tasks.sql",
    "0027_shared_memory.sql",
]

# Tablas del esquema tras aplicar TODAS las migraciones.
TABLAS_ESPERADAS = {
    "schema_migrations",
    "session_state",
    "memory_records",
    "memory_audit",
    "pending_actions",
    "tool_cache",
    "oauth_tokens",
    "job_runs",
    "usage_costs",
    # Bloque 3B (migración 0004).
    "reminders",
    "reminder_events",
    # Memoria funcional (migración 0005).
    "memories",
    "memory_terms",
    "memory_exclusions",
    "memory_forget_audit",
    "memory_links",
    # Coordinación de propuestas (migración 0006).
    "proposal_reservations",
    "proposal_shown_events",
    # Corte de contexto (migración 0007).
    "context_cutoffs",
    # Selecciones de memoria (migración 0008).
    "memory_selections",
    # Ledger de confirmación / idempotencia (migración 0009).
    "memory_confirm_ledger",
    # Aclaraciones de enlace ligadas a la sesión (migración 0017, M2-D2).
    "memory_link_clarifications",
    # Documentos de conversación (0019), mesa de estudio (0020), memoria
    # semántica (0021), rutina diaria (0022), agenda Brightspace (0023),
    # exportaciones locales (0024), notas de Notion (0025) y tareas de Manos (0026).
    "conversation_documents",
    "study_spaces",
    "study_documents",
    "study_session_spaces",
    "study_legacy_imports",
    "memory_semantic",
    "routine_items",
    "routine_deleted_ids",
    "routine_preferences",
    "agenda_sources",
    "local_exports",
    "local_export_used_ids",
    "notion_notes",
    "hands_tasks",
    "hands_steps",
    "hands_used_ids",
    # Memoria compartida entre aparatos (migración 0027).
    "shared_state",
    "shared_things",
    "shared_gone",
    "shared_files",
    "shared_devices",
    "shared_facts",
    "shared_peer_state",
    "shared_peer_bases",
    # 0010 (session_state.created_at), 0011 (pending_actions.row_version) y
    # 0012 (reminders.row_version) añaden columnas, no tablas.
}
