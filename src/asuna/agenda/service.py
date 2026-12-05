"""Encrypted read-only published dates, with explicit cache age and CAS sync."""
from __future__ import annotations

import asyncio
from datetime import date, datetime, time, timedelta, timezone
import json
import uuid
from zoneinfo import ZoneInfo

from pydantic import SecretStr

from asuna.agenda.fetch import HttpsCalendarFetcher, validate_url
from asuna.agenda.models import AgendaDay, AgendaError, AgendaStored
from asuna.agenda.parser import parse_calendar
from asuna.config.agenda import AgendaSettings
from asuna.security.crypto import DecryptionError, FieldCrypto
from asuna.storage.repos.agenda import AgendaRepo


class AgendaService:
    def __init__(self, repo: AgendaRepo, crypto: FieldCrypto, *, owner_id: str,
                 timezone_name: str, settings: AgendaSettings | None = None, fetcher=None, clock=None):
        if not owner_id:
            raise ValueError("Owner required")
        self._repo, self._crypto, self._owner = repo, crypto, owner_id
        self.settings = settings or AgendaSettings()
        self._zone = ZoneInfo(timezone_name)
        self._fetcher = fetcher or HttpsCalendarFetcher(self.settings)
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._sync_lock = asyncio.Lock()

    def _now(self):
        now = self._clock()
        if now.tzinfo is None or now.utcoffset() is None:
            raise AgendaError("storage")
        return now.astimezone(timezone.utc)

    async def _read(self):
        row = await self._repo.get(self._owner)
        if row is None:
            return 0, AgendaStored()
        try:
            value = json.loads(self._crypto.decrypt(row[1]))
            if value["field"] != "agenda" or value["owner"] != self._owner or value["version"] != row[0]:
                raise ValueError
            return row[0], AgendaStored.model_validate(value["state"])
        except (DecryptionError, ValueError, TypeError, KeyError):
            raise AgendaError("storage") from None

    async def _save(self, version, state):
        raw = state.model_dump(mode="json")
        raw["url"] = state.url.get_secret_value() if state.url is not None else None
        payload = self._crypto.encrypt(json.dumps(dict(field="agenda", owner=self._owner,
            version=version + 1, state=raw), separators=(",", ":")).encode())
        if not await self._repo.replace(self._owner, version, payload):
            raise AgendaError("changed")

    async def connect(self, url: str, expected_version: int) -> AgendaDay:
        if not self.settings.enabled:
            raise AgendaError("disabled")
        validate_url(url)
        version, old = await self._read()
        if expected_version != version:
            raise AgendaError("changed")
        await self._save(version, AgendaStored(feed_id=uuid.uuid4().hex, url=SecretStr(url)))
        return await self.sync()

    async def disconnect(self, expected_version: int) -> AgendaDay:
        version, old = await self._read()
        if version != expected_version:
            raise AgendaError("changed")
        # Keep a monotonic row revision, with no URL or events, so an old fetch
        # cannot resurrect a disconnected source even after reconnecting.
        await self._save(version, AgendaStored())
        return await self.snapshot()

    async def connected(self) -> bool:
        """Local configuration only; never fetch a feed or expose its contents."""
        _, state = await self._read()
        return state.url is not None

    async def sync(self) -> AgendaDay:
        if not self.settings.enabled:
            raise AgendaError("disabled")
        async with self._sync_lock:
            version, old = await self._read()
            if old.url is None:
                return await self.snapshot()
            now = self._now()
            day = now.astimezone(self._zone).date()
            begin, end = day - timedelta(days=self.settings.history_days), day + timedelta(days=self.settings.horizon_days + 1)
            try:
                raw = await self._fetcher.fetch(old.url.get_secret_value())
                events = await asyncio.wait_for(asyncio.to_thread(parse_calendar, raw,
                    window_start=begin, window_end=end, timezone_name=str(self._zone), settings=self.settings),
                    timeout=self.settings.parse_timeout_seconds)
                state = old.model_copy(update=dict(events=events, last_sync=self._now(), last_attempt=now,
                    coverage_start=begin, coverage_end=end, error_code=None))
            except asyncio.CancelledError:
                raise
            except TimeoutError:
                state = old.model_copy(update=dict(last_attempt=now, error_code="limit"))
            except AgendaError as error:
                state = old.model_copy(update=dict(last_attempt=now, error_code=error.code))
            except Exception:
                state = old.model_copy(update=dict(last_attempt=now, error_code="unavailable"))
            await self._save(version, state)
        return await self.snapshot()

    async def snapshot(self, day: date | None = None) -> AgendaDay:
        version, state = await self._read()
        now = self._now()
        selected = day or now.astimezone(self._zone).date()
        begin = datetime.combine(selected, time.min, self._zone)
        end = begin + timedelta(days=1)
        events = tuple(event for event in state.events if (
            event.starts_at.date() <= selected < event.ends_at.date() if event.all_day else
            (event.starts_at < end and event.ends_at > begin) or
            (event.starts_at == event.ends_at and begin <= event.starts_at < end)))
        stale = bool(state.url is not None and (state.last_sync is None or state.error_code is not None
            or now < state.last_sync or now - state.last_sync >= timedelta(minutes=self.settings.stale_after_minutes)
            or state.coverage_start is None or not state.coverage_start <= selected < state.coverage_end))
        return AgendaDay(connected=state.url is not None, version=version, day=selected, timezone=str(self._zone),
            events=events, last_sync=state.last_sync, stale=stale, error_code=state.error_code,
            coverage_start=state.coverage_start, coverage_end=state.coverage_end)
