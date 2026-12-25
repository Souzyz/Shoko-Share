"""`python -m asuna memoria …`: la memoria compartida desde la línea de comandos.

En la Raspberry: claves de los aparatos, estado y respaldos. En la PC: ensayar y
hacer la entrada de sus recuerdos, y seguir al día. Nunca imprime contenido.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from asuna.config.settings import AsunaSettings
from asuna.security.secrets import MissingMasterKeyError, generate_master_key, load_master_key
from asuna.shared_memory.composition import (
    SharedMemory, build_backups, build_shared_memory, vault_folder,
)
from asuna.shared_memory.models import DeviceKind, SharedMemoryError
from asuna.shared_memory.peer import Peer, Rehearsal, Tally

_NO_KEY = ("La memoria compartida necesita la clave maestra (ASUNA_MASTER_KEY o "
           "ASUNA_MASTER_KEY_FILE).")
_NO_SERVER = ("Falta decir dónde está la Raspberry: ASUNA_SHARED_MEMORY__SERVER y "
              "ASUNA_SHARED_MEMORY__KEY (se crea allá con `asuna memoria aparato nuevo`).")
_NO_BACKUP = ("Falta decir dónde respaldar: ASUNA_SHARED_MEMORY__BACKUP_DIR y "
              "ASUNA_SHARED_MEMORY__BACKUP_KEY (se crea con `asuna memoria respaldo clave`).")
# Si algo falla, cuánto se espera antes de volver a intentar.
_RETRY_SECONDS = 30


def add_memory_parser(subparsers) -> None:  # noqa: ANN001
    parser = subparsers.add_parser(
        "memoria", help="Una sola memoria entre el iPhone, la Mac, la PC y la Raspberry")
    commands = parser.add_subparsers(dest="memoria_command", required=True)
    commands.add_parser("estado", help="Cuánto hay y cuándo se vio a cada aparato")

    device = commands.add_parser("aparato", help="Claves, una por aparato")
    device_commands = device.add_subparsers(dest="aparato_command", required=True)
    new = device_commands.add_parser("nuevo", help="Crea la clave de un aparato y la MUESTRA una vez")
    new.add_argument("nombre", help="Cómo se llama, por ejemplo «iPhone»")
    new.add_argument("--tipo", required=True, choices=[kind.value for kind in DeviceKind])
    device_commands.add_parser("lista", help="Los aparatos que pueden entrar")
    remove = device_commands.add_parser("quitar", help="Su clave deja de servir en ese momento")
    remove.add_argument("aparato", help="Su nombre, o el principio de su id")

    sync = commands.add_parser("sincronizar", help="En la PC: ponerse al día con la Raspberry")
    sync.add_argument("--ensayo", action="store_true",
                      help="Solo decir qué pasaría con los recuerdos, sin escribir nada")
    sync.add_argument("--seguir", action="store_true", help="Quedarse al día hasta que se cierre")

    backup = commands.add_parser("respaldo", help="El respaldo de cada noche")
    backup_commands = backup.add_subparsers(dest="respaldo_command", required=True)
    backup_commands.add_parser("clave", help="Genera y MUESTRA una clave de recuperación nueva")
    backup_commands.add_parser("ahora", help="Hace uno en este momento")
    backup_commands.add_parser("lista", help="Los que hay")
    restore = backup_commands.add_parser(
        "restaurar", help="Regresa la memoria de un respaldo (con el servicio apagado)")
    restore.add_argument("archivo", type=Path)
    restore.add_argument("--clave-en", type=Path, metavar="ARCHIVO",
                         help="Dónde dejar la clave maestra del respaldo, si es una Raspberry nueva")
    restore.add_argument("--si", action="store_true",
                         help="Confirma que la memoria que hay ahora se reemplaza")


async def run_memory(settings: AsunaSettings | None, args: argparse.Namespace) -> int:
    if args.memoria_command == "respaldo" and args.respaldo_command == "clave":
        # Igual que `key generate`: solo imprime, no guarda nada.
        print(generate_master_key())
        return 0
    assert settings is not None
    try:
        if args.memoria_command == "respaldo" and args.respaldo_command == "restaurar":
            return await _restore(settings, args)
        try:
            key = load_master_key(settings)
        except MissingMasterKeyError:
            print(_NO_KEY, file=sys.stderr)
            return 2
        from asuna.storage.db import Database
        from asuna.storage.migrations_runner import apply_migrations

        db = Database(settings.paths.db_file)
        try:
            await apply_migrations(db)
            memory = build_shared_memory(settings, db, key)
            if args.memoria_command == "estado":
                return await _state(settings, memory)
            if args.memoria_command == "aparato":
                return await _device(memory, args)
            if args.memoria_command == "sincronizar":
                return await _sync(settings, memory, args)
            return await _backup(settings, memory, key, args)
        finally:
            await db.close()
    except (SharedMemoryError, ValueError) as error:
        print(str(error), file=sys.stderr)
        return 1


def _when(moment: datetime | None, settings: AsunaSettings) -> str:
    if moment is None:
        return "nunca"
    return moment.astimezone(ZoneInfo(settings.timezone)).strftime("%d/%m/%Y %H:%M")


async def _state(settings: AsunaSettings, memory: SharedMemory) -> int:
    counts = await memory.store.repo.counts(memory.store.owner)
    print(f"Cosas compartidas: {sum(counts.values())}")
    for kind, count in sorted(counts.items()):
        print(f"    {kind}: {count}")
    files = await memory.store.repo.files(memory.store.owner)
    print(f"Archivos: {len(files)} ({sum(files.values()) / 1e6:.1f} MB)")
    await _list_devices(settings, memory)
    peer = await memory.store.repo.peer_state(memory.store.owner)
    if peer is not None:
        print(f"Al día con la Raspberry: {_when(peer.caught_up_at, settings)}")
    if memory.backups is None:
        print("Respaldo: apagado. " + _NO_BACKUP)
    else:
        newest = memory.backups.newest()
        print(f"Último respaldo: {'ninguno' if newest is None else newest.name}")
    return 0


async def _list_devices(settings: AsunaSettings, memory: SharedMemory) -> None:
    for device in await memory.devices.all():
        if device.revoked_at is None:
            print(f"[{device.id[:8]}] {device.name} ({device.kind.value}), "
                  f"visto: {_when(device.seen_at, settings)}")


async def _device(memory: SharedMemory, args: argparse.Namespace) -> int:
    if args.aparato_command == "nuevo":
        _, token = await memory.devices.add(args.nombre, DeviceKind(args.tipo))
        print("Su clave, que no se vuelve a enseñar:", file=sys.stderr)
        print(token)
        return 0
    if args.aparato_command == "quitar":
        device = await memory.devices.remove(args.aparato)
        print(f"Listo, la clave de «{device.name}» ya no sirve.")
        return 0
    found = [device for device in await memory.devices.all() if device.revoked_at is None]
    if not found:
        print("Todavía no hay ningún aparato.")
    for device in found:
        print(f"[{device.id[:8]}] {device.name} ({device.kind.value})")
    return 0


def _tell_rehearsal(plan: Rehearsal) -> None:
    print("Ensayo: no se escribió nada, ni aquí ni en la Raspberry.")
    print(f"    Se mandarían: {plan.new}")
    print(f"    Llegarían: {plan.theirs}")
    print(f"    Dicen lo mismo que uno de allá, y queda el más viejo: {plan.same}")
    print(f"    Ya estaban en los dos lados: {plan.both}")
    print(f"    Se olvidaron allá, y se olvidarían aquí: {plan.forgotten}")


def _tell(tally: Tally) -> None:
    print(f"Al día. Llegaron {tally.brought}, se mandaron {tally.sent}, se juntaron "
          f"{tally.merged}, se olvidaron {tally.forgotten}, archivos {tally.files}.")
    if tally.waiting:
        print(f"Faltan {tally.waiting}: se intentan en la siguiente vuelta.")


async def _sync(settings: AsunaSettings, memory: SharedMemory, args: argparse.Namespace) -> int:
    import httpx

    shared = settings.shared_memory
    if shared.server is None or shared.key is None:
        print(_NO_SERVER, file=sys.stderr)
        return 2
    headers = {"Authorization": f"Bearer {shared.key.get_secret_value()}"}
    # Sin redirecciones: la clave no se va a otra dirección.
    async with httpx.AsyncClient(
            base_url=shared.server, headers=headers, timeout=60, follow_redirects=False) as http:
        peer = Peer(memory.store, http, memories=memory.bridge.canonical)
        if args.ensayo:
            _tell_rehearsal(await peer.rehearse())
            return 0
        if await memory.store.repo.peer_state(memory.store.owner) is None:
            _tell_copy(await asyncio.to_thread(_copy_before, settings))
        if not args.seguir:
            _tell(await peer.sync())
            return 0
        was_down = False
        while True:
            try:
                tally = await peer.sync()
                if was_down or tally != Tally():
                    _tell(tally)
                was_down = False
                await peer.follow()
            except SharedMemoryError as error:
                if not was_down:
                    print(str(error), file=sys.stderr)
                was_down = True
                await asyncio.sleep(_RETRY_SECONDS)


def _copy_before(settings: AsunaSettings) -> Path:
    """La base tal como estaba antes de compartir por primera vez."""
    from asuna.storage.backup import backup_database

    now = datetime.now(ZoneInfo(settings.timezone))
    destination = (settings.paths.data_dir / "respaldos"
                   / f"antes-de-compartir-{now:%Y-%m-%d-%H%M%S}.db")
    return backup_database(settings.paths.db_file, destination).path


def _tell_copy(path: Path) -> None:
    print(f"Antes de empezar se guardó una copia de lo que había: {path}")


async def _backup(
    settings: AsunaSettings, memory: SharedMemory, key: bytes, args: argparse.Namespace
) -> int:
    if memory.backups is None:
        print(_NO_BACKUP, file=sys.stderr)
        return 2
    if args.respaldo_command == "ahora":
        made = await memory.back_up(
            settings.paths.db_file, key, datetime.now(ZoneInfo(settings.timezone)))
        print(f"Listo y revisado: {made.path} ({made.size / 1e6:.1f} MB, "
              f"{made.files} archivos nuevos)")
        return 0
    found = memory.backups.all()
    if not found:
        print("Todavía no hay ninguno.")
    for _, path in found:
        print(f"{path.name} ({path.stat().st_size / 1e6:.1f} MB)")
    return 0


async def _restore(settings: AsunaSettings, args: argparse.Namespace) -> int:
    from asuna.core.memory.restore import restore_asuna
    from asuna.storage.db import Database
    from asuna.storage.migrations_runner import apply_migrations

    shelf = build_backups(settings)
    if shelf is None:
        print(_NO_BACKUP, file=sys.stderr)
        return 2
    target = settings.paths.db_file
    if target.exists() and not args.si:
        print("Aquí ya hay una memoria. Con --si se reemplaza por la del respaldo.", file=sys.stderr)
        return 1
    try:
        current: bytes | None = load_master_key(settings)
    except MissingMasterKeyError:
        current = None
    settings.paths.data_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="shoko-", dir=settings.paths.data_dir) as scratch:
        database, key = await asyncio.to_thread(shelf.open, args.archivo, Path(scratch))
        if key != current:
            if args.clave_en is None:
                print("Este respaldo usa otra clave maestra. Repite con --clave-en y la ruta donde "
                      "guardarla; después apunta ASUNA_MASTER_KEY_FILE ahí.", file=sys.stderr)
                return 1
            _save_key(args.clave_en, key)
            print(f"La clave maestra quedó en {args.clave_en}. Apunta ASUNA_MASTER_KEY_FILE ahí.")
        outcome = await restore_asuna(
            database, target, settings.identity.owner_id, overwrite=args.si)
    db = Database(target)
    try:
        await apply_migrations(db)
        # Lo que cambió después del respaldo está en los demás aparatos: con otra
        # época, cada uno vuelve a comparar todo y lo repone.
        await build_shared_memory(settings, db, key).store.start_over()
    finally:
        await db.close()
    files = await asyncio.to_thread(shelf.restore_files, vault_folder(settings))
    print(f"Listo. La memoria es la del respaldo y volvieron {files} archivos. Al prender el "
          "servicio, los demás aparatos reponen lo que cambió después.")
    if outcome.warning is not None:
        print(outcome.warning, file=sys.stderr)
        return 1
    return 0


def _save_key(path: Path, key: bytes) -> None:
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "wb") as out:
        out.write(key)
