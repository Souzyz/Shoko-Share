-- Recordatorios reales (Bloque 3B). Decision 1 del usuario (2026-07-20): el
-- contenido personal viaja SOLO cifrado (content_ciphertext, Fernet via
-- security/FieldCrypto). Jamas texto plano del recordatorio en esta tabla,
-- en reminder_events, en pending_actions ni en logs.
--
-- Tiempo: next_fire_utc y until_utc guardan instantes UTC ISO; timezone
-- guarda la zona IANA original y local_time la representacion de pared
-- local relevante. Nunca offsets fijos.
--
-- Semantica honesta del estado 'delivered': significa que el backend de
-- notificaciones ACEPTO la solicitud (evento notification_submitted). No
-- demuestra que la notificacion aparecio ni que el usuario la vio o leyo.

CREATE TABLE reminders (
    id TEXT PRIMARY KEY,
    content_ciphertext BLOB NOT NULL,
    timezone TEXT NOT NULL,
    local_time TEXT NOT NULL,
    recurrence_kind TEXT NOT NULL CHECK (recurrence_kind IN ('once', 'daily', 'weekly', 'monthly', 'interval')),
    time_local TEXT,
    days_of_week TEXT,
    day_of_month INTEGER CHECK (day_of_month IS NULL OR (day_of_month >= 1 AND day_of_month <= 31)),
    monthly_policy TEXT CHECK (monthly_policy IS NULL OR monthly_policy IN ('clamp_last_day', 'skip_month')),
    interval_seconds INTEGER CHECK (interval_seconds IS NULL OR interval_seconds >= 60),
    until_utc TEXT,
    next_fire_utc TEXT,
    status TEXT NOT NULL CHECK (status IN ('scheduled', 'claimed', 'delivered', 'completed', 'cancelled', 'failed')),
    attempt_count INTEGER NOT NULL DEFAULT 0 CHECK (attempt_count >= 0),
    claimed_by TEXT,
    lease_expires_utc TEXT,
    idempotency_key TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- La consulta caliente del scheduler: vencidos por estado.
CREATE INDEX idx_reminders_status_fire
    ON reminders (status, next_fire_utc);

-- Historial append-only de cada recordatorio. detail_kind es SIEMPRE un
-- identificador tipado (p. ej. la categoria de error del adapter), nunca
-- texto libre. missed_count agrega ocurrencias perdidas sin insertar una
-- fila por cada una (decision 7 del usuario).
CREATE TABLE reminder_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    reminder_id TEXT NOT NULL,
    event_kind TEXT NOT NULL CHECK (event_kind IN ('proposed', 'confirmed', 'rejected', 'expired_confirmation', 'edited', 'cancelled', 'claimed', 'lease_recovered', 'notification_submitted', 'duplicate_suppressed', 'delivery_failed', 'completed', 'snoozed', 'missed_skipped')),
    occurrence_utc TEXT,
    detail_kind TEXT,
    missed_count INTEGER NOT NULL DEFAULT 0 CHECK (missed_count >= 0),
    occurred_at TEXT NOT NULL
);

CREATE INDEX idx_reminder_events_reminder
    ON reminder_events (reminder_id, id);

-- Deduplicacion persistente y visible: una sola aceptacion registrada por
-- ocurrencia. La entrega es al-menos-una-vez; este indice hace imposible
-- REGISTRAR dos veces la misma ocurrencia y detecta duplicados tras crash.
CREATE UNIQUE INDEX idx_reminder_events_submitted_once
    ON reminder_events (reminder_id, occurrence_utc)
    WHERE event_kind = 'notification_submitted';
