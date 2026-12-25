"""Una Raspberry y una PC de prueba, de verdad, para probar la app contra ellas.

    python tests/casa_de_prueba.py -- <lo que corre las pruebas de la app>

Prende `asuna glasses serve` en una carpeta temporal, con una clave por aparato, y una
PC que ya sabía dos cosas de antes. A la app le da `SHOKO_CASA` (la dirección) y
`SHOKO_CASA_CLAVES` (iPhone, Mac, y la que solo platica). Al terminar revisa que a la PC
le haya llegado lo que se pidió recordar en el iPhone, y qué ve el farol.
"""

from __future__ import annotations

import asyncio
import os
import secrets
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx
from cryptography.fernet import Fernet

from asuna.config.settings import AsunaSettings
from asuna.core.memory.models import MemoryCandidate, MemoryClass, ProvenanceKind
from asuna.app import build_memory_stack
from asuna.security.secrets import MasterKey
from asuna.storage.db import Database
from asuna.storage.migrations_runner import apply_migrations

PORT = int(os.environ.get("PUERTO", "8799"))
HOME = f"http://127.0.0.1:{PORT}"


class Machine:
    def __init__(self, folder: Path, **more: str) -> None:
        folder.mkdir()
        self.folder, self.key = folder, Fernet.generate_key()
        self.env = {
            **{k: v for k, v in os.environ.items() if not k.startswith("ASUNA_")},
            "ASUNA_MASTER_KEY": self.key.decode(), "ASUNA_LLM__PROVIDER": "fake",
            "ASUNA_PATHS__DATA_DIR": str(folder / "data"), "ASUNA_TIMEZONE": "America/Merida",
            "ASUNA_MEMORY_FUNCTIONAL__SEMANTIC_ENABLED": "false", **more}

    def run(self, *words: str) -> str:
        done = subprocess.run([sys.executable, "-m", "asuna", *words], env=self.env, cwd=self.folder,
                              capture_output=True, text=True, timeout=60)
        if done.returncode:
            raise SystemExit(f"asuna {' '.join(words)}: {done.stdout}{done.stderr}")
        return done.stdout

    async def memories(self, *new: tuple[str, MemoryClass]) -> set[str]:
        """Lo que sabe, después de agregarle eso."""
        settings = AsunaSettings(
            _env_file=None, llm={"provider": "fake"}, paths={"data_dir": self.folder / "data"},
            memory_functional={"semantic_enabled": False, "max_proposals_per_hour": 100})
        db = Database(settings.paths.db_file)
        try:
            await apply_migrations(db)
            service = build_memory_stack(settings, db, MasterKey(self.key)).service
            for text, memory_class in new:
                await service.propose("s", MemoryCandidate(
                    content=text, memory_class=memory_class,
                    provenance_kind=ProvenanceKind.EXPLICIT_REQUEST))
                if (await service.confirm("s")).kind != "activated":
                    await service.confirm("s")
            return {(await service.show(row.id, reveal_sensitive=True)).content
                    for row in await service.summaries()}
        finally:
            await db.close()


async def main(command: list[str]) -> int:
    with tempfile.TemporaryDirectory() as place:
        folder, talk = Path(place), secrets.token_urlsafe(32)
        pi = Machine(folder / "raspberry", ASUNA_GLASSES__TOKEN=talk, ASUNA_GLASSES__PORT=str(PORT))
        keys = {kind: pi.run("memoria", "aparato", "nuevo", kind, "--tipo", kind).split()[-1]
                for kind in ("iphone", "mac", "pc", "farol")}
        server = subprocess.Popen([sys.executable, "-m", "asuna", "glasses", "serve"], env=pi.env, cwd=pi.folder)
        try:
            pc = Machine(folder / "pc", ASUNA_SHARED_MEMORY__SERVER=HOME, ASUNA_SHARED_MEMORY__KEY=keys["pc"])
            await pc.memories(("Mi color favorito es el verde", MemoryClass.PREFERENCE),
                              ("Soy alérgico a la penicilina", MemoryClass.PRACTICAL_FACT))
            for _ in range(100):
                try:
                    if httpx.get(f"{HOME}/v1/memoria/yo", headers=bearer(keys["pc"])).status_code == 200:
                        break
                except httpx.TransportError:
                    time.sleep(0.1)
            print(pc.run("memoria", "sincronizar", "--ensayo"), pc.run("memoria", "sincronizar"), sep="")
            result = subprocess.run(command, env={
                **os.environ, "SHOKO_CASA": HOME,
                "SHOKO_CASA_CLAVES": ",".join((keys["iphone"], keys["mac"], talk))}).returncode
            if result:
                return result
            pc.run("memoria", "sincronizar")
            known = await pc.memories()
            # La app corrige el color y agrega el cacahuate.
            assert known == {"Mi color favorito es el rojo", "Soy alérgico a la penicilina",
                             "Soy alérgico al cacahuate"}, "La PC no quedó igual."
            today = httpx.get(f"{HOME}/v1/memoria/hoy", params={"dia": "2026-12-23"},
                              headers=bearer(keys["farol"])).json()
            assert [one["nombre"] for one in today["clases"]] == ["Cálculo", "Física"], today
            print("La PC quedó igual que la app, y el farol sabe qué clases hay ese día.")
            print(pi.run("memoria", "estado"))
            return 0
        finally:
            server.terminate()
            server.wait(20)


def bearer(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


if __name__ == "__main__":
    if len(sys.argv) < 3 or sys.argv[1] != "--":
        raise SystemExit(__doc__)
    raise SystemExit(asyncio.run(main(sys.argv[2:])))
