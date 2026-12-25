"""Arma la memoria compartida con una sola base y una sola clave."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from asuna.config.settings import AsunaSettings
from asuna.security.crypto import FieldCrypto
from asuna.security.keyed_digest import KeyedDigest
from asuna.shared_memory.backup import BackupShelf, Made
from asuna.shared_memory.bridge import MemoryBridge
from asuna.shared_memory.devices import Devices
from asuna.shared_memory.files import Vault
from asuna.shared_memory.notes import StudyNotes
from asuna.shared_memory.store import SharedStore
from asuna.storage.db import Database
from asuna.storage.repos.memories import MemoriesRepo
from asuna.storage.repos.shared_memory import SharedMemoryRepo

logger = logging.getLogger(__name__)

# Cada cuánto se revisa si ya toca el respaldo.
_LOOK_EVERY_SECONDS = 15 * 60


def vault_folder(settings: AsunaSettings) -> Path:
    return settings.paths.data_dir / "archivos"


@dataclass
class SharedMemory:
    store: SharedStore
    devices: Devices
    bridge: MemoryBridge
    notes: StudyNotes
    # `None` si no hay carpeta o clave de recuperación.
    backups: BackupShelf | None

    async def back_up(self, database: Path, master_key: bytes, now: datetime) -> Made:
        if self.backups is None:
            raise ValueError("No hay dónde respaldar.")
        return await asyncio.to_thread(
            self.backups.make, database, self.store.vault.folder, master_key, now)


def build_backups(settings: AsunaSettings) -> BackupShelf | None:
    shared = settings.shared_memory
    if shared.backup_dir is None or shared.backup_key is None:
        return None
    return BackupShelf(shared.backup_dir, shared.backup_key.get_secret_value().encode("ascii"))


def build_shared_memory(settings: AsunaSettings, db: Database, key: bytes) -> SharedMemory:
    crypto, digest = FieldCrypto(key), KeyedDigest(key)
    owner = settings.identity.owner_id
    repo = SharedMemoryRepo(db)
    store = SharedStore(
        repo, crypto, digest, Vault(vault_folder(settings), crypto), owner_id=owner)
    bridge = MemoryBridge(
        store, MemoriesRepo(db), crypto, digest,
        review_days=settings.memory_functional.review_days)
    store.before_reading = bridge.catch_up
    return SharedMemory(
        store, Devices(repo, crypto, digest, owner_id=owner), bridge,
        StudyNotes(store, ZoneInfo(settings.timezone)), build_backups(settings))


async def nightly(memory: SharedMemory, settings: AsunaSettings, key: bytes) -> None:
    """Mientras el servicio está prendido: los apuntes listos para buscar, el respaldo
    del día y la limpieza."""
    try:
        await memory.notes.get_ready()
    except Exception as error:  # noqa: BLE001 - se leen con la primera pregunta
        logger.warning("No se pudieron leer los apuntes desde antes (%s).", type(error).__name__)
    await asyncio.to_thread(memory.store.vault.clean)
    zone = ZoneInfo(settings.timezone)
    while True:
        try:
            now = datetime.now(zone)
            if memory.backups is not None and await asyncio.to_thread(
                    memory.backups.is_due, now, settings.shared_memory.backup_hour):
                await memory.back_up(settings.paths.db_file, key, now)
            await memory.store.tidy()
        except Exception as error:  # noqa: BLE001 - mañana se intenta otra vez
            logger.error("El respaldo de la memoria falló (%s).", type(error).__name__)
        await asyncio.sleep(_LOOK_EVERY_SECONDS)
