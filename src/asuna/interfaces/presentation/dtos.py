"""DTOs seguros para presentación.

Invariante de privacidad: ningún DTO de LISTA/INVENTARIO transporta contenido
sensible descifrado. El único DTO con contenido de un recuerdo es
`MemoryDetailDTO`, producido bajo demanda por el flujo explícito de revelado y
efímero por contrato; su `repr` (y el de las tarjetas de confirmación) oculta
el contenido para que jamás aparezca en logs, excepciones o crash reports.
"""

from __future__ import annotations

import enum
from datetime import date, datetime, time
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class DocumentStatusDTO(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    available: bool = False
    name: str | None = Field(default=None, repr=False)
    pages: int = 0
    unreadable_pages: int = 0
    space_name: str | None = Field(default=None, repr=False)
    document_count: int = 0


from asuna.core.avatar import AvatarGesture
from asuna.core.presence.engine import (
    canonicalizar,
    copy_key_de,
    energia_de,
    expresion_de,
    prosodia_de,
    valencia_de,
)
from asuna.core.presence.models import (
    INTENSIDAD_MAX,
    INTENSIDAD_MIN,
    Expresion,
    PresenceCopyKey,
    PresenceMode,
    PresenceState,
    Prosodia,
)
from asuna.interfaces.presentation.refs import CandidateRef, PendingActionRef
from asuna.interfaces.presentation.results import CommandStatus
from asuna.interfaces.presentation.runtime import (
    AvisosEstado,
    StatusCompleteness,
    VigilanciaEstado,
)


class SessionListItemDTO(BaseModel):
    model_config = ConfigDict(frozen=True)

    session_id: str
    titulo: str  # determinista, derivado del timestamp (nunca del contenido)
    creada_iso: str
    turnos: int
    activa: bool = False


class BudgetDTO(BaseModel):
    """Presupuesto con lenguaje llano + cifras exactas disponibles. `estado`
    AGREGA los límites diario y mensual: una advertencia o bloqueo puede
    provenir de cualquiera; el DTO no transporta el periodo causante y la
    interfaz no debe inventarlo. Repr/str SIN cifras de gasto (jamás en logs,
    excepciones ni crash reports)."""

    model_config = ConfigDict(frozen=True)

    estado: str  # permitido | advertencia | bloqueado (agregado día/mes)
    dia: str
    mes: str
    gastado_dia_mxn: str
    limite_dia_mxn: str
    gastado_mes_mxn: str
    limite_mes_mxn: str

    def __repr__(self) -> str:  # sin cifras
        return f"BudgetDTO(estado={self.estado!r})"

    def __str__(self) -> str:
        return self.__repr__()


class ProviderStatusDTO(BaseModel):
    """Proveedor configurado y su disponibilidad. `proveedor` ∈ {nube, local};
    `disponibilidad` ∈ {disponible, sin_conexion, no_disponible, desconocida}.
    «sin conexión» es un estado de disponibilidad, jamás el nombre del
    proveedor. La interfaz nunca cambia de proveedor por su cuenta.

    SEMÁNTICA HISTÓRICA (C9): la disponibilidad deriva de la ÚLTIMA
    interacción real (`send_chat`), no de una sonda. La interfaz debe
    presentarla siempre como «última señal», jamás en presente."""

    model_config = ConfigDict(frozen=True)

    proveedor: str
    disponibilidad: str


class StatusDTO(BaseModel):
    """Estado global para la superficie Estado (C9). `vigilancia` y `avisos`
    provienen del puerto tipado del lifecycle (la fachada los transporta, no
    los inventa). `runtime_local` está DEPRECADO: sin lectura real y C9 no lo
    muestra; se retirará cuando exista una sonda honesta. Repr/str SIN cifras
    de gasto."""

    model_config = ConfigDict(frozen=True)

    proveedor: ProviderStatusDTO
    presupuesto: BudgetDTO
    cifrado_protegido: bool
    runtime_local: str  # DEPRECADO: solo compatibilidad; C9 no lo renderiza
    respaldo_reciente_iso: str | None = None
    vigilancia: VigilanciaEstado = VigilanciaEstado.DESCONOCIDA
    avisos: AvisosEstado = AvisosEstado.DESCONOCIDOS
    completitud: StatusCompleteness = StatusCompleteness.COMPLETO
    zona_horaria: str = ""
    consultado_iso: str = ""

    def __repr__(self) -> str:  # sin cifras de gasto
        return (
            f"StatusDTO(proveedor={self.proveedor.proveedor!r}, "
            f"disponibilidad={self.proveedor.disponibilidad!r}, "
            f"presupuesto={self.presupuesto.estado!r}, "
            f"vigilancia={self.vigilancia.value!r}, "
            f"avisos={self.avisos.value!r}, "
            f"completitud={self.completitud.value!r})"
        )

    def __str__(self) -> str:
        return self.__repr__()


class ReminderRecurrenceKind(str, enum.Enum):
    """Recurrencia elegida en el formulario (enum PROPIO de presentación; los
    valores coinciden con los del dominio para un mapeo trivial en la fachada)."""

    ONCE = "once"
    DAILY = "daily"
    WEEKLY = "weekly"
    MONTHLY = "monthly"
    INTERVAL = "interval"


class ReminderQuestionKind(str, enum.Enum):
    """Motivo por el que una propuesta aún no es confirmable (enum PROPIO de
    presentación; NO cruza `ProposalQuestion` del dominio a Desktop)."""

    NEEDS_CONTENT = "needs_content"
    NEEDS_DATE = "needs_date"
    NEEDS_TIME = "needs_time"
    NEEDS_MERIDIEM = "needs_meridiem"
    PAST_DATETIME = "past_datetime"
    DST_NONEXISTENT = "dst_nonexistent"
    DST_AMBIGUOUS = "dst_ambiguous"


class ReminderCardDTO(BaseModel):
    """Tarjeta de un recordatorio. `contenido` se muestra en la pantalla privada
    del usuario, pero el repr/str lo OCULTAN (jamás en logs, excepciones o crash
    reports). Sin campo `grupo`: la agrupación la deciden las colecciones del
    board. Las flags reflejan EXACTAMENTE las precondiciones del núcleo."""

    model_config = ConfigDict(frozen=True)

    reminder_id: str
    row_version: int
    contenido: str
    estado: str
    cuando: str  # línea local legible (próxima ocurrencia)
    recurrencia: str
    actualizado: str = ""  # fecha corta de última actualización (para historial)
    next_fire_iso: str | None = None
    puede_completar: bool = False
    puede_posponer: bool = False  # solo recordatorios entregados
    puede_cancelar: bool = False
    puede_editar: bool = False
    atrasado: bool = False
    procesando: bool = False  # claimed: notificación en curso, sin acciones

    def __repr__(self) -> str:  # sin contenido
        return (
            f"ReminderCardDTO(id={self.reminder_id!r}, estado={self.estado!r})"
        )

    def __str__(self) -> str:
        return self.__repr__()


class RemindersBoardDTO(BaseModel):
    """Cuatro colecciones deterministas del tablero de Recordatorios. Repr sin
    contenido (solo conteos)."""

    model_config = ConfigDict(frozen=True)

    pendientes: tuple[ReminderCardDTO, ...] = ()
    hoy: tuple[ReminderCardDTO, ...] = ()
    proximos: tuple[ReminderCardDTO, ...] = ()
    historial: tuple[ReminderCardDTO, ...] = ()
    historial_total: int = 0  # total real de terminados (puede superar 50)

    def __repr__(self) -> str:  # sin contenido
        return (
            f"RemindersBoardDTO(pendientes={len(self.pendientes)}, "
            f"hoy={len(self.hoy)}, proximos={len(self.proximos)}, "
            f"historial={len(self.historial)}/{self.historial_total})"
        )

    def __str__(self) -> str:
        return self.__repr__()


class ReminderPreviewDTO(BaseModel):
    """Vista previa efímera de una creación/edición. Sus líneas pueden incluir el
    contenido exacto; el repr lo OCULTA."""

    model_config = ConfigDict(frozen=True)

    operacion: Literal["crear", "editar"]
    lineas: tuple[str, ...]
    reminder_id: str | None = None
    expected_version: int | None = None

    def __repr__(self) -> str:  # sin líneas (pueden llevar contenido)
        return f"ReminderPreviewDTO(operacion={self.operacion!r})"

    def __str__(self) -> str:
        return self.__repr__()


class ReminderQuestionDTO(BaseModel):
    """Propuesta aún no confirmable: motivo tipado de presentación + texto
    sereno. Sin contenido."""

    model_config = ConfigDict(frozen=True)

    motivo: ReminderQuestionKind
    texto: str


class ReminderEditorContextDTO(BaseModel):
    """Contexto TEMPORAL del editor de recordatorios, SEPARADO del borrador.

    El borrador (`StructuredReminderDraft`) es lo que viaja al núcleo; este
    contexto es solo para que la vista pueda ofrecer ayudas honestas (chips
    rápidos, días pasados, resumen) sin leer JAMÁS `settings` ni el reloj del
    sistema por su cuenta. Lo produce la fachada desde la MISMA fuente de
    reloj y zona horaria que usa el resto de la presentación.

    Contrato operativo de vigencia: `vigente_hasta` es la frontera explícita
    que decide cuándo refrescar y cuándo degradar; `generado_en` por sí solo
    no bastaba. Nadie infiere vigencia consultando otro reloj: el controlador
    reprograma el refresco con `segundos_de_vigencia()`, que es una DURACIÓN.
    """

    model_config = ConfigDict(frozen=True)

    zona_horaria: str
    ahora_local: datetime
    generado_en: datetime
    vigente_hasta: datetime

    def segundos_de_vigencia(self) -> float:
        """Duración de la vigencia (no un instante): con esto el controlador
        agenda el refresco sin necesitar un reloj propio. Nunca negativa."""
        return max(
            (self.vigente_hasta - self.generado_en).total_seconds(), 0.0
        )

    def vigente_en(self, momento: datetime) -> bool:
        """¿El contexto sigue vigente en ese instante? PURA."""
        return momento < self.vigente_hasta


class StructuredReminderDraft(BaseModel):
    """Borrador ESTRUCTURADO producido por el formulario Desktop (enums de
    presentación). La fachada lo traduce al input de dominio. El repr oculta el
    contenido; la zona horaria es fija (settings) y no viaja aquí."""

    model_config = ConfigDict(frozen=True)

    contenido: str
    recurrencia: ReminderRecurrenceKind
    fecha: date | None = None
    hora: time | None = None
    dias_semana: tuple[int, ...] = ()
    dia_mes: int | None = None
    intervalo_min: int | None = None

    def __repr__(self) -> str:  # sin contenido
        return f"StructuredReminderDraft(recurrencia={self.recurrencia.value!r})"

    def __str__(self) -> str:
        return self.__repr__()


class MemoryDisclosureProfile(str, enum.Enum):
    """Perfil de divulgación del inventario de memoria (tipo cerrado, jamás un
    string libre). `AMBIENT` conserva la conducta compartida actual (etiquetas
    everyday+personal); `DESKTOP_SHARED` es la política MÁS discreta de
    Desktop: la pantalla puede quedar visible en una superficie compartida, así
    que solo everyday lleva etiqueta y personal/private/highly_sensitive llegan
    velados y sin contenido (el sobre ni siquiera se abre)."""

    AMBIENT = "ambient"
    DESKTOP_SHARED = "desktop_shared"


class MemoryRowDTO(BaseModel):
    """Fila del inventario. `etiqueta` es un asunto NO sensible (vacío para lo
    protegido según el perfil de divulgación). Lleva `candidate` (id + versión)
    para construir comandos versionados sin exponer contenido.
    `revision_line` llega YA formateada en humano por la fachada («Revisar
    antes del 18 de octubre de 2026»): Qt no interpreta ISO ni calendarios."""

    model_config = ConfigDict(frozen=True)

    candidate: CandidateRef
    etiqueta: str
    protegido: bool
    fecha_iso: str
    revision_line: str | None = None
    # Clase del recuerdo (`preference`, `person`…): metadato sin contenido.
    clase: str = ""


class MemoryGroupDTO(BaseModel):
    """Grupo por categoría. En el inventario completo `total == len(filas)`;
    en una PÁGINA (`MemoryInventoryPageDTO`) `total` es el total ACTIVO de la
    categoría en el almacenamiento y `filas` solo las de esa página."""

    model_config = ConfigDict(frozen=True)

    categoria: str
    total: int
    filas: tuple[MemoryRowDTO, ...] = ()


# --- Paginación (consolidación pre-voz) ---------------------------------------

# Tamaño de página ÚNICO para el inventario de memoria y el tablero de
# recordatorios. La primera página y cada «Cargar más» traen a lo sumo esto.
TAMANO_PAGINA: int = 50

# Formatos CERRADOS de los campos de cursor (auditoría pre-voz): un cursor mal
# codificado falla en la construcción, jamás llega a SQL. Los instantes son el
# ISO UTC que escribe `timefmt.to_utc_iso` (`+00:00`, microsegundos opcionales);
# los ids son opacos, sin espacios ni saltos de línea.
_ISO_UTC = r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{1,6})?\+00:00$"
_ID_OPACO = r"^\S{1,200}$"
_NF_O_FINAL = r"^(~|\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{1,6})?\+00:00)$"


class MemoriaCursorDTO(BaseModel):
    """Cursor tipado y opaco de la siguiente página del inventario: la posición
    EXACTA de la última fila entregada (rango de categoría, `updated_at` ISO
    tal como está almacenado, id). Sin contenido; estricto."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    rango: int = Field(ge=0)
    updated_at_iso: str = Field(pattern=_ISO_UTC)
    memory_id: str = Field(pattern=_ID_OPACO)


class MemoryInventoryPageDTO(BaseModel):
    """Una página del inventario: grupos en el orden total (solo las filas de
    la página), totales por categoría y total activo (SQL, sin descifrar) y el
    cursor de la siguiente página (None al final). Repr con conteos."""

    model_config = ConfigDict(frozen=True)

    grupos: tuple[MemoryGroupDTO, ...] = ()
    totales: dict[str, int] = Field(default_factory=dict)
    total: int = 0
    cursor_siguiente: MemoriaCursorDTO | None = None

    @property
    def cargados(self) -> int:
        return sum(len(g.filas) for g in self.grupos)

    def __repr__(self) -> str:
        return (
            f"MemoryInventoryPageDTO(cargados={self.cargados}, "
            f"total={self.total}, mas={self.cursor_siguiente is not None})"
        )

    def __str__(self) -> str:
        return self.__repr__()


class RecordatorioCursorDTO(BaseModel):
    """Cursor tipado y opaco de la siguiente página del tablero activo:
    posición exacta (sección, próximo disparo ISO o '~', id) y el instante de
    REFERENCIA fijado para toda la secuencia (así ninguna fila cambia de
    sección entre páginas). Sin contenido; estricto."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    seccion: int = Field(ge=0, le=2)
    nf: str = Field(pattern=_NF_O_FINAL)
    reminder_id: str = Field(pattern=_ID_OPACO)
    referencia_iso: str = Field(pattern=_ISO_UTC)


class RemindersBoardPageDTO(BaseModel):
    """Una página del tablero activo: tarjetas de ESTA página ya repartidas en
    pendientes/hoy/próximos (orden total del tablero), total activo, cursor
    siguiente (None al final) e instante de referencia. El historial (acotado
    a 50 + total) viaja solo con la primera página. Repr con conteos."""

    model_config = ConfigDict(frozen=True)

    pendientes: tuple[ReminderCardDTO, ...] = ()
    hoy: tuple[ReminderCardDTO, ...] = ()
    proximos: tuple[ReminderCardDTO, ...] = ()
    total_activos: int = 0
    # Conteos REALES por sección en almacenamiento (misma referencia).
    totales: tuple[int, int, int] = (0, 0, 0)
    cursor_siguiente: RecordatorioCursorDTO | None = None
    referencia_iso: str = ""
    historial: tuple[ReminderCardDTO, ...] = ()
    historial_total: int = 0

    @property
    def cargados(self) -> int:
        return len(self.pendientes) + len(self.hoy) + len(self.proximos)

    def __repr__(self) -> str:
        return (
            f"RemindersBoardPageDTO(pendientes={len(self.pendientes)}, "
            f"hoy={len(self.hoy)}, proximos={len(self.proximos)}, "
            f"total={self.total_activos}, mas={self.cursor_siguiente is not None}, "
            f"historial={len(self.historial)}/{self.historial_total})"
        )

    def __str__(self) -> str:
        return self.__repr__()


class MemoryDetailDTO(BaseModel):
    """Detalle EFÍMERO de un recuerdo revelado: el único DTO con contenido de
    un recuerdo. Repr redactado; la interfaz lo descarta al abandonar el
    detalle, ocultar/minimizar la aplicación o al vencer su plazo de
    exposición. El bloqueo de sesión de Windows aún NO se detecta (requerirá
    una integración nativa auditada; no se promete aquí)."""

    model_config = ConfigDict(frozen=True)

    memory_id: str
    contenido: str
    sensibilidad: str
    categoria: str
    fecha_iso: str
    revision_line: str | None = None  # formateada por la fachada (no ISO)

    def __repr__(self) -> str:  # sin contenido
        return (
            f"MemoryDetailDTO(memory_id={self.memory_id!r}, "
            f"sensibilidad={self.sensibilidad!r})"
        )

    def __str__(self) -> str:
        return self.__repr__()


class ConfirmCardDTO(BaseModel):
    """Tarjeta de confirmación de una propuesta. Sus líneas de vista previa
    pueden incluir el contenido exacto que el usuario verá en pantalla; el repr lo
    oculta para que no llegue a logs."""

    model_config = ConfigDict(frozen=True)

    ref: PendingActionRef
    lineas: tuple[str, ...]
    reforzada: bool = False

    def __repr__(self) -> str:  # sin líneas (pueden llevar contenido)
        return (
            f"ConfirmCardDTO(kind={self.ref.capability_kind!r}, "
            f"reforzada={self.reforzada})"
        )

    def __str__(self) -> str:
        return self.__repr__()


class MemoryProposalDTO(BaseModel):
    """Propuesta de recuerdo para una interfaz con tarjeta propia (la app del
    iPhone): el contenido va aparte y `lineas` permite quitar del texto de la
    respuesta la vista previa que ya enseña la tarjeta. Repr sin contenido."""

    model_config = ConfigDict(frozen=True)

    ref: PendingActionRef
    contenido: str = Field(repr=False)
    clase: str
    sensibilidad: str
    # Ya hubo un sí a un dato sensible y falta el segundo.
    ultimo_paso: bool = False
    lineas: tuple[str, ...] = Field(default=(), repr=False)


class MemoryCorrectionResult(BaseModel):
    """Desenlace TIPADO de proponer una corrección desde Desktop. Estados
    cerrados; jamás transporta `str(exception)`, contenido, IDs visibles ni
    versiones: el controlador elige copias humanas de una tabla cerrada.
    Invariante: `kind="ok"` EXIGE tarjeta; cualquier otro kind la PROHÍBE.
    Repr sin tarjeta (sus líneas llevan contenido)."""

    model_config = ConfigDict(frozen=True)

    kind: Literal[
        "ok", "stale", "gone", "credential_rejected", "invalid_content",
        "rate_limited", "pending_exists", "unavailable",
    ]
    tarjeta: ConfirmCardDTO | None = None  # solo con kind="ok"

    @model_validator(mode="after")
    def _card_invariant(self) -> "MemoryCorrectionResult":
        if self.kind == "ok" and self.tarjeta is None:
            raise ValueError("kind='ok' exige tarjeta")
        if self.kind != "ok" and self.tarjeta is not None:
            raise ValueError("solo kind='ok' puede llevar tarjeta")
        return self

    def __repr__(self) -> str:
        return f"MemoryCorrectionResult(kind={self.kind!r})"

    def __str__(self) -> str:
        return self.__repr__()


class TodayDTO(BaseModel):
    model_config = ConfigDict(frozen=True)

    saludo: str
    linea_contexto: str
    proximos: tuple[ReminderCardDTO, ...] = ()
    confirmacion: ConfirmCardDTO | None = None
    estado_linea: str = ""
    vacio: bool = True


class ChatReplyDTO(BaseModel):
    """Respuesta de un turno de chat, saneada. Repr sin texto.

    `persistida` distingue una respuesta MOSTRADA de una conversación REALMENTE
    guardada: offline, timeout, presupuesto, respuesta incompleta o cierre en
    curso muestran texto honesto pero NO persisten el intercambio. La interfaz
    jamás debe afirmar que algo se guardó cuando `persistida` es False."""

    model_config = ConfigDict(frozen=True)

    texto: str
    provider: str
    completa: bool = True
    rechazada: bool = False
    hay_confirmacion: bool = False
    persistida: bool = True
    avatar_gesture: AvatarGesture | None = None
    # Manos: id de la tarea que este turno propuso, empezó o controló.
    tarea_manos: str | None = None
    # Aviso de la interfaz que acompaña a la respuesta sin ser parte de ella.
    aviso: str | None = None

    def __repr__(self) -> str:  # sin texto
        return (
            f"ChatReplyDTO(provider={self.provider!r}, "
            f"completa={self.completa}, rechazada={self.rechazada}, "
            f"persistida={self.persistida})"
        )

    def __str__(self) -> str:
        return self.__repr__()


class ThreadTurnDTO(BaseModel):
    """Un turno del hilo para mostrar. `rol` validado; texto EFÍMERO por
    contrato. Repr/str REDACTADOS: el contenido jamás llega a logs, excepciones
    o crash reports."""

    model_config = ConfigDict(frozen=True)

    rol: Literal["user", "assistant"]
    texto: str
    hora_iso: str

    def __repr__(self) -> str:  # sin texto
        return f"ThreadTurnDTO(rol={self.rol!r})"

    def __str__(self) -> str:
        return self.__repr__()


class ThreadDTO(BaseModel):
    """Hilo persistido (la ventana REAL de últimos turnos) de una sesión. Repr
    redactado: solo id y número de turnos, jamás contenido. Una sesión
    inexistente produce un hilo vacío (resultado tipado y seguro)."""

    model_config = ConfigDict(frozen=True)

    session_id: str
    turnos: tuple[ThreadTurnDTO, ...] = ()

    def __repr__(self) -> str:  # sin contenido
        return (
            f"ThreadDTO(session_id={self.session_id!r}, "
            f"turnos={len(self.turnos)})"
        )

    def __str__(self) -> str:
        return self.__repr__()


# --- Payloads de resultado de comandos ---------------------------------------


class PendingActionResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    status: CommandStatus
    # Cuando REINFORCE_NEEDED: nueva tarjeta con la versión actualizada.
    tarjeta: ConfirmCardDTO | None = None


class RevealResult(BaseModel):
    """Repr redactado (el detalle lleva contenido)."""

    model_config = ConfigDict(frozen=True)

    status: CommandStatus
    detalle: MemoryDetailDTO | None = None

    def __repr__(self) -> str:
        return f"RevealResult(status={self.status.value!r})"

    def __str__(self) -> str:
        return self.__repr__()


# --- Presencia (C11.4) --------------------------------------------------------


class PresenceDTO(BaseModel):
    """Contrato único de presencia para texto, y después voz y avatar
    (contrato v1.2 §7.1). Todo se DERIVA del motor: valencia, energía,
    expresión, prosodia y `copy_key` deben coincidir exactamente con las
    tablas de `asuna.core.presence.engine`, y (modo, intensidad) debe ser
    uno de los 22 estados canónicos. Una combinación incoherente no se
    construye: falla cerrado. Cero texto libre: `copy_key` viaja como CLAVE
    (el copy exacto pertenece a C11.6) y el repr no expone nada más que el
    estado. `puede_primera_persona_emocional` autoriza lenguaje emocional
    expresivo —jamás conciencia, sufrimiento, dependencia, posesión ni
    humanidad— y es True para los 22 estados."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    modo: PresenceMode
    intensidad: int = Field(ge=INTENSIDAD_MIN, le=INTENSIDAD_MAX)
    valencia: int = Field(ge=-1, le=1)
    energia: int = Field(ge=0, le=2)
    expresion_facial: Expresion
    estilo_prosodico: Prosodia
    copy_key: PresenceCopyKey
    puede_primera_persona_emocional: bool

    @model_validator(mode="after")
    def _coherente_con_el_motor(self) -> "PresenceDTO":
        if canonicalizar(self.modo, self.intensidad) != (
            self.modo,
            self.intensidad,
        ):
            raise ValueError("(modo, intensidad) no es un estado canónico")
        esperado = {
            "valencia": valencia_de(self.modo),
            "energia": energia_de(self.modo),
            "expresion_facial": expresion_de(self.modo),
            "estilo_prosodico": prosodia_de(self.modo),
            "copy_key": copy_key_de(self.modo),
        }
        for campo, valor in esperado.items():
            if getattr(self, campo) != valor:
                raise ValueError(
                    f"{campo} no coincide con la derivación del motor para "
                    f"el modo {self.modo.value}"
                )
        if self.puede_primera_persona_emocional is not True:
            raise ValueError(
                "todo estado canónico autoriza la primera persona emocional"
            )
        return self

    def __repr__(self) -> str:  # sin contenido libre: solo el estado
        return (
            f"PresenceDTO(modo={self.modo.value!r}, "
            f"intensidad={self.intensidad})"
        )

    def __str__(self) -> str:
        return self.__repr__()


def dto_de_presencia(estado: PresenceState) -> PresenceDTO:
    """Única conversión `PresenceState → PresenceDTO`: pura y determinista.
    Los consumidores no derivan nada a mano; el motor es la fuente."""
    return PresenceDTO(
        modo=estado.modo,
        intensidad=estado.intensidad,
        valencia=valencia_de(estado.modo),
        energia=energia_de(estado.modo),
        expresion_facial=expresion_de(estado.modo),
        estilo_prosodico=prosodia_de(estado.modo),
        copy_key=copy_key_de(estado.modo),
        puede_primera_persona_emocional=True,
    )
