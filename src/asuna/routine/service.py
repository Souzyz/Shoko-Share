"""Local daily plans with no inferred tasks and no effects on reminder storage."""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from asuna.config.routine import RoutineSettings
from asuna.routine.models import (
    RoutineConflict, RoutineDay, RoutineDraft, RoutineError, RoutineItem,
    RoutinePreferences, RoutinePreferencesSnapshot, RoutineRef,
)
from asuna.security.crypto import DecryptionError, FieldCrypto
from asuna.storage.repos.routine import RoutineRepo, RoutineRow


class RoutineService:
    def __init__(self, repo: RoutineRepo, crypto: FieldCrypto, *, owner_id: str,
                 timezone_name: str, settings: RoutineSettings | None = None, clock=None) -> None:
        if not owner_id:
            raise ValueError("Owner required")
        self._repo, self._crypto, self._owner = repo, crypto, owner_id
        self._zone = ZoneInfo(timezone_name)
        self._settings = settings or RoutineSettings()
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    def _now(self) -> datetime:
        value = self._clock()
        if value.tzinfo is None or value.utcoffset() is None:
            raise RoutineError("A timezone-aware clock is required")
        return value.astimezone(timezone.utc)

    def _target_day(self, value: RoutineDraft) -> str | None:
        if value.kind == "study":
            return value.starts_at.astimezone(self._zone).date().isoformat()
        return None if value.due_date is None else value.due_date.isoformat()

    def _seal(self, item: RoutineItem) -> RoutineRow:
        target = self._target_day(item)
        payload = self._crypto.encrypt(json.dumps(dict(field="routine_item", owner=self._owner,
            target_day=target, item=item.model_dump(mode="json")), separators=(",", ":")).encode())
        return RoutineRow(self._owner, item.item_id, item.kind, item.status, target, item.version, payload)

    def _open(self, stored: RoutineRow) -> RoutineItem:
        try:
            value = json.loads(self._crypto.decrypt(stored.payload))
            item = RoutineItem.model_validate(value["item"])
            if (value["field"] != "routine_item" or value["owner"] != self._owner
                    or stored.owner_id != self._owner or value["target_day"] != stored.target_day
                    or self._target_day(item) != stored.target_day or item.item_id != stored.item_id
                    or item.version != stored.version or item.kind != stored.kind or item.status != stored.status):
                raise ValueError
            return item
        except (DecryptionError, ValueError, KeyError, TypeError):
            raise RoutineError("No pude leer ese pendiente de forma segura.") from None

    async def get(self, ref: RoutineRef) -> RoutineItem:
        stored = await self._repo.get(self._owner, ref.item_id)
        if stored is None or stored.version != ref.version:
            raise RoutineConflict("Ese pendiente cambió. Actualiza la vista y vuelve a intentarlo.")
        return self._open(stored)

    async def create(self, draft: RoutineDraft, request_id: str) -> RoutineItem:
        if not re.fullmatch(r"[a-f0-9]{32}", request_id):
            raise RoutineError("La referencia de creación no es válida.")
        now = self._now()
        item = RoutineItem(**draft.model_dump(), item_id=request_id, version=1, created_at=now, updated_at=now)
        if await self._repo.create(self._seal(item)):
            return item
        existing = await self._repo.get(self._owner, request_id)
        if existing is not None:
            old = self._open(existing)
            if old.draft() == draft:
                return old
        raise RoutineConflict("La referencia ya se usó para otro pendiente.")

    async def update(self, ref: RoutineRef, draft: RoutineDraft) -> RoutineItem:
        old = await self.get(ref)
        new = RoutineItem(**draft.model_dump(), item_id=old.item_id, version=old.version + 1,
                          status=old.status, created_at=old.created_at, updated_at=self._now())
        if not await self._repo.replace(self._seal(new), ref.version):
            raise RoutineConflict("Ese pendiente cambió antes de guardar. Actualiza la vista.")
        return new

    async def finish(self, ref: RoutineRef, *, done: bool = True) -> RoutineItem:
        old = await self.get(ref)
        status = "done" if done else "pending"
        if old.status == status:
            return old
        new = old.model_copy(update=dict(status=status, version=old.version + 1, updated_at=self._now()))
        if not await self._repo.replace(self._seal(new), ref.version):
            raise RoutineConflict("Ese pendiente cambió. Actualiza la vista.")
        return new

    async def remove(self, ref: RoutineRef) -> None:
        if not await self._repo.remove(self._owner, ref.item_id, ref.version):
            stored = await self._repo.get(self._owner, ref.item_id)
            if stored is not None:
                raise RoutineConflict("Ese pendiente cambió. Actualiza la vista antes de eliminarlo.")

    async def preferences(self) -> RoutinePreferencesSnapshot:
        row = await self._repo.preferences(self._owner)
        if row is None:
            return RoutinePreferencesSnapshot(version=0, values=RoutinePreferences())
        try:
            value = json.loads(self._crypto.decrypt(row[1]))
            if value["field"] != "routine_preferences" or value["owner"] != self._owner or value["version"] != row[0]:
                raise ValueError
            return RoutinePreferencesSnapshot(version=row[0], values=RoutinePreferences.model_validate(value["values"]))
        except (DecryptionError, ValueError, TypeError, KeyError):
            raise RoutineError("No pude leer las preferencias de tu día.") from None

    async def save_preferences(self, values: RoutinePreferences, expected_version: int) -> RoutinePreferencesSnapshot:
        if expected_version < 0:
            raise RoutineConflict("La referencia de preferencias no es válida.")
        payload = self._crypto.encrypt(json.dumps(dict(field="routine_preferences", owner=self._owner,
            version=expected_version + 1, values=values.model_dump()), separators=(",", ":")).encode())
        if not await self._repo.save_preferences(self._owner, expected_version, payload):
            raise RoutineConflict("Las preferencias cambiaron. Abre el ajuste de nuevo.")
        return RoutinePreferencesSnapshot(version=expected_version + 1, values=values)

    async def snapshot(self, *, now: datetime | None = None, reminder_total: int = 0) -> RoutineDay:
        instant = self._now() if now is None else now
        if instant.tzinfo is None or instant.utcoffset() is None or reminder_total < 0:
            raise RoutineError("No pude determinar el día actual.")
        day = instant.astimezone(self._zone).date()
        preferences = await self.preferences()
        rows, total = await self._repo.for_day(self._owner, day.isoformat(),
            overdue=preferences.values.include_overdue, completed=preferences.values.show_completed,
            limit=self._settings.max_day_items)
        items = [self._open(row) for row in rows]
        items.sort(key=lambda item: (item.status == "done", item.kind != "study",
            item.starts_at.isoformat() if item.starts_at else (item.due_date.isoformat() if item.due_date else "9999"), item.item_id))
        pending = [item for item in items if item.status == "pending"]
        return RoutineDay(day=day, timezone=str(self._zone), items=tuple(items), total=total,
            pending_tasks=sum(item.kind == "task" for item in pending),
            study_minutes=sum(item.minutes for item in pending if item.kind == "study"),
            overdue=sum(self._target_day(item) is not None and self._target_day(item) < day.isoformat() for item in pending),
            reminder_total=reminder_total, preferences=preferences, partial=total > len(items))
