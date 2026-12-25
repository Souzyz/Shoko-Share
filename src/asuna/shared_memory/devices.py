"""Una clave por aparato, para poder quitar uno sin tocar a los demás.

La clave se enseña una sola vez, al crearla. Aquí queda su digest: ni con la base
en la mano se puede recuperar.
"""

from __future__ import annotations

import secrets
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

from asuna.security.crypto import FieldCrypto
from asuna.security.keyed_digest import DOMAIN_SHARED, KeyedDigest
from asuna.shared_memory.models import DeviceKind, RefusedError
from asuna.storage.repos.shared_memory import DeviceRow, SharedMemoryRepo
from asuna.storage.timefmt import utc_now

# Se apunta cuándo se vio a cada aparato, pero no en cada petición.
SEEN_EVERY = timedelta(minutes=5)
MAX_NAME_CHARS = 60


@dataclass(frozen=True)
class Device:
    id: str
    name: str
    kind: DeviceKind
    created_at: datetime
    seen_at: datetime | None = None
    revoked_at: datetime | None = None


class Devices:
    def __init__(
        self, repo: SharedMemoryRepo, crypto: FieldCrypto, digest: KeyedDigest, *,
        owner_id: str, clock: Callable[[], datetime] = utc_now,
    ) -> None:
        self._repo = repo
        self._crypto = crypto
        self._digest = digest
        self._owner = owner_id
        self._clock = clock

    def _mac(self, token: str) -> bytes:
        return self._digest.digest(DOMAIN_SHARED, self._owner, "token", token)

    def _open(self, row: DeviceRow) -> Device:
        return Device(row.id, self._crypto.decrypt(row.name).decode("utf-8"), DeviceKind(row.kind),
                      row.created_at, row.seen_at, row.revoked_at)

    async def add(self, name: str, kind: DeviceKind) -> tuple[Device, str]:
        """El aparato y su clave, que ya no se vuelve a enseñar."""
        name = " ".join(name.split())
        if not 0 < len(name) <= MAX_NAME_CHARS:
            raise RefusedError(f"El nombre va de 1 a {MAX_NAME_CHARS} letras.")
        device = Device(uuid.uuid4().hex, name, kind, self._clock())
        token = secrets.token_urlsafe(32)
        await self._repo.add_device(
            self._owner,
            DeviceRow(device.id, kind.value, self._crypto.encrypt(name.encode("utf-8")),
                      device.created_at),
            self._mac(token))
        return device, token

    async def find(self, token: str) -> Device | None:
        """De qué aparato es una clave. `None` si no existe o ya se quitó."""
        row = await self._repo.device_by_token(self._owner, self._mac(token))
        if row is None:
            return None
        now = self._clock()
        if row.seen_at is None or now - row.seen_at >= SEEN_EVERY:
            await self._repo.device_seen(self._owner, row.id, now)
        return self._open(row)

    async def all(self) -> list[Device]:
        return [self._open(row) for row in await self._repo.devices(self._owner)]

    async def remove(self, start: str) -> Device:
        """Quita un aparato por el principio de su id o por su nombre exacto."""
        wanted = start.strip().casefold()
        found = [device for device in await self.all() if device.revoked_at is None
                 and wanted and (device.id.startswith(wanted) or device.name.casefold() == wanted)]
        if len(found) != 1:
            raise RefusedError("No hay ningún aparato así." if not found
                               else "Hay más de uno así: usa el id.")
        await self._repo.revoke_device(self._owner, found[0].id, self._clock())
        return found[0]
