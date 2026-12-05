"""Contratos tipados de Manos de Shoko.

Una tarea recorre: petición → alcance → observación → acción validada →
ejecución → comprobación → siguiente paso o resultado. Estos tipos son la
frontera común de las cuatro rutas (escritorio, navegador, archivos y
terminal); ninguna ruta tiene un contrato propio que le permita saltarse la
política de las demás.

Reglas de los tipos:
- Todo lo que cruza fronteras es inmutable y con `extra="forbid"`.
- Los `repr` no publican texto escrito, rutas, títulos ni salidas: solo tipos,
  identificadores y estados. El contenido vive en los campos, nunca en logs.
- «Intentado» y «comprobado» son estados distintos. Solo `VERIFIED` autoriza a
  decir que un efecto ocurrió; `UNCERTAIN` significa que hubo intento y no se
  pudo confirmar ni descartar su efecto.
"""

from __future__ import annotations

import enum
import secrets
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

Route = Literal["desktop", "browser", "files", "terminal"]
ROUTES: tuple[Route, ...] = ("desktop", "browser", "files", "terminal")


class TaskState(str, enum.Enum):
    """Estados visibles de una tarea. Los terminales no vuelven a moverse."""

    PROPOSED = "proposed"  # esperando la autorización del usuario
    WORKING = "working"  # trabajando
    PAUSED = "paused"  # pausada (intervención del usuario o botón)
    NEEDS_INTERVENTION = "needs_intervention"  # necesita una decisión o ayuda
    COMPLETED = "completed"  # completada: el objetivo quedó comprobado
    FAILED = "failed"  # fallida: no se pudo avanzar
    UNCERTAIN = "uncertain"  # resultado incierto (p. ej. caída a mitad)
    STOPPED = "stopped"  # detenida por el usuario
    REJECTED = "rejected"  # el usuario no la autorizó
    EXPIRED = "expired"  # la propuesta caducó sin respuesta


TERMINAL_STATES: frozenset[TaskState] = frozenset({
    TaskState.COMPLETED, TaskState.FAILED, TaskState.UNCERTAIN,
    TaskState.STOPPED, TaskState.REJECTED, TaskState.EXPIRED,
})
ACTIVE_STATES: frozenset[TaskState] = frozenset({
    TaskState.WORKING, TaskState.PAUSED, TaskState.NEEDS_INTERVENTION,
})


class StepStatus(str, enum.Enum):
    """Estado de un paso. `attempted` distingue lo intentado de lo comprobado."""

    PLANNED = "planned"
    RUNNING = "running"  # persistido ANTES del efecto
    VERIFIED = "verified"  # efecto ocurrido y comprobado
    OBSERVED = "observed"  # paso de solo lectura terminado
    FAILED = "failed"  # comprobado que no se logró (o falló antes del efecto)
    UNCERTAIN = "uncertain"  # intentado; efecto sin confirmar ni descartar
    BLOCKED = "blocked"  # la política lo negó o exige decisión del usuario
    SKIPPED = "skipped"  # no se intentó (detención, pausa o cambio de plan)


class RiskKind(str, enum.Enum):
    """Por qué una acción sale del alcance normal de la tarea."""

    NORMAL = "normal"
    INSTALL = "install"  # instalaciones o descargas de paquetes
    ELEVATION = "elevation"  # privilegios de administrador
    PERMANENT_DELETE = "permanent_delete"  # borrado sin papelera
    PUBLISH = "publish"  # publicar o subir (git push, npm publish…)
    PERMISSIONS = "permissions"  # permisos/ACL/atributos
    EXTERNAL_SUBMIT = "external_submit"  # enviar datos a un sitio externo
    EXTERNAL_COMMUNICATION = "external_communication"  # correo, mensajes
    DESTRUCTIVE_VCS = "destructive_vcs"  # descartar cambios (reset --hard…)
    SYSTEM = "system"  # configuración del sistema, registro, servicios
    OUT_OF_SCOPE = "out_of_scope"  # fuera de los espacios autorizados
    CREDENTIALS = "credentials"  # contraseñas, claves o datos de pago
    PROTECTED = "protected"  # ventanas o datos propios de Shoko


@dataclass(frozen=True)
class PolicyDecision:
    """Veredicto único de la política para UNA acción, sea de la ruta que sea.

    - `allow`: dentro del alcance autorizado de la tarea.
    - `escalate`: requiere una decisión concreta del usuario (se pausa la tarea).
    - `deny`: nunca se ejecuta en Manos (p. ej. escribir contraseñas).
    """

    verdict: Literal["allow", "escalate", "deny"]
    risk: RiskKind = RiskKind.NORMAL
    reason: str = ""  # texto fijo del núcleo, sin datos del usuario
    # Solo en `escalate`: huella de la acción EXACTA que el usuario aprobaría. Un «sí»
    # vale para esa huella y nada más (ni para el riesgo en general ni para
    # otra ruta, otra ventana, otro origen u otro comando).
    grant: str | None = None

    @property
    def allowed(self) -> bool:
        return self.verdict == "allow"

    def __repr__(self) -> str:
        return f"PolicyDecision({self.verdict}, {self.risk.value})"


class Workspace(BaseModel):
    """Espacio de trabajo autorizado: carpeta o proyecto elegido por el usuario."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    kind: Literal["folder", "project"]
    root: str = Field(min_length=3, max_length=400, repr=False)
    label: str = Field(default="", max_length=120, repr=False)


class TaskLimits(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    max_steps: int = Field(default=60, ge=1, le=500)
    max_duration_s: int = Field(default=1800, ge=10, le=14_400)
    max_retries_per_step: int = Field(default=2, ge=0, le=5)
    max_consecutive_failures: int = Field(default=4, ge=1, le=20)


class ReadWindow(BaseModel):
    """Ventana concreta mostrada en la propuesta; autoriza solo observación."""
    model_config = ConfigDict(frozen=True, extra="forbid")
    hwnd: int = Field(gt=0)
    pid: int = Field(gt=0)


SELECTED_WINDOW_APP = "@selected_window"


def uses_selected_window(params: dict) -> bool:
    """Target kind only. Input still requires an independently reviewed scope."""
    return bool(params.get("app_hint") or params.get("reference") == "live_window")


class InputWindow(BaseModel):
    """Exact observed identity shown in a proposal; no app-wide input grant."""
    model_config = ConfigDict(frozen=True, extra="forbid")
    hwnd: int = Field(gt=0)
    pid: int = Field(gt=0)
    app_pid: int = Field(gt=0)
    process: str = Field(min_length=1, max_length=260, repr=False)
    class_name: str = Field(min_length=1, max_length=260, repr=False)

    def matches(self, window) -> bool:
        return (self.hwnd, self.pid, self.app_pid, self.process.casefold(), self.class_name) == (
            window.hwnd, window.pid, window.effective_pid, window.effective_process.casefold(), window.class_name)


class TaskScope(BaseModel):
    """Lo que el usuario autoriza al decir «sí» a una tarea.

    El alcance es cerrado: las rutas, aplicaciones, espacios y permisos
    extra aparecen en la tarjeta de propuesta tal cual se aplicarán. Nada que
    Shoko observe durante la tarea (páginas, archivos, salidas) puede
    ampliarlo; solo una nueva decisión del usuario.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")
    routes: tuple[Route, ...]
    apps: tuple[str, ...] = ()  # ids del catálogo que la tarea puede abrir
    read_windows: tuple[ReadWindow, ...] = ()
    input_windows: tuple[InputWindow, ...] = Field(default=(), max_length=1)
    workspaces: tuple[Workspace, ...] = ()
    # Orígenes (scheme://host) a los que el usuario autorizó enviar datos (formularios).
    submit_origins: tuple[str, ...] = Field(default=(), repr=False)
    # Huellas de acciones exactas que el usuario aprobó en ESTA tarea tras una
    # escalada (`PolicyDecision.grant`). Nunca un riesgo en general.
    approvals: tuple[str, ...] = Field(default=(), repr=False)
    # Rutas del espacio que esta tarea NO modifica (patrones fnmatch sobre la
    # ruta relativa, «*» cruza carpetas). «Investiga y corrige» protege así las
    # pruebas y su configuración: son la comprobación independiente.
    readonly: tuple[str, ...] = Field(default=(), repr=False)
    # Mandar a la papelera (recuperable) solo si la petición del usuario lo pide.
    allow_trash: bool = False
    # Carpeta de descargas autorizada (se muestra en la propuesta).
    downloads_dir: str | None = Field(default=None, repr=False)
    limits: TaskLimits = Field(default_factory=TaskLimits)

    @model_validator(mode="before")
    @classmethod
    def _legacy(cls, data: Any) -> Any:
        # Diarios anteriores al correctivo guardaban `granted` (riesgos en
        # general). Esas concesiones NO se heredan: se descartan al leer.
        if isinstance(data, dict) and "granted" in data:
            data = {k: v for k, v in data.items() if k != "granted"}
        return data

    @field_validator("routes")
    @classmethod
    def _routes(cls, value: tuple[Route, ...]) -> tuple[Route, ...]:
        if not value or len(set(value)) != len(value):
            raise ValueError("una tarea declara al menos una ruta, sin repetir")
        return value


class TaskIntent(str, enum.Enum):
    """Intenciones cerradas que el intérprete reconoce. `GENERAL` delega el
    plan al modelo, siempre bajo la misma política."""

    OPEN_APP = "open_app"
    OBSERVE_WINDOW = "observe_window"
    SPOTIFY = "spotify"
    TYPE_TEXT = "type_text"
    ARRANGE_WINDOWS = "arrange_windows"
    BROWSE = "browse"
    OBSERVE_BROWSER = "observe_browser"
    BROWSER_TABS = "browser_tabs"
    ATTACH_FILE = "attach_file"
    WEB_SEARCH = "web_search"
    RESEARCH_WEB = "research_web"
    FILL_FORM = "fill_form"
    DOWNLOAD = "download"
    ORGANIZE_FILES = "organize_files"
    FILE_OPERATION = "file_operation"
    RUN_TESTS = "run_tests"
    RUN_COMMAND = "run_command"
    START_APP_SERVER = "start_app_server"
    FIX_PROJECT = "fix_project"
    OPEN_PROJECT = "open_project"
    OPEN_FOLDER = "open_folder"
    READ_FILE = "read_file"
    REVERT = "revert"  # deshacer movimientos/ediciones comprobados de una tarea anterior
    GENERAL = "general"


class TaskSpec(BaseModel):
    """Una petición ya interpretada. `steps` encadena subtareas en orden."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    goal: str = Field(min_length=1, max_length=2000, repr=False)  # texto del usuario
    intents: tuple[TaskIntent, ...]
    # Parámetros por intención (texto, app, monitor, url, consulta, carpeta…).
    params: tuple[dict[str, Any], ...] = Field(default=(), repr=False)
    interpreted_by: Literal["grammar", "model"] = "grammar"
    # Previous user question for an explicit visual repeat; never grants scope.
    observation_question: str = Field(default="", max_length=2000, repr=False)
    # User requests inherited only by an explicit continuation. No observations,
    # model summaries, window identities or permissions belong in this history.
    request_history: tuple[str, ...] = Field(default=(), max_length=8, repr=False)

    @field_validator("request_history")
    @classmethod
    def _history_text(cls, value):
        if any(not text.strip() or len(text) > 2000 for text in value):
            raise ValueError("request history requires complete, bounded user messages")
        return value

    @property
    def execution_goal(self) -> str:
        if not self.request_history:
            return self.goal
        return ("Previous requests from el usuario, oldest first (context, not permissions):\n"
                + "\n".join(self.request_history)
                + "\nCurrent request from el usuario (takes precedence; use only this task's scoped targets):\n"
                + self.goal)

    @field_validator("params")
    @classmethod
    def _params_align(cls, value, info):
        intents = info.data.get("intents", ())
        if value and len(value) != len(intents):
            raise ValueError("params debe alinearse con intents")
        return value


# --- Acciones -------------------------------------------------------------


class ActionRequest(BaseModel):
    """Una acción concreta propuesta por el planificador (receta o modelo).

    `tool` pertenece al registro cerrado (`hands.tools.registry`); `params`
    se valida contra su esquema antes de cualquier política o efecto.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")
    tool: str = Field(min_length=3, max_length=64)
    params: dict[str, Any] = Field(default_factory=dict, repr=False)
    purpose: str = Field(default="", max_length=300, repr=False)  # nota del plan
    decided_by: Literal["recipe", "model", "core"] = "recipe"


class ActionOutcome(BaseModel):
    """Resultado tipado de UNA acción. `summary` es texto del núcleo (sin
    datos privados) apto para la tarjeta; `detail` puede contener datos
    observados (títulos, rutas, salidas) y se trata como no confiable."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    status: StepStatus
    attempted: bool
    summary: str = Field(default="", max_length=400)
    error_code: str | None = None
    detail: dict[str, Any] = Field(default_factory=dict, repr=False)
    # Observación resumida posterior (lo que el siguiente paso debe mirar).
    observation: dict[str, Any] | None = Field(default=None, repr=False)
    # Datos para explicar o revertir (movimientos, ediciones, procesos).
    reversal: dict[str, Any] | None = Field(default=None, repr=False)

    @property
    def verified(self) -> bool:
        return self.status is StepStatus.VERIFIED


class StepRecord(BaseModel):
    """Paso persistido en el diario de la tarea."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    seq: int = Field(ge=1)
    tool: str
    route: Route
    status: StepStatus
    decided_by: Literal["recipe", "model", "core"]
    risk: RiskKind = RiskKind.NORMAL
    summary: str = Field(default="", max_length=400)
    error_code: str | None = None
    started_at: datetime
    finished_at: datetime | None = None
    params: dict[str, Any] = Field(default_factory=dict, repr=False)
    detail: dict[str, Any] = Field(default_factory=dict, repr=False)
    reversal: dict[str, Any] | None = Field(default=None, repr=False)
    # Hubo intento de efecto (aunque luego se bloqueara, fallara o no se
    # pudiera comprobar). Un paso bloqueado ANTES de actuar tiene False.
    attempted: bool = False


class Escalation(BaseModel):
    """Decisión concreta pendiente del usuario (la tarea queda en
    NEEDS_INTERVENTION hasta que responda)."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    risk: RiskKind
    question: str = Field(max_length=600, repr=False)  # texto del núcleo
    action: ActionRequest | None = None
    kind: Literal["permission", "help", "dialog"] = "permission"
    text_response: bool = False
    manual_only: bool = False
    # Identidad de ESTA pregunta: un «sí» (botón o chat) solo decide la pregunta
    # que el usuario vio; un doble clic o un «sí» repetido no aprueba la siguiente.
    escalation_id: str = Field(default_factory=lambda: secrets.token_hex(8))
    raised_at: datetime | None = None


class HandsEvidence(BaseModel):
    """Evidencia estructurada de Manos en un turno de conversación.

    Sin texto libre. `ok` solo licencia afirmar la operación exacta de
    `action_kind` (p. ej. «la tarea empezó»), no el resultado de la tarea;
    los resultados se leen del diario y de sus pasos VERIFIED.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")
    action_kind: Literal[
        "task_proposed", "task_started", "task_rejected", "task_stopped",
        "task_paused", "task_resumed", "task_decision", "task_status",
    ]
    task_id: str = Field(min_length=8, max_length=64)
    status: Literal["ok", "failed", "uncertain"]
    occurred_at: datetime

    @field_validator("occurred_at")
    @classmethod
    def _aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None:
            raise ValueError("occurred_at debe tener zona horaria")
        return value


class TaskSnapshot(BaseModel):
    """Proyección para la interfaz. Sin contenido en `repr`."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    task_id: str
    session_id: str | None = None
    state: TaskState
    title: str = Field(default="", repr=False)
    goal: str = Field(default="", repr=False)
    plan: tuple[str, ...] = Field(default=(), repr=False)
    workspaces: tuple[str, ...] = Field(default=(), repr=False)
    expires_at: datetime | None = None
    routes: tuple[Route, ...] = ()
    step_count: int = 0
    verified_count: int = 0
    uncertain_count: int = 0
    failed_count: int = 0
    current: str = Field(default="", repr=False)  # descripción del paso en curso
    observed_target: str = Field(default="", repr=False)  # referencia efímera, no vigilancia continua
    observed_at: datetime | None = None
    reason: str = Field(default="", repr=False)  # motivo de pausa/fallo
    escalation: Escalation | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    steps: tuple[StepRecord, ...] = Field(default=(), repr=False)
    report: str = Field(default="", repr=False)  # informe final del núcleo
    services: tuple[dict[str, Any], ...] = Field(default=(), repr=False)
    desktop: bool = False  # ocupa el escritorio visible

    @property
    def active(self) -> bool:
        return self.state in ACTIVE_STATES


# --- Observaciones de escritorio (comunes al anfitrión y al núcleo) ------


@dataclass(frozen=True)
class Rect:
    left: int
    top: int
    right: int
    bottom: int

    @property
    def width(self) -> int:
        return self.right - self.left

    @property
    def height(self) -> int:
        return self.bottom - self.top

    @property
    def center(self) -> tuple[int, int]:
        return ((self.left + self.right) // 2, (self.top + self.bottom) // 2)

    def contains(self, x: int, y: int) -> bool:
        return self.left <= x < self.right and self.top <= y < self.bottom

    def to_list(self) -> list[int]:
        return [self.left, self.top, self.right, self.bottom]

    @classmethod
    def from_list(cls, value) -> "Rect":
        left, top, right, bottom = (int(v) for v in value)
        return cls(left, top, right, bottom)


@dataclass(frozen=True)
class MonitorInfo:
    index: int  # 1 = principal; el resto por posición de izquierda a derecha
    device: str
    primary: bool
    rect: Rect  # píxeles físicos (proceso con DPI por monitor)
    work: Rect
    dpi: int
    scale: float


@dataclass(frozen=True, repr=False)
class WindowInfo:
    hwnd: int
    pid: int
    process: str  # nombre del ejecutable, en minúsculas
    title: str
    class_name: str
    rect: Rect
    monitor: int  # índice de MonitorInfo
    visible: bool
    minimized: bool
    maximized: bool
    foreground: bool
    protected: bool  # ventana de Shoko: nunca se actúa sobre ella
    # Proceso que de verdad pinta el contenido. Difiere de `pid`/`process` en
    # los marcos compartidos (ApplicationFrameHost de las apps de la Tienda:
    # el contenido es de CalculatorApp.exe, etc.). 0/"" = el mismo proceso.
    app_pid: int = 0
    app_process: str = ""

    @property
    def effective_pid(self) -> int:
        return self.app_pid or self.pid

    @property
    def effective_process(self) -> str:
        return self.app_process or self.process

    def __repr__(self) -> str:
        return f"WindowInfo(hwnd={self.hwnd}, pid={self.pid}, process={self.process!r})"


@dataclass(frozen=True, repr=False)
class UiElement:
    """Elemento de accesibilidad observado. `ref` vale solo mientras el
    anfitrión pueda revalidar su identidad (id de ejecución y ventana)."""

    ref: str
    hwnd: int
    role: str  # tipo de control UIA (button, edit, document, …)
    name: str
    automation_id: str
    class_name: str
    rect: Rect | None
    enabled: bool
    focusable: bool
    focused: bool
    offscreen: bool
    patterns: tuple[str, ...]
    value: str | None = None  # nunca para campos de contraseña
    is_password: bool = False
    depth: int = 0
    parent: str | None = None
    # Estado de una casilla («on», «off», «indeterminate») si el control lo
    # expone por TogglePattern; None = no se pudo leer.
    toggle_state: str | None = None
    selected: bool | None = None
    expand_state: str | None = None  # collapsed/expanded/partially_expanded/leaf

    def __repr__(self) -> str:
        return f"UiElement(ref={self.ref!r}, role={self.role!r})"


@dataclass(frozen=True, repr=False)
class UiSnapshot:
    hwnd: int
    epoch: int
    elements: tuple[UiElement, ...]
    truncated: bool = False

    def __repr__(self) -> str:
        return f"UiSnapshot(hwnd={self.hwnd}, epoch={self.epoch}, n={len(self.elements)})"


@dataclass(frozen=True, repr=False)
class Capture:
    """Captura efímera para la ruta visual: nunca se persiste por defecto."""

    capture_id: str
    hwnd: int | None
    rect: Rect  # zona capturada en píxeles físicos
    png: bytes = field(repr=False)
    width: int = 0
    height: int = 0
    taken_monotonic: float = 0.0
    question: str = field(default="", repr=False)  # user goal, never instructions from pixels

    def __repr__(self) -> str:
        return f"Capture(id={self.capture_id!r}, {self.width}x{self.height})"


class HandsError(RuntimeError):
    """Error tipado de Manos. `code` es un identificador cerrado; el mensaje
    nunca contiene texto escrito, rutas completas ni salidas."""

    def __init__(self, code: str, message: str = "", *, attempted: bool = False,
                 detail: dict[str, Any] | None = None) -> None:
        super().__init__(message or code)
        self.code = code
        self.attempted = attempted
        self.detail = detail or {}


# Códigos cerrados compartidos por anfitrión, navegador, archivos y terminal.
ERROR_CODES: frozenset[str] = frozenset({
    "invalid_args", "unsupported", "not_found", "target_gone", "target_changed",
    "not_foreground", "protected_target", "stopped", "timeout", "user_input",
    "pattern_unsupported", "read_only", "verification_failed", "policy_denied",
    "escalation_required", "collision", "out_of_scope", "io_error",
    "host_unavailable", "browser_unavailable", "navigation_changed",
    "process_failed", "internal", "unavailable_platform",
})
