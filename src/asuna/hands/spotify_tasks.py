"""Órdenes explícitas del chat para el adaptador acotado de Spotify."""
from __future__ import annotations

import re

from asuna.hands.models import ActionRequest, StepStatus, TaskIntent, TaskSpec


def parse_spotify(body: str, original: str) -> TaskSpec | None:
    from asuna.hands.intent import normalize, _PREFIX_ORIGINAL
    raw = _PREFIX_ORIGINAL.sub("", original.strip(), count=1).strip(" ¿?!.")
    raw = re.sub(r"(?:[,\s]+(?:por favor|please|for me))+$", "", raw, flags=re.I)
    body = normalize(raw)
    p = {"app": "spotify"}
    if re.fullmatch(r"(?:pausa|pausar|deten|detener|pause|stop)\s+(?:la\s+musica\s+(?:de|en)\s+)?spotify", body):
        p["operation"] = "pause"
    elif re.fullmatch(r"(?:reanuda|continua|reproduce|resume|play)\s+(?:(?:la\s+)?musica\s+(?:de|en)\s+)?spotify", body):
        p["operation"] = "play"
    elif re.fullmatch(r"(?:que\s+(?:suena|esta\s+sonando|se\s+reproduce)|what(?:'s|\s+is)\s+playing)\s+(?:en|on)\s+spotify", body):
        p["operation"] = "status"
    else:
        match = re.fullmatch(r"(?:busca|buscar|search(?:\s+for)?|reproduce|reproducir|pon|play)\s+"
                             r"(.+?)\s+(?:en|on|in)\s+spotify", raw, re.I)
        if not match:
            return None
        query = match[1].strip(" «»\"“”")
        if not 1 <= len(query) <= 240 or "\n" in query:
            return None
        p.update(operation="search" if normalize(raw).startswith(("busca", "search")) else "search_play",
                 query=query)
    return TaskSpec(goal=original.strip()[:2000], intents=(TaskIntent.SPOTIFY,), params=(p,))


async def spotify_task(r, p: dict, claims: list) -> bool:
    from asuna.hands.recipes import open_app
    label = await open_app(r, "spotify", claims)
    if label is None:
        return False
    operation = p.get("operation")
    if operation in ("search", "search_play"):
        search = await r.act(ActionRequest(tool="spotify.search", params={"window": label, "query": p["query"]},
                                           decided_by="recipe"), describe="Buscando en Spotify")
        ok = search.status is StepStatus.VERIFIED
        results = (search.observation or {}).get("results", [])
        if not ok:
            claims.append(("Comprobar la búsqueda en Spotify", False))
            return False
        if operation == "search":
            lines = [f"{i}. {t['title']} — {t['artist']}" for i, t in enumerate(results, 1)]
            claims.append((f"Busqué «{p['query']}» en Spotify. " + ("Resultados:\n" + "\n".join(lines)
                          if lines else "No aparecieron canciones."), True))
            return True
        if not results:
            claims.append(("Encontrar una canción para reproducir en Spotify", False))
            return False
    tool = "spotify.pause" if operation == "pause" else "spotify.status" if operation == "status" else "spotify.play"
    params = {"window": label}
    if operation == "search_play":
        params["result"] = 1
    out = await r.act(ActionRequest(tool=tool, params=params, decided_by="recipe"),
                      describe="Comprobando Spotify" if operation == "status" else "Comprobando la reproducción")
    ok = out.status in (StepStatus.OBSERVED, StepStatus.VERIFIED)
    claims.append((out.summary if ok else "Comprobar el estado solicitado de Spotify", ok))
    return ok
