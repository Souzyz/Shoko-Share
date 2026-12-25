"""Buscar en sus apuntes: qué se encuentra, qué no, y qué le llega al modelo."""

from __future__ import annotations

import asyncio
import time
from zoneinfo import ZoneInfo

import pytest

from asuna.config.settings import AsunaSettings
from asuna.shared_memory.composition import nightly
from asuna.shared_memory.models import Kind, to_millis
from asuna.shared_memory.notes import StudyNotes
from test_conversation import persona_dir  # noqa: F401
from test_shared_memory import NOON, mundo, new_id, thing  # noqa: F401
from test_shoko_api import telefono  # noqa: F401

MERIDA = ZoneInfo("America/Merida")
AYER = to_millis(NOON) - 86_400_000

RELLENO = ("Hoy el profe pasó lista y habló del calendario del semestre. Recordó que el reporte se "
           "entrega impreso y que la siguiente semana hay laboratorio. ")


def guardado(kind: str = "document", at: int = AYER, **value) -> dict:
    """Como lo escribe la app: el mensaje entero, con el guardado adentro."""
    thing_id = value.pop("id", None) or new_id()
    return thing("keepsake", thing_id, {"keepsake": {"_0": {
        "id": thing_id, "date": at, "kind": kind, "title": "", "text": "", "proposals": [],
        "status": "ready", "isUnderstood": True, "attempts": 1, **value}}})


def clase(topic: str, course: str, text: str, points: tuple[str, ...] = (), at: int = AYER) -> dict:
    return guardado("voice", at, title="Clase", text=text, course=course, lesson={
        "parts": [], "isOver": True, "topic": topic, "times": [],
        "points": [{"date": at, "text": point} for point in points]})


def tarjetas(title: str, *cards: tuple[str, str], source: dict | None = None) -> dict:
    deck = new_id()
    return thing("deck", deck, {"deck": {"_0": {
        "id": deck, "source": source or {"school": {"_0": "/d2l/a.pdf"}}, "title": title, "course": "Biología",
        "madeAt": AYER, "changedAt": AYER, "rest": [], "isFromMind": True,
        "cards": [{"id": new_id(), "question": q, "answer": a, "decoys": [], "level": 0,
                   "changedAt": AYER} for q, a in cards]}}})


def escuela(*files: tuple[str, str], stamp: int = AYER) -> dict:
    return thing("school", new_id(), {"school": {"stamp": stamp, "_0": {
        "address": "https://escuela.test", "courses": [], "troubled": [], "readAt": stamp, "homework": [{
            "foundAt": AYER, "wasThere": False, "isSeen": True, "post": {
                "id": "1", "courseID": 1, "course": "Química", "kind": "content", "title": "Unidad 3",
                "isSure": True, "details": "Lean el archivo antes del laboratorio de titulación.",
                "files": [{"path": f"/{name}", "name": name, "text": text, "isUnreadable": False,
                           "isLinked": False} for name, text in files], "links": []}}]}}})


NEWTON = clase(
    "Leyes de Newton", "Física",
    RELLENO + "La segunda ley de Newton dice que la fuerza es igual a la masa por la aceleración. " + RELLENO * 6
    + "La fricción estática siempre es mayor que la fricción cinética.",
    points=("Examen parcial: solo entran las tres leyes de Newton",))


@pytest.fixture
async def apuntes(mundo):  # noqa: F811
    phone = await mundo.app()

    async def manda(*things: dict) -> StudyNotes:
        results = (await phone.manda(*things))["results"]
        assert [each["status"] for each in results] == ["ok"] * len(things)
        return StudyNotes(mundo.pi.shared.store, MERIDA)

    manda.phone, manda.store = phone, mundo.pi.shared.store
    return manda


# --- Qué encuentra


async def test_encuentra_el_pedazo_que_contesta_y_dice_de_donde_salio(apuntes):
    notes = await apuntes(NEWTON, escuela(("titulacion.pdf", "La titulación mide la concentración de un ácido.")))
    found = await notes.find("¿Qué dice la segunda ley de Newton?")
    assert "la fuerza es igual a la masa por la aceleración" in found
    assert "Clase que grabó, «Leyes de Newton», de Física, jueves 24 de diciembre" in found
    assert "titulación" not in found


@pytest.mark.parametrize("pregunta, dice", (
    ("¿qué es la friccion cinetica?", "fricción estática"),
    ("¿Qué entra en el examen parcial?", "solo entran las tres leyes"),
    ("explícame las titulaciones de ácidos", "Archivo del maestro, «titulacion.pdf», de Química"),
    ("¿para qué sirve la mitocondria?", "Produce la energía de la célula"),
))
async def test_busca_en_clases_archivos_y_tarjetas_sin_fijarse_en_acentos_ni_plurales(apuntes, pregunta, dice):
    notes = await apuntes(
        NEWTON, escuela(("titulacion.pdf", "La titulación mide la concentración de un ácido.")),
        tarjetas("La célula", ("¿Para qué sirven las mitocondrias?", "Produce la energía de la célula.")))
    assert dice in await notes.find(pregunta)


@pytest.mark.parametrize("pregunta", (
    "¿Cómo estás?", "¿qué tengo mañana?", "cuéntame un chiste", "¿cuál es la capital de Mongolia?",
    "me siento triste", "¿quién ganó el mundial?", "gracias", "¿qué ley de tránsito habla de los cascos de moto?",
))
async def test_lo_que_no_esta_en_sus_apuntes_no_trae_nada(apuntes, pregunta):
    assert await (await apuntes(NEWTON)).find(pregunta) is None


async def test_si_pregunta_por_sus_apuntes_basta_con_parecerse(apuntes):
    notes = await apuntes(NEWTON)
    assert await notes.find("¿cómo se relacionan fricción, calor y desgaste?") is None
    assert "fricción" in await notes.find("¿qué vimos en clase de fricción, calor y desgaste?")


async def test_lo_personal_no_entra(apuntes):
    foto = new_id()
    notes = await apuntes(
        guardado("note", title="Regalo", text="El regalo de cumpleaños es una bufanda morada"),
        guardado("voice", title="Nota de voz", text="La bufanda morada cuesta 300 pesos", course="Física"),
        guardado("photo", id=foto, title="Bufanda", text="Bufanda morada tejida"),
        guardado("document", title="Contrato", text="Contrato de renta con la bufanda morada"))
    assert await notes.find("bufanda morada") is None
    # Si de ahí hizo tarjetas, es que lo estudia.
    await apuntes(tarjetas("Tejidos", ("¿Qué punto es?", "Punto inglés"), source={"keepsake": {"_0": foto}}))
    found = await notes.find("bufanda morada")
    assert "tejida" in found and "renta" not in found


async def test_lo_nuevo_se_encuentra_y_lo_borrado_ya_no(apuntes):
    notes = await apuntes(NEWTON)
    assert await notes.find("¿qué es la entropía?") is None
    nueva = clase("Termodinámica", "Física", "La entropía mide el desorden.")
    await apuntes(nueva)
    assert "desorden" in await notes.find("¿qué es la entropía?")
    await apuntes.phone.manda(gone=(nueva["id"],))
    assert await notes.find("¿qué es la entropía?") is None


async def test_lo_mismo_de_dos_aparatos_sale_una_vez(apuntes):
    archivo = ("titulacion.pdf", "La titulación mide la concentración de un ácido.")
    notes = await apuntes(escuela(archivo), escuela(archivo, stamp=AYER + 5))
    assert (await notes.find("¿qué mide la titulación?")).count("concentración") == 1


async def test_algo_que_no_se_entiende_no_estorba_a_lo_demas(apuntes):
    notes = await apuntes(thing("deck", new_id(), {"deck": {"_0": {"rara": 1}}}),
                          thing("school", new_id(), {"school": {"stamp": 1}}), NEWTON)
    assert "aceleración" in await notes.find("¿qué dice la segunda ley de Newton?")


async def test_cabe_en_lo_que_se_le_manda_al_modelo(apuntes):
    notes = await apuntes(*(
        clase(f"Entropía {n}", "Física", f"La entropía número {n} crece. " * 200) for n in range(12)))
    found = await notes.find("¿qué es la entropía?")
    assert 1000 < len(found) <= 2600


async def test_al_prender_se_leen_antes_de_la_primera_pregunta(apuntes, mundo, monkeypatch):  # noqa: F811
    await apuntes(NEWTON)
    shared = mundo.pi.shared
    chores = asyncio.create_task(nightly(shared, AsunaSettings(_env_file=None, llm={"provider": "fake"}), b""))
    try:
        async with asyncio.timeout(5):
            while not shared.notes._known:
                await asyncio.sleep(0.01)
        monkeypatch.setattr(shared.store, "open", lambda row: pytest.fail("lo volvió a leer"))
        assert "la fuerza es igual a la masa" in await shared.notes.find("¿Qué dice la segunda ley de Newton?")
    finally:
        chores.cancel()
        await asyncio.gather(chores, return_exceptions=True)


async def test_con_un_semestre_entero_contesta_rapido(apuntes):
    """240 clases de hora y media: lo caro es leerlas la primera vez."""
    texto = " ".join(f"tema{n % 97} palabra{n % 1999} explicación{n % 53}." for n in range(1700))
    for start in range(0, 240, 20):
        notes = await apuntes(*(clase(f"Tema {n}", "Física", f"{texto} dato{n}secreto") for n in range(start, start + 20)))
    start = time.perf_counter()
    assert "dato7secreto" in await notes.find("dato7secreto")
    first, start = time.perf_counter() - start, time.perf_counter()
    assert "dato9secreto" in await notes.find("dato9secreto")
    print(f"primera {first:.2f} s, después {time.perf_counter() - start:.3f} s, {len(notes._pieces)} pedazos")
    assert time.perf_counter() - start < 1


# --- Qué le llega al modelo


async def test_al_modelo_le_llegan_solo_si_vienen_al_caso(telefono):  # noqa: F811
    async with telefono() as t:
        asked: list[str] = []

        async def notes(question: str) -> str | None:
            asked.append(question)
            return "De los apuntes: la fuerza es masa por aceleración." if "Newton" in question else None

        t.door.notes = notes
        await t.dice("¿Qué dice la segunda ley de Newton?")
        await t.dice("¿y por qué?")
        await t.dice("¿Qué es un átomo?")
        sent = t.provider.captured_requests
        assert [any("masa por aceleración" in m.content for m in r.messages) for r in sent] == [True, True, False]
        # La regla va siempre: si cambiara, el proveedor perdería lo que ya tiene en caché.
        assert all("SUS APUNTES" in r.system for r in sent)
        assert asked == ["¿Qué dice la segunda ley de Newton?",
                         "¿Qué dice la segunda ley de Newton? ¿y por qué?", "¿Qué es un átomo?"]


async def test_con_alguien_mas_no_se_buscan(telefono):  # noqa: F811
    async with telefono() as t:
        async def notes(question: str) -> str | None:
            raise AssertionError("no debía buscar")

        t.door.notes = notes
        await t.dice("¿Qué dice la segunda ley de Newton?", spoken=True, company=True)
        assert "SUS APUNTES" not in t.provider.captured_requests[-1].system


async def test_si_la_busqueda_falla_se_contesta_igual(telefono):  # noqa: F811
    async with telefono("Es masa por aceleración.") as t:
        async def notes(question: str) -> str | None:
            raise RuntimeError("se rompió")

        t.door.notes = notes
        assert (await t.dice("¿Qué dice la segunda ley de Newton?"))["text"] == "Es masa por aceleración."


async def test_se_comparten_los_examenes_que_apunta_la_mac(apuntes):
    await apuntes(thing("exams", "-", {"exams": {"_0": {"at": AYER, "value": []}}}))
    assert len(await apuntes.store.of_kind(Kind.EXAMS)) == 1
