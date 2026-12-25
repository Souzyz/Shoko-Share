"""La memoria compartida: la Raspberry de verdad (rutas, base y cifrado) y varios
aparatos que hablan con ella. La PC es el cliente real; el iPhone se simula con las
mismas peticiones que manda la app."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import httpx
import pytest
from cryptography.fernet import Fernet

from asuna.config.glasses import GlassesSettings
from asuna.config.settings import AsunaSettings
from asuna.core.memory.models import MemoryCandidate, MemoryClass, ProvenanceKind
from asuna.interfaces.api.glasses import HEALTH_PATH, create_glasses_app
from asuna.interfaces.api.memoria import PREFIX, add_memory_routes
from asuna.app import build_memory_stack
from asuna.security.secrets import MasterKey
from asuna.shared_memory.composition import build_shared_memory
from asuna.shared_memory.models import DeviceKind, Kind, from_millis, to_millis
from asuna.shared_memory.peer import Peer, PeerError
from asuna.shared_memory.today import coming
from asuna.storage.db import Database
from asuna.storage.migrations_runner import apply_migrations

TOKEN = "k" * 43
NOON = datetime(2026, 12, 25, 18, tzinfo=timezone.utc)


def new_id() -> str:
    return str(uuid.uuid4()).upper()


class Aparato:
    """Las peticiones de la app, con nombres cortos. Recuerda la época y por dónde va."""

    def __init__(self, http: httpx.AsyncClient) -> None:
        self.http, self.cursor, self.epoch = http, 0, ""

    async def pide(self, method: str, path: str, **options) -> httpx.Response:
        return await self.http.request(method, PREFIX + path, **options)

    async def manda(self, *things: dict, gone: tuple[str, ...] = ()) -> dict:
        if not self.epoch:
            self.epoch = (await self.pide("GET", "/estado")).json()["epoch"]
        answer = await self.pide("POST", "/cosas", json={
            "epoch": self.epoch, "things": list(things), "gone": list(gone)})
        assert answer.status_code == 200, answer.text
        return answer.json()

    async def trae(self) -> dict:
        page = (await self.pide("GET", "/cambios", params={"desde": self.cursor})).json()
        self.cursor = page["next"]
        return page

    async def recuerda(self, text: str, fact_id: str | None = None, base: int = 0,
                       at: datetime = NOON, **extra) -> dict:
        thing = fact(text, fact_id or new_id(), base, at, **extra)
        return {**thing, **(await self.manda(thing))["results"][0]}


def thing(kind: str, thing_id: str, value: dict, base: int = 0, **extra) -> dict:
    return {"kind": kind, "id": thing_id, "base": base,
            "body": json.dumps(value, ensure_ascii=False), **extra}


def fact(text: str, fact_id: str, base: int = 0, at: datetime = NOON, **extra) -> dict:
    return thing("fact", fact_id, {
        "id": fact_id, "text": text, "date": to_millis(NOON), "changedAt": to_millis(at), **extra}, base)


class Casa:
    """Una Shoko con su base: la Raspberry o la PC."""

    def __init__(self, folder, key: bytes) -> None:
        self.settings = AsunaSettings(
            _env_file=None, llm={"provider": "fake"}, paths={"data_dir": folder},
            memory_functional={"semantic_enabled": False, "max_proposals_per_hour": 100},
            timezone="America/Merida")
        self.db = Database(self.settings.paths.db_file)
        self.key = key
        self.shared = build_shared_memory(self.settings, self.db, key)
        self.memories = build_memory_stack(self.settings, self.db, MasterKey(key)).service

    async def recuerda(self, text: str, memory_class=MemoryClass.PRACTICAL_FACT) -> str:
        await self.memories.propose("s", MemoryCandidate(
            content=text, memory_class=memory_class,
            provenance_kind=ProvenanceKind.EXPLICIT_REQUEST))
        result = await self.memories.confirm("s")
        if result.kind != "activated":
            result = await self.memories.confirm("s")
        return result.view.id

    async def sabe(self) -> dict[str, str]:
        rows = await self.memories.summaries()
        return {row.id: (await self.memories.show(row.id, reveal_sensitive=True)).content
                for row in rows}


@pytest.fixture
async def mundo(tmp_path):
    opened: list = []

    async def casa(name: str, key: bytes | None = None) -> Casa:
        one = Casa(tmp_path / name, key or Fernet.generate_key())
        await apply_migrations(one.db)
        opened.append(one.db.close)
        return one

    pi = await casa("raspberry")
    service = create_glasses_app(
        SimpleNamespace(photos_available=False), GlassesSettings(token=TOKEN))
    service.state.door.devices = pi.shared.devices
    add_memory_routes(service, pi.shared.store, timezone_name="America/Merida")

    def linea(token: str) -> httpx.AsyncClient:
        http = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=service), base_url="http://shoko",
            headers={"Authorization": f"Bearer {token}"})
        opened.append(http.aclose)
        return http

    async def aparato(name: str, kind: DeviceKind) -> httpx.AsyncClient:
        return linea((await pi.shared.devices.add(name, kind))[1])

    async def pc(name: str = "pc") -> tuple[Casa, Peer]:
        one = await casa(name)
        http = await aparato(name, DeviceKind.PC)
        return one, Peer(one.shared.store, http, memories=one.shared.bridge.canonical)

    async def app(name: str = "iPhone", kind: DeviceKind = DeviceKind.IPHONE) -> Aparato:
        return Aparato(await aparato(name, kind))

    yield SimpleNamespace(pi=pi, pc=pc, app=app, linea=linea, casa=casa, service=service)
    for close in reversed(opened):
        await close()


# --- Claves ------------------------------------------------------------------


async def test_cada_aparato_entra_con_su_clave_y_se_puede_quitar(mundo):
    device, token = await mundo.pi.shared.devices.add("  iPhone   de casa ", DeviceKind.IPHONE)
    phone = mundo.linea(token)
    assert (await phone.get(PREFIX + "/yo")).json() == {
        "status": "ok", "aparato": device.id, "nombre": "iPhone de casa", "tipo": "iphone"}
    assert (await phone.get(HEALTH_PATH)).json()["memory"] is True, "también sirve para lo de siempre"
    await mundo.pi.shared.devices.remove("iphone de casa")
    assert (await phone.get(PREFIX + "/yo")).status_code == 401
    assert (await phone.get(HEALTH_PATH)).status_code == 401


async def test_la_clave_de_siempre_platica_pero_no_copia_la_memoria(mundo):
    old = mundo.linea(TOKEN)
    assert (await old.get(HEALTH_PATH)).status_code == 200
    for path in ("/estado", "/cambios", "/hoy", "/yo", "/respaldo"):
        answer = await old.get(PREFIX + path)
        assert (answer.status_code, answer.json()["status"]) == (403, "falta_clave_propia"), path
    assert (await mundo.linea("x" * 43).get(PREFIX + "/estado")).status_code == 401


async def test_el_farol_solo_pregunta_por_hoy_y_por_si_mismo(mundo):
    farol = await mundo.app("Farol", DeviceKind.FAROL)
    assert (await farol.pide("GET", "/yo")).json()["tipo"] == "farol"
    assert (await farol.pide("GET", "/hoy")).json() == {
        "status": "ok", "actualizado": None, "clases": [], "entregas": [],
        "gafas": {"puestas": False, "visto": None}}
    sha = "a" * 64
    for method, path in (("GET", "/estado"), ("GET", "/cambios"), ("POST", "/cosas"),
                         ("GET", f"/archivos/{sha}"), ("PUT", f"/archivos/{sha}"), ("GET", "/respaldo")):
        assert (await farol.pide(method, path)).status_code == 403, path


async def test_ni_la_base_ni_los_nombres_de_archivo_dicen_nada(mundo, tmp_path):
    phone = await mundo.app("iPhone secreto")
    data = b"la foto del pizarron"
    sha = hashlib.sha256(data).hexdigest()
    await phone.pide("PUT", f"/archivos/{sha}", content=data)
    file = {"sha256": sha, "suffix": "jpg", "size": len(data)}
    await phone.manda(
        thing("keepsake", new_id(), {"keepsake": {"text": "examen de fisica"}}, file=file),
        thing("homework", "tarea-de-calculo", {"done": True}))
    await phone.recuerda("mi casillero es el 204")
    await mundo.pi.db.fetch_all("PRAGMA wal_checkpoint(TRUNCATE)")
    everything = b"".join(p.read_bytes() for p in (tmp_path / "raspberry").rglob("*") if p.is_file())
    names = " ".join(str(p) for p in (tmp_path / "raspberry").rglob("*"))
    for secret in ("examen", "calculo", "casillero", "secreto", "pizarron", sha):
        assert secret.encode() not in everything and secret not in names, secret


# --- Ponerse al día ------------------------------------------------------------


async def test_lo_que_guarda_uno_le_llega_al_otro_igual_letra_por_letra(mundo):
    phone, mac = await mundo.app(), await mundo.app("Mac", DeviceKind.MAC)
    body = '{"expense":{"_0":{"amount":0.1,"at":1798222000123,"note":"café ☕️"}}}'
    expense = new_id()
    sent = (await phone.manda({"kind": "expense", "id": expense, "base": 0, "body": body}))["results"][0]
    page = await mac.trae()
    assert page["things"] == [{"kind": "expense", "id": expense, "rev": sent["rev"], "body": body}]
    assert (await mac.trae())["things"] == [], "lo visto no se repite"


async def test_reintentar_no_cambia_nada(mundo):
    phone = await mundo.app()
    plan = thing("plan", "-", {"plan": 1})
    first = (await phone.manda(plan))["results"][0]
    assert (await phone.manda(plan))["results"][0] == first
    assert (await phone.pide("GET", "/estado")).json()["rev"] == first["rev"]


async def test_dos_cambios_al_mismo_tiempo_no_se_pisan(mundo):
    phone, mac = await mundo.app(), await mundo.app("Mac", DeviceKind.MAC)
    base = (await phone.manda(thing("homework", "7", {"v": 0})))["results"][0]["rev"]
    ok = (await mac.manda(thing("homework", "7", {"v": "mac"}, base)))["results"][0]
    clash = (await phone.manda(thing("homework", "7", {"v": "iphone"}, base)))["results"][0]
    assert ok["status"] == "ok" and clash["status"] == "conflict"
    assert json.loads(clash["current"]["body"]) == {"v": "mac"}
    joined = (await phone.manda(thing("homework", "7", {"v": "los dos"}, clash["rev"])))["results"][0]
    assert joined["status"] == "ok"
    assert [json.loads(t["body"]) for t in (await mac.trae())["things"]] == [{"v": "los dos"}]


async def test_borrar_gana_y_no_revive(mundo):
    phone, mac = await mundo.app(), await mundo.app("Mac", DeviceKind.MAC)
    photo, unseen = new_id(), new_id()
    base = (await phone.manda(thing("keepsake", photo, {"v": 0})))["results"][0]["rev"]
    await mac.manda(gone=(photo.lower(), unseen))
    late = await phone.manda(thing("keepsake", photo, {"v": 1}, base), thing("deck", unseen, {"v": 1}))
    assert [r["status"] for r in late["results"]] == ["gone", "gone"]
    page = await phone.trae()
    assert page["things"] == [] and {g["id"] for g in page["gone"]} == {photo, unseen}
    assert (await phone.manda(gone=(photo,)))["gone"] == [
        g for g in page["gone"] if g["id"] == photo], "decirlo otra vez no hace otro cambio"


async def test_llega_en_partes_sin_saltarse_nada(mundo):
    phone, mac = await mundo.app(), await mundo.app("Mac", DeviceKind.MAC)
    ids = [new_id() for _ in range(25)]
    for one in ids:
        await phone.manda(thing("miss", one, {"v": one}))
    await phone.manda(gone=tuple(ids[3:6]))
    seen, gone, rounds, more = [], [], 0, True
    while more:
        page = (await mac.pide("GET", "/cambios", params={"desde": mac.cursor, "limite": 4})).json()
        mac.cursor, more, rounds = page["next"], page["more"], rounds + 1
        seen += [t["id"] for t in page["things"]]
        gone += [g["id"] for g in page["gone"]]
    assert seen == ids[:3] + ids[6:] and gone == ids[3:6] and rounds == 7


async def test_una_cosa_enorme_viaja_sola_pero_viaja(mundo):
    phone, mac = await mundo.app(), await mundo.app("Mac", DeviceKind.MAC)
    for index in range(3):
        await phone.manda(thing("school", f"aparato-{index}", {"text": "x" * (3 << 20)}))
    pages = []
    while not pages or pages[-1]["more"]:
        pages.append(await mac.trae())
    assert [len(page["things"]) for page in pages] == [1, 1, 1]


async def test_esperar_contesta_en_cuanto_algo_cambia(mundo):
    import asyncio

    phone, mac = await mundo.app(), await mundo.app("Mac", DeviceKind.MAC)
    waiting = asyncio.ensure_future(mac.pide("GET", "/cambios", params={"desde": 0, "espera": 20}))
    await asyncio.sleep(0.05)
    assert not waiting.done()
    await phone.manda(thing("plan", "-", {"plan": 1}))
    page = (await asyncio.wait_for(waiting, 2)).json()
    assert len(page["things"]) == 1
    mundo.service.state.door.is_closing = lambda: True
    late = await asyncio.wait_for(
        mac.pide("GET", "/cambios", params={"desde": page["next"], "espera": 20}), 2)
    assert late.json()["things"] == [], "al apagarse, nadie se queda esperando"


async def test_lo_privado_y_lo_desconocido_no_entra(mundo):
    phone = await mundo.app()
    answer = await phone.manda(
        thing("lesson", new_id(), {"lesson": {"turns": [{"text": "a", "isPrivate": True}]}}),
        thing("lesson", new_id(), {"lesson": {"isPrivate": False}}),
        thing("chat", new_id(), {"text": "hola"}),
        {"kind": "plan", "id": "-", "base": 0, "body": "no es json"},
        thing("keepsake", "no-es-un-uuid", {}))
    assert [r["status"] for r in answer["results"]] == ["refused", "ok", "refused", "refused", "refused"]


async def test_la_platica_va_por_dia_y_por_aparato_sin_lo_privado(mundo):
    phone, mac = await mundo.app(), await mundo.app("Mac", DeviceKind.MAC)
    today = f"20812-{new_id()}"
    said = {"talk": {"_0": {"day": 20812, "turns": [{"text": "¿y mañana?", "reply": "Física a las 10."}]}}}
    quoted = {"talk": {"_0": {"day": 20812, "turns": [{"text": "¿qué dijo Ana?", "isPrivate": True}]}}}
    answer = await phone.manda(
        thing("talk", today, said),
        thing("talk", "-", {"talkCleared": {"_0": 820000000000}}),
        thing("talk", f"20813-{new_id()}", quoted))
    assert [r["status"] for r in answer["results"]] == ["ok", "ok", "refused"]
    page = await mac.pide("GET", "/cambios")
    assert {t["id"] for t in page.json()["things"]} == {today, "-"}


async def test_si_la_memoria_se_restauro_hay_que_comparar_todo(mundo):
    phone = await mundo.app()
    await phone.manda(thing("plan", "-", {"plan": 1}))
    await mundo.pi.shared.store.start_over()
    late = await phone.pide("POST", "/cosas", json={
        "epoch": phone.epoch, "things": [thing("plan", "-", {"plan": 2}, 1)]})
    assert (late.status_code, late.json()["status"]) == (409, "otra_epoca")


# --- Archivos --------------------------------------------------------------------


@pytest.mark.parametrize("size", [0, 5, 1 << 20, (1 << 20) + 1, 3 << 20])
async def test_un_archivo_va_y_viene_entero(mundo, size):
    phone, mac = await mundo.app(), await mundo.app("Mac", DeviceKind.MAC)
    data = bytes(range(256)) * (size // 256) + b"z" * (size % 256)
    sha = hashlib.sha256(data).hexdigest()
    assert (await phone.pide("HEAD", f"/archivos/{sha}")).status_code == 404
    assert (await phone.pide("PUT", f"/archivos/{sha}", content=data)).status_code == 200
    assert (await mac.pide("HEAD", f"/archivos/{sha}")).headers["content-length"] == str(size)
    assert (await mac.pide("GET", f"/archivos/{sha}")).content == data


async def test_un_archivo_a_medias_o_cambiado_no_se_guarda(mundo, tmp_path):
    phone = await mundo.app()
    sha = hashlib.sha256(b"lo que era").hexdigest()
    assert (await phone.pide("PUT", f"/archivos/{sha}", content=b"otra cosa")).status_code == 422
    assert (await phone.pide("HEAD", f"/archivos/{sha}")).status_code == 404
    assert not [p for p in (tmp_path / "raspberry" / "archivos").rglob("*") if p.is_file()]
    file = {"sha256": sha, "suffix": "jpg", "size": 10}
    answer = await phone.manda(thing("keepsake", new_id(), {}, file=file))
    assert answer["results"][0]["status"] == "no_file", "primero el archivo, luego la cosa"


async def test_el_archivo_se_queda_al_cambiar_la_cosa_y_se_va_al_borrarla(mundo, tmp_path):
    phone, mac = await mundo.app(), await mundo.app("Mac", DeviceKind.MAC)
    data = b"foto"
    sha = hashlib.sha256(data).hexdigest()
    await phone.pide("PUT", f"/archivos/{sha}", content=data)
    file = {"sha256": sha, "suffix": "jpg", "size": len(data)}
    one, other = new_id(), new_id()
    base = (await phone.manda(thing("keepsake", one, {"v": 0}, file=file),
                              thing("keepsake", other, {"v": 0}, file=file)))["results"][0]["rev"]
    await mac.manda(thing("keepsake", one, {"v": 1}, base))
    [_, changed] = (await phone.trae())["things"]
    assert changed["file"] == file and json.loads(changed["body"]) == {"v": 1}
    await phone.manda(gone=(one,))
    assert (await mac.pide("GET", f"/archivos/{sha}")).content == data, "la otra todavía la usa"
    await phone.manda(gone=(other,))
    assert (await mac.pide("GET", f"/archivos/{sha}")).status_code == 404
    assert not [p for p in (tmp_path / "raspberry" / "archivos").rglob("*") if p.is_file()]


async def test_un_archivo_danado_en_el_disco_se_nota(mundo):
    from asuna.shared_memory.models import DamagedFileError

    phone = await mundo.app()
    data = b"a" * (2 << 20)
    sha = hashlib.sha256(data).hexdigest()
    await phone.pide("PUT", f"/archivos/{sha}", content=data)
    store = mundo.pi.shared.store
    path = store.vault.path(store.file_key(sha))
    whole = path.read_bytes()
    first = 4 + int.from_bytes(whole[:4], "big")
    for damaged in (whole[:first], whole[first:], whole[:first] * 2, whole[:-3]):
        path.write_bytes(damaged)
        with pytest.raises(DamagedFileError):
            b"".join(store.read_file(sha))


async def test_un_archivo_que_nadie_usa_se_limpia_al_dia_siguiente(mundo):
    phone = await mundo.app()
    sha = hashlib.sha256(b"sola").hexdigest()
    await phone.pide("PUT", f"/archivos/{sha}", content=b"sola")
    store = mundo.pi.shared.store
    assert await store.tidy() == 0
    store._clock = lambda: datetime.now(timezone.utc) + timedelta(days=2)  # noqa: SLF001
    assert await store.tidy() == 1
    assert await store.has_file(sha) is None


# --- Los recuerdos de Shoko ---------------------------------------------------------


async def test_un_recuerda_que_del_iphone_lo_sabe_la_shoko_de_la_raspberry(mundo):
    phone, mac = await mundo.app(), await mundo.app("Mac", DeviceKind.MAC)
    said = await phone.recuerda("me gusta el té sin azúcar")
    assert (await mac.trae())["things"][0]["id"] == said["id"]
    assert list((await mundo.pi.sabe()).values()) == ["me gusta el té sin azúcar"]
    [known] = await mundo.pi.memories.summaries()
    assert known.id == uuid.UUID(said["id"]).hex
    [told] = (await phone.trae())["things"]
    assert json.loads(told["body"])["class"] == "preference", "la Raspberry dice qué clase es"
    assert (await phone.trae())["things"] == [], "y ahí para: no se quedan mandándoselo"


async def test_lo_que_se_corrige_u_olvida_platicando_llega_a_los_aparatos(mundo):
    phone = await mundo.app()
    memory = await mundo.pi.recuerda("mi casillero es el 204")
    [first] = (await phone.trae())["things"]
    assert json.loads(first["body"])["text"] == "mi casillero es el 204"
    await phone.recuerda("mi casillero es el 310", first["id"], first["rev"], NOON + timedelta(days=400))
    await phone.trae()
    assert await mundo.pi.sabe() == {memory: "mi casillero es el 310"}
    await mundo.pi.memories.forget_by_prefix(memory)
    page = await phone.trae()
    assert [g["id"] for g in page["gone"]] == [first["id"]]


async def test_olvidarlo_en_el_iphone_lo_olvida_en_la_raspberry(mundo):
    phone = await mundo.app()
    said = await phone.recuerda("mi casillero es el 204")
    await phone.trae()
    await phone.manda(gone=(said["id"],))
    await phone.trae()
    assert await mundo.pi.sabe() == {}
    again = await phone.manda(fact("mi casillero es el 204", said["id"]))
    assert again["results"][0]["status"] == "gone"


async def test_lo_muy_personal_de_la_pc_llega_velado_al_iphone(mundo):
    phone, other = await mundo.app(), await mundo.app("PC 2", DeviceKind.PC)
    pc = await mundo.app("PC", DeviceKind.PC)
    said = await pc.recuerda("soy alérgico a la penicilina")
    seen = {}
    for device in (phone, other):
        [arrived] = (await device.trae())["things"]
        seen[device] = json.loads(arrived["body"])
    assert "text" not in seen[phone] and seen[phone]["sensitivity"] in ("private", "highly_sensitive")
    assert seen[other]["text"] == "soy alérgico a la penicilina"
    veiled = await phone.manda({**thing("fact", said["id"], seen[phone]), "base": 2})
    assert veiled["results"][0]["status"] == "refused", "lo velado no borra lo que decía"


async def test_lo_que_se_dijo_en_el_iphone_se_ve_en_la_mac_aunque_sea_personal(mundo):
    phone, mac = await mundo.app(), await mundo.app("Mac", DeviceKind.MAC)
    pc, peer = await mundo.pc()
    await pc.recuerda("soy alérgico a la penicilina")
    await phone.recuerda("soy alérgico al cacahuate")

    async def sees(device: Aparato) -> set[str]:
        device.cursor, facts = 0, (await device.trae())["things"]
        return {json.loads(one["body"]).get("text", "?") for one in facts}

    await peer.sync()
    await peer.sync()
    assert await sees(phone) == await sees(mac) == {"soy alérgico al cacahuate", "?"}
    # Corregido en la PC, se sigue viendo.
    [corrected] = [key for key, text in (await pc.sabe()).items() if "cacahuate" in text]
    await pc.memories.propose_correction("s", corrected, "soy alérgico al cacahuate y a la nuez")
    # Lo personal se confirma dos veces.
    await pc.memories.confirm("s")
    await pc.memories.confirm("s")
    await peer.sync()
    assert await sees(mac) == {"soy alérgico al cacahuate y a la nuez", "?"}
    # Y si dice en el iPhone lo que la PC ya sabía, también: no se le esconde lo que él mismo dijo.
    await phone.recuerda("Soy alérgico a la penicilina", date=to_millis(
        datetime.now(timezone.utc) + timedelta(hours=1)))
    await peer.sync()
    assert await sees(mac) == {"soy alérgico al cacahuate y a la nuez", "soy alérgico a la penicilina"}
    assert len(await pc.sabe()) == len(await mundo.pi.sabe()) == 2


async def test_una_contrasena_no_entra_a_lo_que_shoko_platica(mundo):
    phone = await mundo.app()
    await phone.recuerda("contraseña: Qw3rty!2026xyz")
    await phone.trae()
    assert await mundo.pi.sabe() == {}
    assert not await mundo.pi.shared.store.repo.fact_news("max", "fact"), "no se queda intentándolo"


async def test_hoy_sale_de_lo_que_manda_el_iphone(mundo):
    phone, farol = await mundo.app(), await mundo.app("Farol", DeviceKind.FAROL)

    def at(day: int, hour: int) -> int:  # Hora de Mérida, UTC-6.
        return to_millis(datetime(2027, 1, day, hour + 6, tzinfo=timezone.utc))

    await phone.manda(
        thing("week", "-", {"at": at(7, 8), "classes": [
            {"id": "b", "name": "Cálculo", "starts": at(8, 11), "ends": at(8, 12), "state": "cancelled"},
            {"id": "a", "name": "Física", "room": "204", "starts": at(8, 9), "ends": at(8, 11),
             "leave": at(8, 8), "state": "normal"},
            {"id": "c", "name": "Física", "starts": at(9, 9), "ends": at(9, 11)}],
            "due": [{"id": "t", "name": "Reporte", "course": "Física", "due": at(8, 17)}]}),
        thing("wear", "-", {"at": at(7, 8), "worn": True}))
    said = (await farol.pide("GET", "/hoy", params={"dia": "2027-01-08"})).json()
    assert said["actualizado"] == "2027-01-07T08:00:00-06:00"
    assert said["clases"] == [
        {"id": "a", "nombre": "Física", "salon": "204", "empieza": "2027-01-08T09:00:00-06:00",
         "termina": "2027-01-08T11:00:00-06:00", "salir": "2027-01-08T08:00:00-06:00", "estado": "normal"},
        {"id": "b", "nombre": "Cálculo", "salon": None, "empieza": "2027-01-08T11:00:00-06:00",
         "termina": "2027-01-08T12:00:00-06:00", "salir": None, "estado": "cancelada"}]
    assert said["entregas"] == [{"id": "t", "nombre": "Reporte", "materia": "Física",
                                 "para": "2027-01-08T17:00:00-06:00", "hecha": False}]
    assert said["gafas"] == {"puestas": True, "visto": "2027-01-07T08:00:00-06:00"}

    async def coming_at(day: int, hour: int) -> str | None:
        return await coming(
            mundo.pi.shared.store, from_millis(at(day, hour)), ZoneInfo("America/Merida"))

    assert await coming_at(7, 17) == (
        "Lo que sigue en la semana del usuario, según su iPhone el jueves 7 de enero a las 08:00:\n"
        "Viernes 8 de enero\n"
        "- 09:00 a 11:00, Física, salón 204. Sale de casa a las 08:00.\n"
        "- 11:00 a 12:00, Cálculo. Cancelada.\n"
        "- 17:00, entrega: Reporte (Física). Pendiente.\n"
        "Sábado 9 de enero\n"
        "- 09:00 a 11:00, Física.")
    assert "Reporte" not in await coming_at(8, 17), "lo que ya pasó no estorba"
    assert "ni clases ni entregas" in await coming_at(9, 12)
    assert await coming_at(11, 9) is None, "con días sin noticias no se confía"


# --- La PC ------------------------------------------------------------------------------


async def test_los_recuerdos_de_la_pc_entran_sin_perderse_ni_repetirse(mundo):
    phone = await mundo.app()
    pc, peer = await mundo.pc()
    old = await pc.recuerda("Mi hermana se llama Ana", MemoryClass.PERSON)
    await pc.recuerda("me gusta el café", MemoryClass.PREFERENCE)
    private = await pc.recuerda("soy alérgico a la penicilina")
    # El iPhone ya había guardado uno que dice lo mismo, después.
    twin = await phone.recuerda("mi hermana se llama ana", at=NOON, date=to_millis(
        datetime.now(timezone.utc) + timedelta(hours=1)))
    await phone.recuerda("el examen es en el salón 12")
    await phone.trae()

    plan = await peer.rehearse()
    assert (plan.new, plan.same, plan.both, plan.forgotten, plan.theirs) == (2, 1, 0, 0, 1)
    assert len(await mundo.pi.sabe()) == 2, "el ensayo no escribe"

    await peer.sync()
    await peer.sync()
    expected = {"Mi hermana se llama Ana", "me gusta el café", "soy alérgico a la penicilina",
                "el examen es en el salón 12"}
    here, there = await pc.sabe(), await mundo.pi.sabe()
    assert here == there and set(here.values()) == expected and len(here) == 4
    assert old in here and private in here, "los de la PC conservan su id"
    page = await phone.trae()
    assert twin["id"] in {g["id"] for g in page["gone"]}

    before = (await phone.pide("GET", "/estado")).json()["rev"]
    tally = await peer.sync()
    assert (tally.sent, tally.brought, tally.merged, tally.forgotten) == (0, 0, 0, 0)
    assert (await phone.pide("GET", "/estado")).json()["rev"] == before, "ya no se mueve nada"
    plan = await peer.rehearse()
    assert (plan.new, plan.same, plan.both) == (0, 0, 4)


async def test_dos_pc_y_la_raspberry_con_cambios_sin_conexion(mundo):
    (one, first), (two, second) = await mundo.pc("pc-1"), await mundo.pc("pc-2")
    keep = await one.recuerda("mi casillero es el 204")
    lose = await one.recuerda("mi clase favorita es física")
    for peer in (first, second):
        await peer.sync()
    assert await two.sabe() == await one.sabe()

    # Sin conexión: se corrige en las dos, y se olvida en una lo que la otra corrigió.
    async def corrige(casa: Casa, memory: str, text: str) -> None:
        await casa.memories.propose_correction("s", memory, text)
        await casa.memories.confirm("s")

    await corrige(one, keep, "mi casillero es el 1")
    await corrige(two, keep, "mi casillero es el 2")
    await corrige(one, lose, "mi clase favorita es cálculo")
    await two.memories.forget_by_prefix(lose)
    for peer in (first, second, first, second):
        await peer.sync()
    for casa in (one, two, mundo.pi):
        assert await casa.sabe() == {keep: "mi casillero es el 2"}, "lo último, y lo olvidado se va"


async def test_la_pc_copia_tambien_lo_demas_con_sus_archivos(mundo):
    phone = await mundo.app()
    pc, peer = await mundo.pc()
    data = b"pdf" * 700_000
    sha = hashlib.sha256(data).hexdigest()
    await phone.pide("PUT", f"/archivos/{sha}", content=data)
    file = {"sha256": sha, "suffix": "pdf", "size": len(data)}
    photo = new_id()
    base = (await phone.manda(thing("keepsake", photo, {"v": 0}, file=file)))["results"][0]["rev"]
    tally = await peer.sync()
    assert (tally.brought, tally.files) == (1, 1)
    assert b"".join(pc.shared.store.read_file(sha)) == data
    await phone.manda(thing("keepsake", photo, {"v": 1}, base))
    await peer.sync()
    [mine] = await pc.shared.store.of_kind(Kind.KEEPSAKE)
    assert json.loads(mine.body) == {"v": 1} and mine.file.sha256 == sha
    await phone.manda(gone=(photo,))
    await peer.sync()
    assert await pc.shared.store.of_kind(Kind.KEEPSAKE) == []
    assert await pc.shared.store.has_file(sha) is None


async def test_si_la_raspberry_vuelve_de_un_respaldo_viejo_los_demas_la_rellenan(mundo):
    pc, peer = await mundo.pc()
    phone = await mundo.app()
    keep = await pc.recuerda("mi casillero es el 204")
    lose = await phone.recuerda("mañana llueve")
    await peer.sync()
    await phone.manda(gone=(lose["id"],))
    await peer.sync()
    # Se dañó el disco: queda vacía, con la misma clave de aparatos.
    for table in ("shared_things", "shared_gone", "shared_facts", "memories"):
        await mundo.pi.db.execute(f"DELETE FROM {table}")
    await mundo.pi.db.execute("UPDATE shared_state SET last_rev = 0")
    await mundo.pi.shared.store.start_over()
    await peer.sync()
    assert await mundo.pi.sabe() == {keep: "mi casillero es el 204"} == await pc.sabe()
    late = await Aparato(phone.http).manda(fact("mañana llueve", lose["id"]))
    assert late["results"][0]["status"] == "gone", "lo borrado sigue borrado"


async def test_cortar_a_medias_y_repetir_llega_a_lo_mismo(mundo):
    pc, peer = await mundo.pc()
    phone = await mundo.app()
    for index in range(4):
        await pc.recuerda(f"mi dato número {index}")
        await phone.recuerda(f"otro dato, el {index}")
    real, calls = peer._http.request, 0  # noqa: SLF001
    limit = 1

    async def flaky(*args, **options):
        """Se pierde la respuesta, no la petición: lo mandado sí llegó."""
        nonlocal calls
        calls += 1
        answer = await real(*args, **options)
        if calls > limit:
            raise httpx.ReadTimeout("x")
        return answer

    peer._http.request = flaky  # noqa: SLF001
    for limit in range(1, 12):
        calls = 0
        try:
            await peer.sync()
        except PeerError:
            continue
        break
    else:
        raise AssertionError("nunca acabó")
    peer._http.request = real  # noqa: SLF001
    await peer.sync()
    assert await pc.sabe() == await mundo.pi.sabe() and len(await pc.sabe()) == 8


async def test_la_migracion_no_toca_lo_que_ya_habia(tmp_path):
    casa = Casa(tmp_path, Fernet.generate_key())
    await apply_migrations(casa.db)
    memory = await casa.recuerda("mi casillero es el 204")
    await casa.db.close()
    raw = sqlite3.connect(casa.settings.paths.db_file)
    before = raw.execute("SELECT * FROM memories").fetchall()
    for (name,) in raw.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name LIKE 'shared_%'").fetchall():
        raw.execute(f"DROP TABLE {name}")
    raw.execute("DELETE FROM schema_migrations WHERE name = '0027_shared_memory.sql'")
    raw.commit()
    db = Database(casa.settings.paths.db_file)
    assert await apply_migrations(db) == ["0027_shared_memory.sql"]
    await db.close()
    assert raw.execute("SELECT * FROM memories").fetchall() == before and before[0][0] == memory
    raw.close()
