"""Deterministic daily brief from actual plan data, no model-generated events."""
from __future__ import annotations

import re
import unicodedata
from zoneinfo import ZoneInfo

from asuna.routine.models import RoutineDay


def is_daily_brief_request(text: str) -> bool:
    value = unicodedata.normalize("NFKD", text.casefold())
    value = "".join(ch for ch in value if not unicodedata.combining(ch))
    value = re.sub(r"[^a-z0-9\s']", " ", value)
    value = " ".join(value.split())
    value = re.sub(r"^(?:shoko|por favor|please)\s+", "", value)
    return value in {
        "que tengo hoy", "que tengo pendiente hoy", "que tengo que hacer hoy",
        "mis planes de hoy", "mi plan de hoy", "resumen de mi dia", "resumen del dia",
        "itinerario de hoy", "dime mi itinerario de hoy", "que debo estudiar hoy",
        "what's my plan today", "what is my plan today", "what do i have today",
        "what should i study today", "my daily brief", "show my day", "my plans today",
    }


def daily_brief(snapshot: RoutineDay, *, reminder_lines: tuple[str, ...] = (),
                language: str = "en", max_items: int = 10) -> str:
    spanish = language == "es"
    count = max(1, min(max_items, 20))
    pending = [item for item in snapshot.items if item.status == "pending"]
    date = snapshot.day.strftime("%d/%m/%Y")
    if not pending and not snapshot.reminder_total:
        return (f"No tienes tareas, bloques de estudio ni recordatorios pendientes en tu plan local del {date}."
                if spanish else f"Your local plan has no pending tasks, study blocks or reminders for {date}.")
    lines = [(f"Tu plan para el {date}:" if spanish else f"Your plan for {date}:")]
    for item in pending[:count]:
        suffix = ""
        if item.kind == "study":
            start = item.starts_at.astimezone(ZoneInfo(snapshot.timezone))
            suffix = f" — {start:%H:%M}, {item.minutes} min"
            if start.date() < snapshot.day:
                suffix += f" ({'pendiente del' if spanish else 'pending from'} {start:%d/%m})"
        elif item.due_date:
            suffix = f" — {'para el' if spanish else 'due'} {item.due_date:%d/%m}"
        else:
            suffix = " — sin fecha límite" if spanish else " — no due date"
        lines.append(f"• {item.title}{suffix}")
    for reminder in reminder_lines[:max(0, count - len(pending[:count]))]:
        lines.append(f"• {reminder}")
    if snapshot.reminder_total:
        lines.append(f"{snapshot.reminder_total} recordatorio{'s' if snapshot.reminder_total != 1 else ''} en tu lista de hoy." if spanish else
                     f"{snapshot.reminder_total} reminder{'s' if snapshot.reminder_total != 1 else ''} in today's list.")
    if len(pending) + snapshot.reminder_total > count or snapshot.partial:
        lines.append("Puedes revisar el resto en Hoy." if spanish else "You can review the rest in Today.")
    return "\n".join(lines)
