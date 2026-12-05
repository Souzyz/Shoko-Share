"""DTOs de Manos para la interfaz. Inmutables y con `repr` sin contenido."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict

HandsState = Literal["proposed", "working", "paused", "needs_intervention", "completed",
                     "failed", "uncertain", "stopped", "rejected", "expired"]
StepState = Literal["planned", "running", "verified", "observed", "failed", "uncertain",
                    "blocked", "skipped"]

# Texto visible por estado (interfaz en español; la forma no depende del color).
ESTADO_VISIBLE: dict[str, str] = {
    "proposed": "Propuesta: espera tu «sí»",
    "working": "Trabajando",
    "paused": "Pausada",
    "needs_intervention": "Necesita tu intervención",
    "completed": "Completada",
    "failed": "Fallida",
    "uncertain": "Resultado incierto",
    "stopped": "Detenida",
    "rejected": "No autorizada",
    "expired": "Propuesta caducada",
}
PASO_VISIBLE: dict[str, str] = {
    "planned": "Planeado", "running": "En curso", "verified": "Comprobado",
    "observed": "Observado", "failed": "Falló", "uncertain": "Incierto",
    "blocked": "No permitido", "skipped": "Omitido",
}


class HandsStepDTO(BaseModel):
    model_config = ConfigDict(frozen=True)
    seq: int
    herramienta: str
    estado: StepState
    resumen: str = ""
    decidido_por: str = "recipe"
    diff: str = ""  # cambios de código (solo lectura; canal tipado, no chat)

    def __repr__(self) -> str:
        return f"HandsStepDTO({self.seq}, {self.estado})"


class HandsTaskDTO(BaseModel):
    model_config = ConfigDict(frozen=True)
    tarea_id: str
    estado: HandsState
    titulo: str = ""
    objetivo: str = ""
    plan: tuple[str, ...] = ()
    carpetas: tuple[str, ...] = ()
    rutas: tuple[str, ...] = ()
    inicio: str = ""
    fin: str = ""
    caduca: str = ""
    puede_deshacer: bool = False
    actual: str = ""
    referencia: str = ""
    referencia_hora: str = ""
    motivo: str = ""
    pasos_total: int = 0
    comprobados: int = 0
    inciertos: int = 0
    fallidos: int = 0
    informe: str = ""
    pregunta: str = ""
    tipo_pregunta: Literal["permission", "help", "dialog", ""] = ""
    respuesta_texto: bool = False
    respuesta_manual: bool = False
    # Identidad de la pregunta mostrada: el botón responde ESA pregunta.
    pregunta_id: str = ""
    sesion: str | None = None
    escritorio: bool = False
    servicios: tuple[str, ...] = ()
    pasos: tuple[HandsStepDTO, ...] = ()

    @property
    def activa(self) -> bool:
        return self.estado in ("working", "paused", "needs_intervention")

    @property
    def estado_visible(self) -> str:
        return ESTADO_VISIBLE.get(self.estado, self.estado)

    def __repr__(self) -> str:
        return f"HandsTaskDTO({self.tarea_id[:8]}, {self.estado})"

    def __str__(self) -> str:
        return self.__repr__()


def dto_from_snapshot(snap) -> HandsTaskDTO:
    """`TaskSnapshot` del núcleo → DTO de presentación."""
    esc = snap.escalation
    services = tuple(
        f"{s.get('label') or 'servidor'}" + (f" · puerto {s['port']}" if s.get("port") else "")
        for s in snap.services)
    steps = tuple(HandsStepDTO(seq=s.seq, herramienta=s.tool, estado=s.status.value,
                               resumen=s.summary, decidido_por=s.decided_by,
                               diff=str((s.detail or {}).get("diff", ""))[:20000])
                  for s in snap.steps)
    return HandsTaskDTO(
        tarea_id=snap.task_id, estado=snap.state.value, titulo=snap.title, actual=snap.current,
        referencia=snap.observed_target,
        referencia_hora=snap.observed_at.astimezone().strftime("%H:%M:%S") if snap.observed_at else "",
        objetivo=snap.goal, plan=snap.plan, carpetas=snap.workspaces, rutas=snap.routes,
        inicio=snap.started_at.isoformat() if snap.started_at else "",
        fin=snap.finished_at.isoformat() if snap.finished_at else "",
        caduca=snap.expires_at.isoformat() if snap.expires_at else "",
        puede_deshacer=any(s.reversal and s.status.value == "verified" for s in snap.steps),
        motivo=snap.reason, pasos_total=snap.step_count, comprobados=snap.verified_count,
        inciertos=snap.uncertain_count, fallidos=snap.failed_count, informe=snap.report,
        pregunta=esc.question if esc is not None else "",
        tipo_pregunta=esc.kind if esc is not None else "",
        respuesta_texto=esc.text_response if esc is not None else False,
        respuesta_manual=esc.manual_only if esc is not None else False,
        pregunta_id=esc.escalation_id if esc is not None else "", sesion=snap.session_id,
        escritorio=snap.desktop, servicios=services, pasos=steps)
