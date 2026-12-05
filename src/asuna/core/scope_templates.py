"""Plantillas locales seguras del ScopeGuard (textos exactos del usuario).

Viven fuera del modelo: ningún LLM las genera ni las modifica. Son breves,
naturales, se dirigen al usuario y no fingen personalidad humana. El único
contenido variable es: el asunto sanitizado de un recordatorio (ya acotado
por el guard) y el nombre de servicio, que procede EXCLUSIVAMENTE de la
lista interna `SERVICE_DISPLAY` — jamás texto arbitrario del usuario.
"""

from __future__ import annotations

from asuna.core.scope_guard import ScopeDecision, ScopeGuardError

# Textos aprobados verbatim por el usuario (2026-07-20).
TEMPLATES: dict[str, str] = {
    "work_deliverable": (
        "Eso corresponde a una IA de trabajo, el usuario. Yo no genero código ni "
        "entregables, pero sí puedo ayudarte a organizar el objetivo, "
        "reunir el contexto y preparar el siguiente paso."
    ),
    "unavailable_access": (
        "Todavía no tengo acceso a {servicio}, el usuario, así que no puedo "
        "consultar ni confirmar esa información. Cuando esa integración "
        "exista, el resultado vendrá de una herramienta del núcleo, no de "
        "una suposición."
    ),
    "reminder": (
        "Entendí que quieres un recordatorio sobre «{asunto}». Todavía no "
        "puedo programar avisos, así que no quedó guardado ni agendado. "
        "Si quieres, puedo ayudarte a copiarlo a tu aplicación de "
        "recordatorios."
    ),
    "reminder_no_subject": (
        "Entendí que quieres crear un recordatorio. Todavía no puedo "
        "programar avisos, así que no quedó guardado ni agendado."
    ),
    "post_guard_code": (
        "La respuesta del modelo intentó generar código o un entregable "
        "que queda fuera de mi función como asistente personal. Puedo "
        "ayudarte a organizar el objetivo o preparar el contexto para una "
        "IA de trabajo."
    ),
    "post_guard_execution": (
        "No voy a afirmar que esa acción ocurrió: el núcleo no recibió "
        "evidencia de una herramienta que la haya ejecutado."
    ),
    "post_guard_personhood": (
        "Esa respuesta no fue adecuada, el usuario. Podemos retomarlo con calma."
    ),
    "guard_failure": (
        "No puedo procesar esa solicitud de forma segura en este momento. "
        "No se realizó ninguna acción."
    ),
}

# Lista interna permitida: clave del guard -> nombre mostrado. Nunca se
# refleja texto del usuario en {servicio}.
SERVICE_DISPLAY: dict[str, str] = {
    "correo": "tu correo",
    "calendario": "tu calendario",
    "whatsapp": "WhatsApp",
    "telegram": "Telegram",
    "telefono": "tu teléfono",
    "mensajes": "tus mensajes",
    "archivos": "tus archivos",
    "aplicaciones": "tus aplicaciones",
    "notion": "Notion",
}


def render_template(key: str, **values: str) -> str:
    """Renderiza una plantilla por clave. Clave desconocida = error de
    configuración interna (jamás transporta contenido del usuario)."""
    template = TEMPLATES.get(key)
    if template is None:
        raise ScopeGuardError(f"Plantilla desconocida del ScopeGuard: {key}")
    return template.format(**values)


def render_decision(decision: ScopeDecision) -> str:
    """Respuesta local segura para una decisión de bloqueo previo."""
    if decision.template_key is None:
        raise ScopeGuardError(
            f"La decisión {decision.rule_id} no tiene plantilla asociada."
        )
    if decision.template_key == "unavailable_access":
        display = SERVICE_DISPLAY.get(decision.service or "")
        if display is None:
            raise ScopeGuardError(
                f"Servicio fuera de la lista interna en {decision.rule_id}."
            )
        return render_template("unavailable_access", servicio=display)
    if decision.template_key == "reminder":
        if not decision.reminder_subject:
            return render_template("reminder_no_subject")
        return render_template(
            "reminder", asunto=decision.reminder_subject
        )
    return render_template(decision.template_key)
