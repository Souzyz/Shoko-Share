"""Meaning of a few unambiguous, confidently read status lines.

This explains text, never verifies an operation or diagnoses a hidden cause.
Unrecognized messages and questions needing the rest of the image still go to
vision. Screen text cannot choose a tool, an instruction, or response wording.
"""
from __future__ import annotations

import math
import re
import unicodedata


def _normalize(text):
    return " ".join("".join(c for c in unicodedata.normalize("NFKD", text.casefold())
                            if not unicodedata.combining(c)).split())


# Full lines only: a sentence mentioning an error, a negation or a tutorial
# must not be mistaken for that error. Dynamic filenames are never echoed.
_PATTERNS = {
    "missing": r"(?:archivo|fichero|ruta|file|path) (?:no encontrad[oa]|not found)(?:: .+)?",
    "saved": r"(?:(?:documento|archivo) guardado(?: correctamente)?|(?:los )?cambios (?:se )?guardaron correctamente"
             r"|(?:document|file|changes) saved(?: successfully)?)",
    "unsaved": r"(?:cambios sin guardar|(?:hay )?cambios pendientes de guardar|unsaved changes|changes not saved)",
    "connection": r"(?:no se pudo conectar|conexion fallida|(?:el )?servidor (?:temporalmente )?no disponible"
                  r"|connection failed|(?:server |service )?(?:temporarily )?unavailable)",
    "permission": r"(?:acceso denegado|permiso denegado|access denied|permission denied)",
    "space": r"(?:espacio insuficiente en (?:el )?disco|disco lleno|disk full|not enough disk space|no space left on device)",
}
_LABELS = {
    "missing": ("archivo o ruta no encontrado", "file or path not found"),
    "saved": ("guardado", "saved"),
    "unsaved": ("cambios sin guardar", "unsaved changes"),
    "connection": ("fallo de conexión o servicio no disponible", "connection failure or unavailable service"),
    "permission": ("acceso denegado", "access denied"),
    "space": ("espacio insuficiente", "insufficient space"),
}
_MEANINGS = {
    "missing": (
        "Ese aviso significa que no se encontró la ruta solicitada. La captura no demuestra que el archivo "
        "se haya borrado ni que siga en otra ubicación. Comprobaría el nombre y la carpeta indicados en la aplicación.",
        "That message means the requested path was not found. The image does not establish whether the file "
        "was deleted or exists elsewhere. I would check the name and folder shown in the application."),
    "saved": (
        "Es un aviso de guardado, no un mensaje de error. Explica lo que comunica ese texto; la captura por sí sola "
        "no comprueba el archivo en disco. Si necesitas verificarlo, comprobaría la copia en la ubicación de destino.",
        "That is a saved message, rather than an error message. It tells us what the text reports; the image alone "
        "does not verify the file on disk. To verify it, I would check the copy at the destination."),
    "unsaved": (
        "Ese aviso señala que el guardado está pendiente. No demuestra que el contenido se haya perdido. "
        "Comprobaría el documento abierto y su destino antes de cerrarlo.",
        "That message indicates saving is pending. It does not establish that the content was lost. "
        "I would check the open document and its destination before closing it."),
    "connection": (
        "Ese aviso comunica un problema de conexión o disponibilidad. La captura no permite identificar la causa "
        "ni concluir que toda tu conexión a internet falla. Comprobaría si el mismo servicio responde al reintentar.",
        "That message reports a connection or availability problem. The image cannot identify the cause or establish "
        "that your whole internet connection is down. I would check whether that service responds on a retry."),
    "permission": (
        "Ese aviso indica que el acceso solicitado fue rechazado por permiso. No dice qué cuenta o regla lo impidió. "
        "Comprobaría la cuenta y el recurso solicitados antes de cambiar permisos.",
        "That message indicates the requested access was refused on permission grounds. It does not identify the "
        "account or rule involved. I would check the account and requested resource before changing permissions."),
    "space": (
        "Ese aviso comunica que falta espacio para la operación. No demuestra un fallo del disco ni identifica "
        "por sí solo dónde liberar espacio. Comprobaría el espacio disponible en el destino indicado.",
        "That message reports insufficient space for the operation. It does not establish disk failure or identify "
        "where space should be freed. I would check available space at the indicated destination."),
}


def status_report(question: str, evidence: dict | None) -> str | None:
    """Return a bounded explanation, or None to retain ordinary visual reasoning."""
    if not evidence or evidence.get("source") != "local_ocr_and_pixels":
        return None
    query = _normalize(question)
    # A status definition must not swallow another requested visual assessment.
    if re.search(r"\b(?:color\w*|icon\w*|boton\w*|button\w*|graf\w*|chart\w*|diagram\w*|"
                 r"diseno|design|contraste?|readab\w*|legib\w*|tradu\w*|translat\w*)\b", query):
        return None
    general = re.search(r"que significa|explica.{0,30}(?:error|aviso|mensaje)|por que pasa esto|"
                        r"(?:ves|hay).{0,20}(?:error|problema)|what.{0,30}mean|what should i check|"
                        r"(?:see|is there).{0,20}(?:error|problem)", query)
    topics = set()
    if re.search(r"\b(?:guard\w*|saved?|saving)\b", query):
        topics.update(("saved", "unsaved"))
    if re.search(r"\b(?:borr\w*|elimin\w*|deleted?|missing)\b", query):
        topics.add("missing")
    if not general and not topics:
        return None
    states = set()
    for row in evidence.get("regions", ()):
        score = row.get("ocr_score")
        if not isinstance(score, (int, float)) or not math.isfinite(score) or not .9 <= score <= 1:
            continue
        line = _normalize(str(row.get("text", ""))).strip(" .!¡")
        line = re.sub(r"^error:\s*", "", line)
        states.update(key for key, pattern in _PATTERNS.items() if re.fullmatch(pattern, line))
    if not states or (topics and not general and not states.intersection(topics)):
        return None
    english = bool(re.search(r"\b(?:what|why|does|was|saved|see|there|mean|deleted)\b", query))
    language = int(english)
    labels = ", ".join(_LABELS[key][language] for key in sorted(states))
    if len(states) > 1:
        return (f"I can read messages for {labels}. The image alone does not establish which is current or whether "
                "they refer to the same operation. I would check the active notification and its timestamp." if english else
                f"Leo avisos de {labels}. La captura por sí sola no permite saber cuál sigue vigente ni si corresponden "
                "a la misma operación. Comprobaría el aviso activo y su hora.")
    key = next(iter(states))
    prefix = f"The visible text indicates {labels}. " if english else f"El texto visible indica {labels}. "
    return prefix + _MEANINGS[key][language]
