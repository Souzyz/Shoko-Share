"""El respaldo de la memoria compartida y su línea de comandos, con archivos de verdad."""

from __future__ import annotations

import asyncio
import hashlib
import re
import socket
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

import httpx
import pytest
from cryptography.fernet import Fernet

from asuna.config.settings import AsunaSettings
from asuna.interfaces.api.memoria import PREFIX
from asuna.interfaces.cli.main import build_parser, run_glasses
from asuna.interfaces.cli.memoria import run_memory
from asuna.shared_memory.backup import BackupProblem, BackupShelf
from asuna.shared_memory.models import Kind, Thing
from asuna.storage.migrations_runner import apply_migrations
from test_conversation import persona_dir  # noqa: F401
from test_shared_memory import Aparato, Casa, new_id

NIGHT = datetime(2027, 1, 8, 4, 10)


def tree(folder: Path) -> set[str]:
    return {p.name for p in folder.rglob("*") if p.is_file()}


async def guarda_archivo(casa: Casa, data: bytes) -> str:
    sha = hashlib.sha256(data).hexdigest()
    store = casa.shared.store
    writer = store.vault.writer(sha)
    writer.write(data)
    await store.keep_file(sha, writer)
    return sha


@pytest.fixture
async def casa(tmp_path):
    one = Casa(tmp_path / "pi", Fernet.generate_key())
    await apply_migrations(one.db)
    yield one
    await one.db.close()


async def test_un_respaldo_se_abre_en_otra_raspberry(casa, tmp_path):
    memory = await casa.recuerda("mi casillero es el 204")
    await casa.shared.store.refresh()
    sha = await guarda_archivo(casa, b"foto" * 400_000)
    key = Fernet.generate_key()
    shelf = BackupShelf(tmp_path / "usb", key)
    made = shelf.make(casa.settings.paths.db_file, casa.shared.store.vault.folder, casa.key, NIGHT)
    assert made.path.name == "shoko-2027-01-08-0410.respaldo" and made.files == 1
    again = shelf.make(casa.settings.paths.db_file, casa.shared.store.vault.folder, casa.key,
                       NIGHT + timedelta(days=1))
    assert again.files == 0, "los archivos no se copian dos veces"

    raw = made.path.read_bytes()
    assert casa.key not in raw and b"SQLite" not in raw and b"casillero" not in raw
    (tmp_path / "nueva").mkdir()
    database, master = BackupShelf(tmp_path / "usb", key).open(made.path, tmp_path / "nueva")
    assert master == casa.key
    new = Casa(tmp_path / "nueva", master)
    new.settings.paths.db_file.parent.mkdir(exist_ok=True)
    database.rename(new.settings.paths.db_file)
    assert shelf.restore_files(new.shared.store.vault.folder) == 1
    assert await new.sabe() == {memory: "mi casillero es el 204"}
    assert b"".join(new.shared.store.read_file(sha)) == b"foto" * 400_000
    await new.db.close()


async def test_un_respaldo_danado_o_con_otra_clave_no_se_abre(casa, tmp_path):
    shelf = BackupShelf(tmp_path / "usb", Fernet.generate_key())
    path = shelf.make(casa.settings.paths.db_file, casa.shared.store.vault.folder, casa.key, NIGHT).path
    whole = path.read_bytes()
    other = BackupShelf(tmp_path / "usb", Fernet.generate_key())
    for index, (reader, data) in enumerate((
            (other, whole), (shelf, whole[:-200]), (shelf, b"otra cosa"), (shelf, whole[:17]))):
        path.write_bytes(data)
        folder = tmp_path / f"prueba-{index}"
        folder.mkdir()
        with pytest.raises(BackupProblem):
            reader.open(path, folder)


def test_cuales_respaldos_se_quedan(tmp_path):
    shelf = BackupShelf(tmp_path, Fernet.generate_key())
    (tmp_path / "shoko-de-otra-cosa.respaldo").write_text("x")
    for day in range(120):
        moment = NIGHT + timedelta(days=day)
        (tmp_path / moment.strftime("shoko-%Y-%m-%d-%H%M.respaldo")).write_text("x")
        shelf._prune()  # noqa: SLF001
    dates = [made.date() for made, _ in shelf.all()]
    last = (NIGHT + timedelta(days=119)).date()
    assert dates[:7] == [last - timedelta(days=n) for n in range(7)]
    assert 9 <= len(dates) <= 12 and (last - dates[-1]).days <= 62
    assert (tmp_path / "shoko-de-otra-cosa.respaldo").exists(), "lo ajeno no se toca"


def test_cuando_toca(tmp_path):
    shelf = BackupShelf(tmp_path, Fernet.generate_key())
    assert shelf.is_due(NIGHT, 4), "el primero, de una vez"
    (tmp_path / NIGHT.strftime("shoko-%Y-%m-%d-%H%M.respaldo")).write_text("x")
    assert not shelf.is_due(NIGHT + timedelta(hours=5), 4)
    assert not shelf.is_due(NIGHT.replace(day=9, hour=3), 4)
    assert shelf.is_due(NIGHT.replace(day=9, hour=4), 4)
    assert shelf.is_due(NIGHT.replace(day=12, hour=1), 4), "estuvo apagada: en cuanto se pueda"


async def test_lo_que_se_borra_sale_tambien_del_respaldo_con_el_tiempo(casa, tmp_path):
    sha = await guarda_archivo(casa, b"foto")
    store, shelf = casa.shared.store, BackupShelf(tmp_path / "usb", Fernet.generate_key())

    def back_up(days: int) -> None:
        shelf.make(casa.settings.paths.db_file, store.vault.folder, casa.key, NIGHT + timedelta(days=days))

    back_up(0)
    name = store.file_key(sha).hex()
    store.vault.remove(store.file_key(sha))
    back_up(1)
    back_up(60)
    assert name in tree(shelf.files_folder)
    back_up(70)
    assert tree(shelf.files_folder) == set()


# --- La línea de comandos -------------------------------------------------------


def ordenes(*words: str):
    return build_parser().parse_args(["memoria", *words])


async def test_restaurar_en_una_raspberry_nueva(casa, tmp_path, capsys):
    memory = await casa.recuerda("mi casillero es el 204")
    [outcome] = await casa.shared.store.put([(Thing(Kind.PLAN, "-", "{}"), 0)], "x")
    assert outcome.status == "ok"
    epoch, _ = await casa.shared.store.state()
    backup_key = Fernet.generate_key().decode()
    shared = {"backup_dir": tmp_path / "usb", "backup_key": backup_key}
    old = casa.settings.model_copy(update={
        "shared_memory": type(casa.settings.shared_memory)(**shared)})
    (tmp_path / "clave").write_bytes(casa.key)
    old.master_key_file = tmp_path / "clave"
    assert await run_memory(old, ordenes("respaldo", "ahora")) == 0
    [path] = (tmp_path / "usb").glob("*.respaldo")

    new = AsunaSettings(_env_file=None, paths={"data_dir": tmp_path / "nueva"}, shared_memory=shared)
    assert await run_memory(new, ordenes("respaldo", "restaurar", str(path))) == 1
    assert not new.paths.db_file.exists() and "--clave-en" in capsys.readouterr().err
    assert await run_memory(new, ordenes(
        "respaldo", "restaurar", str(path), "--clave-en", str(tmp_path / "clave-nueva"))) == 0
    assert (tmp_path / "clave-nueva").read_bytes() == casa.key
    assert (tmp_path / "clave-nueva").stat().st_mode & 0o777 == 0o600
    restored = Casa(tmp_path / "nueva", casa.key)
    assert await restored.sabe() == {memory: "mi casillero es el 204"}
    assert (await restored.shared.store.state())[0] != epoch, "los demás comparan todo otra vez"
    await restored.db.close()

    new.master_key_file = tmp_path / "clave-nueva"
    assert await run_memory(new, ordenes("respaldo", "restaurar", str(path))) == 1, "no pisa sin --si"
    assert await run_memory(new, ordenes("respaldo", "restaurar", str(path), "--si")) == 0


async def test_claves_y_estado_sin_ensenar_contenido(casa, tmp_path, capsys):
    await casa.recuerda("mi casillero es el 204")
    settings = casa.settings
    (tmp_path / "clave").write_bytes(casa.key)
    (tmp_path / "clave").chmod(0o600)
    settings.master_key_file = tmp_path / "clave"
    assert await run_memory(settings, ordenes("aparato", "nuevo", "iPhone", "--tipo", "iphone")) == 0
    token = capsys.readouterr().out.strip()
    assert (await casa.shared.devices.find(token)).name == "iPhone"
    assert await run_memory(settings, ordenes("estado")) == 0
    said = capsys.readouterr().out
    assert "iPhone (iphone)" in said and "casillero" not in said and token not in said
    assert await run_memory(settings, ordenes("aparato", "quitar", "iPhone")) == 0
    assert await casa.shared.devices.find(token) is None
    assert await run_memory(settings, ordenes("aparato", "quitar", "iPhone")) == 1
    assert await run_memory(settings, ordenes("sincronizar")) == 2, "falta decir dónde está"
    assert await run_memory(None, ordenes("respaldo", "clave")) == 0
    Fernet(capsys.readouterr().out.split()[-1].encode())


@pytest.mark.parametrize("address", ["http://raspberry.local:8787", "ftp://x", "https://a@b"])
def test_la_direccion_va_con_https(address):
    with pytest.raises(ValueError):
        AsunaSettings(_env_file=None, shared_memory={"server": address})


async def test_el_servicio_de_verdad_por_la_red(tmp_path, persona_dir, capsys, monkeypatch):  # noqa: F811
    """`asuna glasses serve` completo, en un puerto real, con la PC sincronizando por
    la línea de comandos, y apagándose aunque alguien esté esperando un cambio."""
    import uvicorn

    servers: list[uvicorn.Server] = []
    real = uvicorn.Server.serve

    async def serve(self, *args, **options):
        servers.append(self)
        # Sin tocar las señales del proceso de pruebas.
        return await self._serve(*args, **options)  # noqa: SLF001

    monkeypatch.setattr(uvicorn.Server, "serve", serve)
    assert real is not serve
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]

    def settings(name: str, **extra) -> AsunaSettings:
        folder = tmp_path / name
        folder.mkdir()
        (folder / "clave").write_bytes(Fernet.generate_key())
        return AsunaSettings(
            _env_file=None, llm={"provider": "fake"}, master_key_file=folder / "clave",
            paths={"data_dir": folder / "data", "persona_dir": persona_dir},
            memory_functional={"semantic_enabled": False}, **extra)

    pi = settings("pi", glasses={"token": "k" * 43, "port": port}, shared_memory={
        "backup_dir": tmp_path / "usb", "backup_key": Fernet.generate_key().decode()})
    assert await run_memory(pi, ordenes("aparato", "nuevo", "PC", "--tipo", "pc")) == 0
    token = capsys.readouterr().out.strip()
    running = asyncio.create_task(run_glasses(pi))
    try:
        async with httpx.AsyncClient(
                base_url=f"http://127.0.0.1:{port}",
                headers={"Authorization": f"Bearer {token}"}) as http:
            for _ in range(100):
                try:
                    if (await http.get(PREFIX + "/yo")).status_code == 200:
                        break
                except httpx.ConnectError:
                    await asyncio.sleep(0.05)
            phone = Aparato(http)
            await phone.recuerda("me gusta el té sin azúcar")
            data = b"x" * 3_000_000
            sha = hashlib.sha256(data).hexdigest()
            assert (await phone.pide("PUT", f"/archivos/{sha}", content=data)).status_code == 200
            await phone.manda({"kind": "keepsake", "id": new_id(), "base": 0, "body": "{}", "file": {
                "sha256": sha, "suffix": "pdf", "size": len(data)}})

            pc = settings("pc", shared_memory={"server": f"http://127.0.0.1:{port}", "key": token})
            assert await run_memory(pc, ordenes("sincronizar", "--ensayo")) == 0
            assert "Llegarían: 1" in capsys.readouterr().out
            assert await run_memory(pc, ordenes("sincronizar")) == 0
            said = capsys.readouterr().out
            assert "antes-de-compartir" in said and "archivos 1" in said and "té" not in said
            assert list((pc.paths.data_dir / "respaldos").glob("*.db"))

            for _ in range(100):
                if list((tmp_path / "usb").glob("*.respaldo")):
                    break
                await asyncio.sleep(0.05)
            backup = await http.get(PREFIX + "/respaldo")
            assert backup.status_code == 200 and backup.content.startswith(b"SHOKO-RESPALDO")

            waiting = asyncio.create_task(
                phone.pide("GET", "/cambios", params={"desde": 10_000, "espera": 25}))
            await asyncio.sleep(0.2)
            servers[0].should_exit = True
            assert (await asyncio.wait_for(waiting, 4)).status_code == 200
    finally:
        servers[0].should_exit = True
        assert await asyncio.wait_for(running, 10) == 0
    connection = sqlite3.connect(pc.paths.db_file)
    assert connection.execute("SELECT COUNT(*) FROM memories").fetchone()[0] == 1
    connection.close()
    assert not re.search("té sin azúcar", capsys.readouterr().out)
