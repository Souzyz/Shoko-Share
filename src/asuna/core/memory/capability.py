"""MemoryCapability: fachada conversacional determinista de memoria.

intención (del texto del usuario) → propuesta → confirmación → MemoryService →
MemoryEvidence → respuesta local segura (provider="core", llm_called=false).
El LLM no participa; las afirmaciones de guardado están respaldadas por
evidencia real (el post-guard bloquea las falsas). "sí/ok/va" solo confirma
con exactamente una propuesta vigente; reforzada exige un segundo sí.

Relaciones (M2-D1), con el servicio de enlaces compuesto: petición explícita
del usuario (detector de gramática cerrada) → resolución de las dos referencias
con `MemoryService.resolve` bajo la puerta P2 → `MemoryLinkService.propose`
→ «sí»/«no» sobre la propuesta de ESTA sesión → evidencia `LINK_SAVED` solo
si la activación ocurrió. Tres pasos separados: detectar no autoriza a
resolver sin la puerta, resolver no crea nada y la vista previa no es un
enlace. Una referencia ambigua nunca se elige por el usuario: en una ORDEN con 2 a 5
candidatos por lado, la lista numerada se guarda ligada a la sesión (M2-D2)
y el usuario elige («la segunda», «la de guitarra»); elegir tampoco crea el enlace.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict

from asuna.core.memory.intent import MemoryIntent, MemoryIntentKind, infer_class
from asuna.storage.repos.memory_confirm_ledger import LINK_KINDS as _LINK_KINDS
from asuna.core.memory.link_intent import (
    PeticionDeEnlace,
    RespuestaAPropuesta,
    TipoEleccion,
    TipoPeticionEnlace,
    clasificar_respuesta,
    detectar_enlace,
    interpretar_eleccion,
    terminos_de_busqueda,
)
from asuna.core.memory.links import (
    ENDPOINT_UNAVAILABLE_MESSAGE,
    LINKABLE_SENSITIVITIES,
    ClarificationChoice,
    ClarificationConsumption,
    ClarificationState,
    MemoryLinkService,
)
from asuna.core.memory.models import (
    AMBIENT_SENSITIVITIES,
    AccessIntent,
    ClarificationChangedError,
    ClarificationGoneError,
    ConfirmReference,
    DuplicateLinkError,
    LinkEndpointUnavailableError,
    LinkIntegrityError,
    HistoricalConfirmation,
    LinkNotFoundError,
    MemoryActionKind,
    MemoryCandidate,
    MemoryClass,
    MemoryConflictError,
    MemoryError,
    MemoryEvidence,
    MemoryNotFoundError,
    NoPendingProposalError,
    PendingProposalExistsError,
    ProposalRateLimitedError,
    ProvenanceKind,
    SelfLinkError,
    Sensitivity,
)
from asuna.core.memory.canonicalize import normalize_content
from asuna.core.memory.classify import suggestion_matches_source
from asuna.core.memory.intent import infer_class
from asuna.core.memory.service import MemoryProposalOutcome, MemoryService
from asuna.core.memory.silencio import (
    SILENCIO_DEL_PROCESO,
    SilencioDeSugerencias,
)
from asuna.core.reminders.parser_es import normalize_token_text
from asuna.llm.models import ToolDeclaration

SUGGEST_MEMORY_TOOL_NAME = "suggest_memory"

# Vocabulario de clases que una sugerencia puede FIJAR. Sale del enum
# canónico `MemoryClass`; el esquema declarado y la validación del lote leen
# los dos de aquí, para que no puedan divergir. Es un subconjunto a propósito:
# las clases que quedan fuera no se le piden al modelo.
SUGGESTABLE_CLASSES: tuple[MemoryClass, ...] = (
    MemoryClass.PREFERENCE,
    MemoryClass.PERSON,
    MemoryClass.ROUTINE,
    MemoryClass.PRACTICAL_FACT,
)

# Herramienta ofrecida en turnos normales: el modelo PUEDE sugerir un dato
# cotidiano del usuario. La sugerencia es dato NO confiable; el núcleo decide.
# Nunca se ejecuta como herramienta ni se persiste sin validar y cifrar.
SUGGEST_MEMORY_TOOL = ToolDeclaration(
    name=SUGGEST_MEMORY_TOOL_NAME,
    description=(
        "Sugiere UN dato personal COTIDIANO del usuario que valga la pena "
        "recordar (una preferencia, una persona cercana o una rutina). "
        "NUNCA sugieras datos sensibles (salud, dinero, relaciones íntimas, "
        "ubicación). Solo si es claramente útil, concreto y el usuario lo dijo. "
        "content debe copiar literalmente la afirmación personal del mensaje "
        "actual, sin saludo ni puntuación final; no cambies el sujeto ni "
        "parafrasees. No propongas ficción, hipótesis o tus propios consejos. "
        "Responde también a lo que el usuario te está preguntando."
    ),
    params_schema={
        "type": "object",
        "properties": {
            "content": {"type": "string"},
            "clase": {
                "type": "string",
                "enum": [c.value for c in SUGGESTABLE_CLASSES],
            },
        },
        "required": ["content"],
        # El lote se descarta entero por un campo de más: el esquema lo dice.
        "additionalProperties": False,
    },
)

SUGGEST_LINK_TOOL_NAME = "suggest_link"

# M2-E. Herramienta ofrecida SOLO cuando la composición, la política de
# herramientas y el interruptor lo permiten, y la sesión no está silenciada.
# El par es dato NO confiable: el núcleo comprueba que los dos ids estén
# entre los recuerdos de ESTA petición, con la revisión que entró, antes de
# proponer nada. Sin `motivo`: una justificación libre del modelo no hace
# falta para crear una propuesta segura, y guardarla sería guardar texto no
# confiable sobre recuerdos del usuario.
SUGGEST_LINK_TOOL = ToolDeclaration(
    name=SUGGEST_LINK_TOOL_NAME,
    description=(
        "Sugiere relacionar DOS recuerdos que ya aparecen en los datos de "
        "referencia de esta petición, usando sus identificadores tal como "
        "figuran ahí. No inventes identificadores ni uses ninguno que no "
        "esté en esta petición. Solo si la conexión es clara y útil."
    ),
    params_schema={
        "type": "object",
        "properties": {
            "a_id": {"type": "string"},
            "b_id": {"type": "string"},
        },
        "required": ["a_id", "b_id"],
        "additionalProperties": False,
    },
)

_CONFIRM = frozenset(
    {"si", "confirmo", "confirma", "confirmalo", "dale", "ok", "okay", "va",
     "sale", "hazlo", "guardalo", "recuerdalo", "adelante", "claro", "yes"}
)
_REJECT = frozenset(
    {"no", "cancela", "cancelalo", "olvidalo", "descartalo", "mejor no", "nada"}
)

# Encabezado de una propuesta que nace del modelo. La app lo quita, porque
# enseña la propuesta en una tarjeta aparte.
SUGGESTION_HEAD = "Por cierto, ¿quieres que recuerde esto?"

_ALL_SENSITIVITIES = (
    Sensitivity.EVERYDAY,
    Sensitivity.PERSONAL,
    Sensitivity.PRIVATE,
    Sensitivity.HIGHLY_SENSITIVE,
)

# --- Relaciones (M2-D1) --------------------------------------------------------
# Una aclaración muestra como mucho estas opciones; con más, pide detalle sin
# listar (listar las más recientes sería elegir por recencia qué se ve).
LINK_MAX_OPTIONS = 5
# M2-E: encabezado de una sugerencia de relación. Es una POSIBILIDAD, no un
# hallazgo: el núcleo comprobó referencias, permisos y versiones, y eso no
# demuestra que la conexión sea pertinente.
_LINK_SUGGESTION_HEAD = "Se me ocurre que estos dos podrían ir juntos, dime si te sirve:"
LINK_MEANING_LINE = (
    "Una relación solo dice que estos dos recuerdos van juntos: no que uno "
    "cause el otro ni que sean lo mismo."
)
LINK_QUESTION = "¿Los relaciono? (sí / no)"
_LINK_PENDING_HEAD = (
    "Tengo pendiente la propuesta de relacionar dos recuerdos; antes de "
    "seguir, dime «sí» o «no»."
)
# Una respuesta que parece un sí o un no pero no es inequívoca («sí, no», «sí
# mañana», «¿sí?», «“sí”») no activa ni descarta: se dice que no se hizo nada.
_LINK_UNCLEAR_HEAD = (
    "Eso no es un «sí» ni un «no» claros, así que no relacioné nada. Sigue "
    "pendiente esta propuesta; respóndeme solo «sí» o «no»."
)
_LINK_READ_ERROR = (
    "No pude leer uno de los recuerdos que encajan; no propuse nada."
)
_LINK_EXPIRED = (
    "Esa propuesta caducó; no relacioné nada. Si quieres, pídemelo otra vez."
)
_LINK_CHANGED = (
    "Uno de los dos recuerdos cambió o ya no existe desde que te mostré la "
    "propuesta; no relacioné nada. Si quieres, pídemelo otra vez."
)
_LINK_UNVERIFIABLE = (
    "No pude comprobar esa propuesta; la descarté y no relacioné nada."
)
# La activación no consume una propuesta que no se puede verificar; en la
# conversación se descarta para no dejar la sesión ocupada hasta el TTL. Solo
# se borra la PROPUESTA: el enlace objetivo, si lo hay, no se toca.
_LINK_DISCARD_KINDS = frozenset({"discordant", "pair_mismatch", "target_discordant"})
_LINK_CONFIRM_TEXT = {
    "no_proposal": "No hay ninguna propuesta pendiente.",
    "expired": _LINK_EXPIRED,
    "endpoint_gone": _LINK_CHANGED,
    "endpoint_changed": _LINK_CHANGED,
    "already_exists": "Esos dos recuerdos ya estaban relacionados; no cambié nada.",
    "link_gone": "Esa relación ya no existe; no cambié nada.",
    "link_changed": (
        "Esa relación cambió desde que te la mostré; no cambié nada. Si "
        "quieres, pídemelo otra vez."
    ),
}
_LINK_NOT_FOUND_HINT = (
    "Prueba con menos palabras o con las mismas que usaste al guardarlo."
)
_LINK_PROPOSE = "Te propongo relacionar estos dos recuerdos:"
_LINK_RECONFIRM = (
    "Esos dos recuerdos ya estaban relacionados, pero uno cambió desde "
    "entonces y la relación no se usa hasta reconfirmarla. Te propongo "
    "reconfirmarla:"
)
_LINK_WHICH = (
    "¿Cuáles dos recuerdos? No adivino a cuáles te refieres. Dímelo con "
    "palabras de cada uno, por ejemplo: «relaciona lo de mis clases con mi "
    "horario de trabajo»."
)
_LINK_ONE_AT_A_TIME = (
    "Vamos de una en una: pídeme cada relación en un mensaje aparte."
)
_LINK_AMBIGUOUS_CUT = (
    "No sé dónde termina el primer recuerdo y empieza el segundo. Pídemelo "
    "así: «relaciona lo de … con lo de …»."
)
_LINK_UNLINK = (
    "Desde la conversación todavía no quito relaciones; no cambié nada. Por "
    "ahora se hace con la CLI de ASUNA (memories links list y memories links "
    "unlink)."
)
_LINK_SAME = (
    "Los dos se refieren al mismo recuerdo; un recuerdo no se relaciona "
    "consigo mismo."
)
_LINK_RATE_LIMITED = (
    "Ya llegué al límite de propuestas por hora (compartido entre recuerdos y "
    "relaciones); no preparé ninguna. Pídemelo más tarde."
)
_LINK_OTHER_CLAUSES = (
    "(Lo demás de tu mensaje no lo contesté todavía; mándamelo aparte.)"
)

# --- Aclaración ligada a la sesión (M2-D2) ------------------------------------
_CLAR_HOW = (
    "No elijo por ti: dime el número o una palabra de ese recuerdo (por ejemplo "
    "«la de …»), o «cancela». Elegir todavía no los relaciona: después te muestro "
    "los dos recuerdos y me lo confirmas."
)
_CLAR_NEXT_SIDE_NOTE = "Después te pregunto por el segundo recuerdo."
_CLAR_ANSWER = "Dime el número o una palabra de ese recuerdo, o «cancela»."
_CLAR_SIDE = ("el primer recuerdo", "el segundo recuerdo")
_CLAR_CANCELLED = "Va, lo dejo así."
_CLAR_AMBIGUOUS = "No lo tomo como una elección clara, así que no elegí nada."
_CLAR_DELEGATE = "Solo puedo tomar uno y no elijo por ti."
_CLAR_PREMATURE = "Todavía no hay nada que confirmar: primero dime cuál de la lista."
_CLAR_CHANGED = (
    "Esos recuerdos cambiaron desde que te los mostré; no elegí nada. Si quieres, "
    "pídemelo otra vez."
)
_CLAR_UNAVAILABLE = (
    "Uno de esos recuerdos ya no está disponible; no elegí nada. Si quieres, "
    "pídemelo otra vez."
)
_CLAR_UNVERIFIABLE = "No pude comprobar esa lista; la descarté y no elegí nada."
_CLAR_EXPIRED = "Esa lista caducó; no elegí nada. Si quieres, pídemelo otra vez."
_CLAR_GONE = "Esa lista ya no está pendiente; no elegí nada."
_CLAR_CONCURRENT = "Ya había tomado otra respuesta para esa lista."


_MEMORY_ACTION_KINDS = (MemoryActionKind.MEMORY_SAVED, MemoryActionKind.MEMORY_CORRECTED)
_REPLAY_KINDS: tuple[str, ...] = (
    *(k.value for k in _MEMORY_ACTION_KINDS), MemoryActionKind.LINK_SAVED.value,
)
# Gate por TIPO, no un `or` de dos gramáticas: el helper débil de recuerdos
# (heredado de M1, que acepta «¿sí?» o «sí, no») no se extiende a enlaces, y
# el estricto de enlaces no se impone a recuerdos.
_REPLAY_GATES = {
    MemoryActionKind.MEMORY_SAVED: lambda cap, texto: cap.is_confirmation(texto),
    MemoryActionKind.MEMORY_CORRECTED: lambda cap, texto: cap.is_confirmation(texto),
    MemoryActionKind.LINK_SAVED: lambda cap, texto: (
        clasificar_respuesta(texto) is RespuestaAPropuesta.CONFIRMAR
    ),
}
# Qué se recuerda y cómo está AHORA la relación. La evidencia es histórica; la
# prosa, actual: recordar no recrea nada ni afirma vigencia sin comprobarla.
_RECALL_TEXTS = {
    ("created", "vigente"): "Sí, ya los relacioné hace un momento; la relación sigue ahí.",
    ("created", "desactualizado"): (
        "Ya los relacioné, pero uno de los dos recuerdos cambió después: la "
        "relación queda desactualizada y no se usará hasta reconfirmarla."
    ),
    ("created", "cambiado"): (
        "Ya los relacioné, y esa relación volvió a cambiar después; ahora no "
        "hice nada."
    ),
    ("created", "ausente"): (
        "Sí, los relacioné hace un momento, pero esa relación ya no existe."
    ),
    ("reconfirmed", "vigente"): (
        "Sí, ya había reconfirmado esa relación hace un momento; sigue ahí."
    ),
    ("reconfirmed", "desactualizado"): (
        "Ya la había reconfirmado, pero uno de los dos recuerdos volvió a "
        "cambiar: queda desactualizada otra vez."
    ),
    ("reconfirmed", "cambiado"): (
        "Ya la había reconfirmado, y esa relación volvió a cambiar después; "
        "ahora no hice nada."
    ),
    ("reconfirmed", "ausente"): (
        "Sí, la reconfirmé hace un momento, pero esa relación ya no existe."
    ),
}


class CapabilityReply(BaseModel):
    model_config = ConfigDict(frozen=True)

    text: str
    # Operaciones que el núcleo EJECUTÓ en este turno.
    evidence: tuple[MemoryEvidence, ...] = ()
    # Evidencia de una operación anterior que solo se RECUERDA. Va por un
    # canal aparte a propósito: quien no lo conozca simplemente no la ve, en
    # vez de contarla como una ejecución nueva (impulso de presencia, tono,
    # contadores). La identidad de la evidencia se conserva intacta.
    historical_evidence: tuple[MemoryEvidence, ...] = ()

    def __repr__(self) -> str:
        return (
            f"CapabilityReply(evidence={len(self.evidence)},"
            f" historical={len(self.historical_evidence)})"
        )

    def __str__(self) -> str:
        return self.__repr__()


class MemoryCapability:
    def __init__(
        self,
        service: MemoryService,
        owner_id: str,
        links: MemoryLinkService | None = None,
        silencio: SilencioDeSugerencias | None = None,
    ) -> None:
        self._service = service
        self._owner = owner_id
        # M2-E: uno por PROCESO salvo inyección (pruebas). Varias instancias
        # pueden atender la misma sesión; un objeto por instancia no daría
        # ninguna garantía.
        self._silencio = silencio if silencio is not None else SILENCIO_DEL_PROCESO
        # M2-D1: sin servicio de enlaces no hay relaciones conversacionales y
        # esas frases siguen a la conversación normal, como antes.
        self._links = links

    def sugerencias_silenciadas(self, session_id: str) -> bool:
        """Lectura barata para decidir si se declara la herramienta."""
        return self._silencio.silenciada(self._owner, session_id)

    @property
    def tiene_enlaces(self) -> bool:
        """¿Esta composición trae el servicio de enlaces? Sin él no hay
        relaciones, así que tampoco sugerencias de relación."""
        return self._links is not None

    async def has_pending(self, session_id: str) -> bool:
        if await self._service.get_selection(session_id) is not None:
            return True
        if await self._service.pending_outcome(session_id) is not None:
            return True
        if self._links is None:
            return False
        # M2-D2: una aclaración VIGENTE también es algo pendiente; una vencida
        # no captura mensajes nuevos.
        return (
            await self._links.has_pending(session_id)
            or await self._links.has_clarification(session_id)
        )

    def detect_link_intent(self, text: str) -> PeticionDeEnlace | None:
        """Petición explícita de relacionar en el texto de MAX (nunca del
        modelo, recuerdos ni citas). None sin servicio de enlaces."""
        if self._links is None:
            return None
        return detectar_enlace(text)

    def is_confirmation(self, text: str) -> bool:
        """True si el texto es un lexema EXPLÍCITO de confirmación (sí/ok/...).
        Solo estos pueden intentar reproducir un confirm ya consumado."""
        tokens = normalize_token_text(text).split()
        return self._matches(tokens, _CONFIRM)

    async def nothing_to_save(self) -> CapabilityReply:
        """A un «sí, guárdalo» sin nada pendiente. El modelo no puede guardar,
        así que no lo contesta él."""
        return CapabilityReply(text=(
            "No tengo nada pendiente por guardar. Dime «recuerda que…» y lo que quieras."))

    async def release_unanswered(self, session_id: str, text: str) -> bool:
        """True si había una propuesta de recuerdo, `text` no la contesta y se
        retiró. Sin exclusión: seguir hablando de otra cosa no es un no."""
        tokens = normalize_token_text(text).split()
        if self._matches(tokens, _CONFIRM) or self._matches(tokens, _REJECT):
            return False
        if await self._service.pending_outcome(session_id) is None:
            return False
        await self._service.cancel(session_id)
        return True

    async def has_replay(self, session_id: str) -> bool:
        """True si un confirm reciente es reproducible (ledger vigente, sin
        propuesta viva)."""
        return await self._service.replay_available(session_id)

    async def confirm_reference(self, session_id: str) -> ConfirmReference | None:
        """Referencia de la confirmación de RECUERDO recuperable en esta
        sesión. La toma el despacho y la comprueba el manejador."""
        return await self._service.confirm_reference(session_id)

    async def replay_reference(
        self, session_id: str, text: str
    ) -> ConfirmReference | None:
        """Despacho por TIPO de registro, no por un `or` de dos gates.

        Se lee UNA vez el registro de la sesión y su `action_kind` decide qué
        gramática lo autoriza. El gate débil de recuerdos NO se extiende a
        enlaces y el estricto no se impone a recuerdos: cada tipo conserva el
        suyo. Un tipo desconocido no recupera nada (una fila incoherente ya la
        descarta el repositorio)."""
        referencia = await self._service.confirm_reference(
            session_id, kinds=_REPLAY_KINDS)
        if referencia is None:
            return None
        gate = _REPLAY_GATES.get(referencia.action_kind)
        if gate is None or not gate(self, text):
            return None
        return referencia

    async def handle_replay(
        self, session_id: str, reference: ConfirmReference
    ) -> CapabilityReply | None:
        """Atiende la recuperación del tipo que dice la referencia. None si
        entre el despacho y ahora dejó de ser recuperable: el turno sigue su
        flujo normal, sin recuperar lo anterior ni ejecutar lo nuevo."""
        if reference.action_kind in _MEMORY_ACTION_KINDS:
            return await self.handle_confirmation_replay(session_id, expected=reference)
        if reference.action_kind is MemoryActionKind.LINK_SAVED:
            return await self.handle_link_confirmation_replay(session_id, expected=reference)
        return None

    async def handle_link_confirmation_replay(
        self, session_id: str, *, expected: ConfirmReference | None = None,
        attempted_proposal_id: str | None = None,
    ) -> CapabilityReply | None:
        """Recuerda la confirmación de un ENLACE sin volver a ejecutarla.

        Tres cosas distintas: la operación confirmada (el registro), la
        repetición de su respuesta (la MISMA evidencia) y el estado ACTUAL de
        la relación, que se relee ahora y puede ser otro. Nunca recrea el
        enlace ni afirma que sigue vigente sin comprobarlo."""
        if self._links is None:
            return None
        recuperado = await self._service.recover_confirmation(
            session_id, expected=expected, kinds=_LINK_KINDS)
        if recuperado is None:
            return None
        referencia = recuperado.reference
        if referencia.link_operation is None or referencia.link_version is None:
            return None  # fila incoherente: no se recupera nada
        if attempted_proposal_id is not None and referencia.proposal_id != attempted_proposal_id:
            return None  # el registro es de otra operación: no la enmascara
        estado = await self._links.link_state(referencia.action_id, referencia.link_version)
        texto = _RECALL_TEXTS.get((referencia.link_operation, estado))
        if texto is None:
            return None
        # Comprobación FINAL: entre leer el registro y leer el estado cabe una
        # interacción nueva, un olvido o una desvinculación. Si la
        # recuperación quedó invalidada, no se emite su evidencia ni su
        # confirmación histórica, y este turno tampoco confirma la interacción
        # nueva: sigue el flujo normal.
        if not await self._service.still_recoverable(referencia):
            return None
        return CapabilityReply(text=texto, historical_evidence=(recuperado.evidence,))

    async def recover_confirmation(
        self, session_id: str, *, expected: ConfirmReference | None = None
    ) -> HistoricalConfirmation | None:
        """Recuperación pura: jamás activa, corrige ni confirma."""
        return await self._service.recover_confirmation(session_id, expected=expected)

    async def handle_confirmation_replay(
        self, session_id: str, *, expected: ConfirmReference | None = None
    ) -> CapabilityReply | None:
        """Recuerda la MISMA evidencia de la confirmación anterior, sin
        proveedor y **sin ninguna operación**.

        Antes llamaba a `MemoryService.confirm`, que es capaz de EJECUTAR: con
        una propuesta nueva viva activaba ESA propuesta y devolvía su
        evidencia. Ahora usa la recuperación pura, que cede ante cualquier
        interacción nueva y exige la referencia esperada. None cuando no hay
        nada que recordar: el turno sigue su flujo normal."""
        recuperado = await self.recover_confirmation(session_id, expected=expected)
        if recuperado is None:
            return None
        text = (
            "Listo, lo corregí."
            if recuperado.evidence.action_kind is MemoryActionKind.MEMORY_CORRECTED
            else "Listo, ya lo recuerdo."
        )
        # La misma comprobación final que la ruta de enlaces. Aquí la lectura
        # del registro ya era la última, así que es defensa en profundidad y
        # no corrige ningún defecto observado; se hace igual para que las dos
        # rutas cierren su ventana en el mismo sitio.
        if not await self._service.still_recoverable(recuperado.reference):
            return None
        return CapabilityReply(text=text, historical_evidence=(recuperado.evidence,))

    async def handle_link_suggestion(
        self, session_id: str, a_id: str, b_id: str,
        whitelist: tuple[tuple[str, int], ...],
    ) -> str | None:
        """Sugerencia de RELACIÓN del modelo: dato no confiable.

        Los dos ids tienen que estar en la lista blanca de ESTE turno —los
        recuerdos que entraron de verdad en la petición—, y se propone con
        **las revisiones que entraron**, no con las que haya ahora: si un
        extremo cambió mientras el proveedor respondía, `propose` lo rechaza y
        aquí se descarta, sin cuota ni propuesta.

        None descarta en silencio: nunca se «rescata» con otra búsqueda ni se
        sustituye un extremo por su versión nueva. Validar pertenencia,
        permisos y versiones **no demuestra pertinencia**: por eso la vista
        previa se ofrece como posibilidad."""
        if self._links is None:
            return None
        revisiones = dict(whitelist)
        if a_id == b_id or a_id not in revisiones or b_id not in revisiones:
            return None
        esperadas = ((a_id, revisiones[a_id]), (b_id, revisiones[b_id]))
        # Comprobación TARDÍA del silencio y creación, en la MISMA puerta: un
        # rechazo que se consuma mientras el proveedor respondía no puede
        # colarse entre las dos. La puerta NO se sostuvo durante la inferencia.
        async with self._silencio.puerta(self._owner, session_id) as permitido:
            if not permitido:
                return None
            try:
                outcome = await self._links.propose(
                    session_id, a_id, b_id, expected=esperadas,
                    provenance=ProvenanceKind.LLM_SUGGESTED)
            except MemoryError:
                # Cambiado, no disponible, duplicado, límite agotado o sesión
                # ocupada: nada ocurre y no se dice nada.
                return None
        # La MISMA vista previa conversacional de M2-D1: los dos recuerdos
        # sin ids ni etiquetas técnicas, qué significa relacionarlos y la
        # pregunta de siempre. Solo cambia el encabezado, que dice de quién
        # es la iniciativa. No se crea un segundo renderizador.
        vista = self._render_link_preview(outcome, reconfirm=False)
        return vista.text.replace(_LINK_PROPOSE, _LINK_SUGGESTION_HEAD, 1)

    async def handle_suggestion(
        self, session_id: str, content: str, class_hint: str | None,
        *, source_text: str = "",
    ) -> str | None:
        """Arm 2: procesa una sugerencia del LLM (dato NO confiable). Devuelve
        el texto de la propuesta si el núcleo decide mostrarla, o None si se
        descarta de forma segura (sensible/duplicada/excluida/rate-limited/
        propuesta activa/credencial). El modelo jamás confirma persistencia."""
        if not suggestion_matches_source(content, source_text):
            return None
        try:
            clean = normalize_content(content)
        except MemoryError:
            return None
        memory_class = infer_class(clean)
        if class_hint:
            try:
                from asuna.core.memory.models import MemoryClass

                memory_class = MemoryClass(class_hint)
            except ValueError:
                pass
        candidate = MemoryCandidate(
            content=clean,
            memory_class=memory_class,
            provenance_kind=ProvenanceKind.LLM_SUGGESTED,
        )
        try:
            outcome = await self._service.propose(session_id, candidate)
        except MemoryError:
            # Sensible, duplicada, excluida, rate-limited o pendiente: nada
            # ocurre (no se muestra ni persiste la sugerencia).
            return None
        lines = list(outcome.preview_lines)
        lines.insert(0, SUGGESTION_HEAD)
        lines.append("(sí / no)")
        return "\n".join(lines)

    async def handle_intent(
        self, session_id: str, intent: MemoryIntent
    ) -> CapabilityReply:
        if intent.kind is MemoryIntentKind.SAVE:
            return await self._save(session_id, intent.subject)
        if intent.kind is MemoryIntentKind.QUERY:
            if intent.subject:
                return await self._begin_operation(
                    session_id, "show", intent.subject
                )
            return await self._query(None)
        if intent.kind is MemoryIntentKind.FORGET:
            return await self._begin_operation(
                session_id, "forget", intent.subject
            )
        if intent.kind is MemoryIntentKind.CORRECT:
            return await self._begin_operation(
                session_id, "correct", intent.subject
            )
        return CapabilityReply(text="¿Qué quieres que haga con tu memoria?")

    # ---- Inicio de una operación de resolución (show/correct/forget) ----

    async def _begin_operation(
        self, session_id: str, operation: str, subject: str | None
    ) -> CapabilityReply:
        verb = {"show": "mostrar", "correct": "corregir", "forget": "olvidar"}[
            operation
        ]
        if not subject:
            return CapabilityReply(text=f"¿Qué recuerdo quieres {verb}?")
        refs = await self._service.resolve(subject, allowed=_ALL_SENSITIVITIES)
        if not refs:
            return CapabilityReply(
                text=f"No tengo nada guardado sobre «{subject}»."
            )
        if len(refs) == 1:
            return await self._dispatch_single(session_id, operation, refs[0])
        # Múltiples: lista segura numerada + selección pendiente persistida.
        ok = await self._service.create_selection(
            session_id, operation, refs, stage="awaiting_choice"
        )
        if not ok:
            return CapabilityReply(
                text="Ya hay algo pendiente en esta sesión; resuélvelo antes."
            )
        return self._render_choice(subject, verb, refs)

    def _render_choice(self, subject, verb, refs) -> CapabilityReply:
        lines = [f"Tengo varios sobre «{subject}». ¿Cuál quieres {verb}?"]
        for i, ref in enumerate(refs, start=1):
            lines.append(f"{i}. {ref.label}")
        lines.append("Responde con el número o «cancela».")
        return CapabilityReply(text="\n".join(lines))

    async def _dispatch_single(
        self, session_id: str, operation: str, ref
    ) -> CapabilityReply:
        if operation == "show":
            return await self._start_show(session_id, ref)
        if operation == "forget":
            ok = await self._service.create_selection(
                session_id, "forget", [ref], stage="awaiting_confirm",
                chosen_id=ref.id, chosen_version=ref.row_version,
            )
            if not ok:
                return CapabilityReply(text="Ya hay algo pendiente en la sesión.")
            return CapabilityReply(
                text=f"Voy a olvidar «{ref.label}». ¿Lo olvido? (sí / no)"
            )
        # correct
        ok = await self._service.create_selection(
            session_id, "correct", [ref], stage="awaiting_content",
            chosen_id=ref.id, chosen_version=ref.row_version,
        )
        if not ok:
            return CapabilityReply(text="Ya hay algo pendiente en la sesión.")
        return CapabilityReply(
            text="¿Cómo debería quedar? Dímelo y lo corrijo."
        )

    async def _start_show(self, session_id: str, ref) -> CapabilityReply:
        if ref.sensitivity in AMBIENT_SENSITIVITIES:
            view = await self._service.show(ref.id, reveal_sensitive=False)
            return CapabilityReply(text=f"«{view.content}»")
        stage = (
            "awaiting_show_reinforced"
            if ref.sensitivity is Sensitivity.HIGHLY_SENSITIVE
            else "awaiting_show_confirm"
        )
        ok = await self._service.create_selection(
            session_id, "show", [ref], stage=stage,
            chosen_id=ref.id, chosen_version=ref.row_version,
        )
        if not ok:
            return CapabilityReply(text="Ya hay algo pendiente en la sesión.")
        extra = (
            " Es muy sensible: confírmalo dos veces."
            if ref.sensitivity is Sensitivity.HIGHLY_SENSITIVE
            else ""
        )
        return CapabilityReply(
            text=f"Es un recuerdo sensible. ¿Te lo muestro? (sí / no).{extra}"
        )

    async def handle_followup(
        self, session_id: str, text: str
    ) -> CapabilityReply:
        # Una selección en curso (resolución/corrección/olvido) tiene
        # prioridad sobre una propuesta (por la reserva, solo una está viva).
        selection = await self._service.get_selection(session_id)
        if selection is not None:
            return await self._handle_selection(session_id, selection, text)
        caducada = False
        if self._links is not None:
            # M2-D2: una sola lectura de la aclaración por turno.
            aclaracion = await self._links.clarification_of(session_id)
            if aclaracion is not None and aclaracion.vigente:
                return await self._clarification_followup(session_id, aclaracion, text)
            if aclaracion is not None:
                # Vencida: no captura el mensaje; se limpia si sigue siendo la
                # leída. Si hay otra cosa pendiente (una propuesta de enlace
                # creada después), la atiende su rama.
                await self._links.cancel_clarification(session_id, aclaracion)
                caducada = True
        # M2-D1: la propuesta viva de la sesión es de ENLACE (la reserva global
        # impide que conviva con una de recuerdo): «sí»/«no» van a ella.
        if (
            self._links is not None
            and await self._service.pending_outcome(session_id) is None
            and await self._links.has_proposal(session_id)
        ):
            return await self._link_followup(session_id, text)
        if caducada and await self._service.pending_outcome(session_id) is None:
            return CapabilityReply(text=_CLAR_EXPIRED)
        tokens = normalize_token_text(text).split()
        if self._matches(tokens, _CONFIRM):
            return await self._confirm(session_id)
        if self._matches(tokens, _REJECT):
            return await self._reject(session_id)
        # No es sí/no claro: re-muestra la pregunta sin adivinar.
        outcome = await self._service.pending_outcome(session_id)
        if outcome is None:
            return CapabilityReply(text="No hay ninguna propuesta pendiente.")
        return self._render_outcome(outcome)

    async def _handle_selection(
        self, session_id: str, selection, text: str
    ) -> CapabilityReply:
        tokens = normalize_token_text(text).split()
        if self._matches(tokens, _REJECT):
            await self._service.cancel_selection(session_id)
            return CapabilityReply(text="Va, lo dejo así.")

        if selection.stage == "awaiting_choice":
            return await self._handle_choice(session_id, selection, text)
        if selection.stage == "awaiting_content":
            return await self._handle_correction_content(
                session_id, selection, text
            )
        if selection.stage == "awaiting_confirm":  # olvido
            if not self._matches(tokens, _CONFIRM):
                return CapabilityReply(text="¿Lo olvido? (sí / no)")
            return await self._do_forget(session_id, selection)
        if selection.stage == "awaiting_show_confirm":
            if not self._matches(tokens, _CONFIRM):
                return CapabilityReply(text="¿Te lo muestro? (sí / no)")
            return await self._do_show(session_id, selection)
        if selection.stage == "awaiting_show_reinforced":
            if not self._matches(tokens, _CONFIRM):
                return CapabilityReply(text="Confírmalo para mostrarlo (sí / no).")
            # Primer sí: avanza a la segunda confirmación (persistido).
            await self._service.advance_selection(
                session_id, selection.row_version,
                {"stage": "awaiting_show_confirm"},
            )
            return CapabilityReply(text="Confírmalo una vez más para verlo.")
        return CapabilityReply(text="No hay nada pendiente.")

    async def _handle_choice(
        self, session_id: str, selection, text: str
    ) -> CapabilityReply:
        import re

        match = re.search(r"\d+", text)
        if match is None:
            return CapabilityReply(
                text="Responde con el número de la lista o «cancela»."
            )
        n = int(match.group())
        candidates = selection.candidates
        if n < 1 or n > len(candidates):
            return CapabilityReply(
                text=f"Elige un número entre 1 y {len(candidates)}."
            )
        return await self._choose_candidate(
            session_id, selection, candidates[n - 1]
        )

    async def _choose_candidate(
        self, session_id: str, selection, chosen
    ) -> CapabilityReply:
        """Avanza la MISMA selección al candidato elegido en UNA transición
        atómica (id + versión de selección Y de candidato). No hay
        leer→cancelar→recrear; una versión obsoleta jamás se filtra."""
        operation = selection.operation
        # Sensibilidad ADVISORIA (para decidir etapa/mensaje). La autoridad es
        # la validación atómica de versión dentro de select_candidate.
        sensitivity = await self._service.sensitivity_of(chosen.id)
        if sensitivity is None:
            await self._service.cancel_selection(session_id)
            return CapabilityReply(
                text="Ese recuerdo ya no existe; pídemelo otra vez."
            )

        if operation == "show" and sensitivity in AMBIENT_SENSITIVITIES:
            # Everyday/personal: revelar directo tras validar atómicamente y
            # con lectura versionada (nunca la versión nueva de un cambio).
            result = await self._service.select_candidate(
                session_id, selection.id, selection.row_version,
                chosen.id, chosen.version, "awaiting_show_confirm",
            )
            if result != "ok":
                return await self._choice_stale(session_id, result)
            view = await self._service.view_if_version(
                chosen.id, chosen.version
            )
            await self._service.cancel_selection(session_id)
            if view is None:
                return CapabilityReply(
                    text="Ese recuerdo cambió; pídemelo de nuevo."
                )
            return CapabilityReply(text=f"«{view.content}»")

        if operation == "forget":
            next_stage = "awaiting_confirm"
        elif operation == "correct":
            next_stage = "awaiting_content"
        else:  # show sensible
            next_stage = (
                "awaiting_show_reinforced"
                if sensitivity is Sensitivity.HIGHLY_SENSITIVE
                else "awaiting_show_confirm"
            )
        result = await self._service.select_candidate(
            session_id, selection.id, selection.row_version,
            chosen.id, chosen.version, next_stage,
        )
        if result != "ok":
            return await self._choice_stale(session_id, result)
        return self._prompt_after_choice(operation, next_stage)

    async def _choice_stale(self, session_id: str, result: str) -> CapabilityReply:
        await self._service.cancel_selection(session_id)
        if result in ("candidate_gone", "selection_gone"):
            return CapabilityReply(
                text="Ese recuerdo ya no existe; pídemelo otra vez."
            )
        return CapabilityReply(
            text="Esos recuerdos cambiaron; pídemelo otra vez."
        )

    def _prompt_after_choice(
        self, operation: str, next_stage: str
    ) -> CapabilityReply:
        if operation == "forget":
            return CapabilityReply(
                text="Voy a olvidar ese recuerdo. ¿Lo olvido? (sí / no)"
            )
        if operation == "correct":
            return CapabilityReply(
                text="¿Cómo debería quedar? Dímelo y lo corrijo."
            )
        extra = (
            " Es muy sensible: confírmalo dos veces."
            if next_stage == "awaiting_show_reinforced"
            else ""
        )
        return CapabilityReply(
            text=f"Es un recuerdo sensible. ¿Te lo muestro? (sí / no).{extra}"
        )

    async def _handle_correction_content(
        self, session_id: str, selection, text: str
    ) -> CapabilityReply:
        assert selection.chosen_id is not None
        state = await self._service.verify_target(
            selection.chosen_id, selection.chosen_version
        )
        if state != "ok":
            await self._service.cancel_selection(session_id)
            return CapabilityReply(
                text="Ese recuerdo cambió o ya no existe; pídemelo de nuevo."
            )
        try:
            outcome = await self._service.build_correction_from_selection(
                session_id, selection.id, selection.row_version,
                selection.chosen_id, selection.chosen_version, text
            )
        except MemoryConflictError as error:
            # La selección expiró o cambió (o su reserva ya no es la suya): se
            # cancela de forma segura, sin tocar reservas ajenas.
            await self._service.cancel_selection(session_id)
            return CapabilityReply(text=str(error))
        except MemoryError as error:
            # Contenido inválido (credencial/duplicado/vacío): la selección
            # sigue viva; el usuario puede dar otro contenido o cancelar.
            return CapabilityReply(text=f"{error} Dame otro contenido o «cancela».")
        lines = list(outcome.preview_lines)
        lines.append("¿Confirmo la corrección? (sí / no)")
        return CapabilityReply(text="\n".join(lines))

    async def _do_forget(self, session_id: str, selection) -> CapabilityReply:
        assert selection.chosen_id is not None
        assert selection.chosen_version is not None
        # Verificar versión + consumir selección + olvidar, TODO en la
        # operación atómica: forget_one(expected_version, session_id) borra el
        # recuerdo con la versión esperada y consume la selección y su reserva
        # en la MISMA transacción. Versión obsoleta → no toca nada.
        try:
            evidence = await self._service.forget(
                selection.chosen_id, selection.chosen_version,
                session_id=session_id,
            )
        except (MemoryNotFoundError, MemoryConflictError):
            await self._service.cancel_selection(session_id)
            return CapabilityReply(
                text="Ese recuerdo cambió o ya no existe; no toqué nada."
            )
        return CapabilityReply(text="Listo, lo olvidé.", evidence=(evidence,))

    async def _do_show(self, session_id: str, selection) -> CapabilityReply:
        assert selection.chosen_id is not None
        assert selection.chosen_version is not None
        # Lectura versionada: si el recuerdo cambió tras la selección, NO se
        # revela la versión nueva; se exige empezar de nuevo.
        view = await self._service.view_if_version(
            selection.chosen_id, selection.chosen_version
        )
        await self._service.cancel_selection(session_id)
        if view is None:
            return CapabilityReply(text="Ese recuerdo cambió; pídemelo de nuevo.")
        return CapabilityReply(text=f"«{view.content}»")

    # ------------------------------------------------------------------

    async def _save(self, session_id: str, subject: str | None) -> CapabilityReply:
        # Aunque esta se rechace, un «sí» posterior ya no habla de la anterior.
        await self._service.close_confirmation(session_id)
        if not subject:
            return CapabilityReply(
                text="¿Qué exactamente quieres que recuerde?"
            )
        try:
            content = normalize_content(subject)
        except MemoryError:
            return CapabilityReply(text="¿Qué exactamente quieres que recuerde?")
        candidate = MemoryCandidate(
            content=content,
            memory_class=infer_class(content),
            provenance_kind=ProvenanceKind.EXPLICIT_REQUEST,
        )
        try:
            outcome = await self._service.propose(session_id, candidate)
        except PendingProposalExistsError:
            return CapabilityReply(
                text="Ya hay una propuesta pendiente en esta sesión. Dime "
                "«sí» para confirmarla o «no» para descartarla."
            )
        except MemoryError as error:
            return CapabilityReply(text=str(error))
        return self._render_outcome(outcome)

    async def _query(self, subject: str | None) -> CapabilityReply:
        if subject:
            # Tema concreto: recuperación ambiental (lo sensible exige la CLI
            # o una consulta directa confirmada, no un vistazo casual).
            refs = await self._service.resolve(
                subject, allowed=AMBIENT_SENSITIVITIES
            )
            if not refs:
                return CapabilityReply(
                    text=f"No tengo nada guardado sobre «{subject}»."
                )
            lines = [f"Sobre «{subject}» tengo:"]
            lines.extend(f"• {ref.label}" for ref in refs)
            return CapabilityReply(text="\n".join(lines))
        # Inventario seguro por categorías.
        entries = await self._service.inventory()
        if not entries:
            return CapabilityReply(
                text="Todavía no tengo nada tuyo guardado."
            )
        lines = ["Esto es lo que recuerdo de ti, por categoría:"]
        for entry in entries:
            titulos = (
                "; ".join(entry.titles) if entry.titles else "(privado)"
            )
            lines.append(f"• {entry.category.value} ({entry.count}): {titulos}")
        lines.append(
            "Para ver lo privado o sensible, pídemelo directo. ¿Quito o "
            "corrijo algo?"
        )
        return CapabilityReply(text="\n".join(lines))

    async def _confirm(self, session_id: str) -> CapabilityReply:
        try:
            result = await self._service.confirm(session_id)
        except NoPendingProposalError:
            return CapabilityReply(
                text="No hay ninguna propuesta pendiente que confirmar."
            )
        except MemoryError as error:
            return CapabilityReply(text=str(error))
        if result.kind == "reinforced_needed":
            lines = list(result.outcome.preview_lines)
            lines.append(
                "Es un dato sensible: confírmalo una vez más para guardarlo "
                "(«confirmo») o dime «no»."
            )
            return CapabilityReply(text="\n".join(lines))
        # La evidencia respalda la afirmación; la vista puede faltar en una
        # reproducción idempotente (recuerdo olvidado después), y el texto se
        # deriva de la evidencia, no de la vista.
        assert result.evidence is not None
        text = (
            "Listo, lo corregí."
            if result.evidence.action_kind.value == "memory_corrected"
            else "Listo, ya lo recuerdo."
        )
        # El canal lo decide el RESULTADO: `confirm` también puede devolver la
        # evidencia del ledger sin haber ejecutado nada (`replayed`).
        if result.replayed:
            return CapabilityReply(text=text, historical_evidence=(result.evidence,))
        return CapabilityReply(text=text, evidence=(result.evidence,))

    async def _reject(self, session_id: str) -> CapabilityReply:
        try:
            await self._service.reject(session_id)
        except NoPendingProposalError:
            return CapabilityReply(text="No hay ninguna propuesta pendiente.")
        return CapabilityReply(text="Va, no lo guardo.")

    def _render_outcome(self, outcome) -> CapabilityReply:  # noqa: ANN001
        lines = list(outcome.preview_lines)
        lines.append("¿Quieres que lo recuerde? (sí / no)")
        return CapabilityReply(text="\n".join(lines))

    # ------------------------------------------------------------------
    # Relaciones (M2-D1)
    # ------------------------------------------------------------------

    async def handle_link_intent(
        self, session_id: str, peticion: PeticionDeEnlace
    ) -> CapabilityReply | None:
        """Atiende una petición explícita del usuario. Solo crea una PROPUESTA (y
        solo con dos referencias inequívocas y permitidas); el enlace lo crea
        el «sí» posterior.

        None = no responder en local: una AFIRMACIÓN del usuario («lo de X tiene que
        ver con Y») solo interrumpe la conversación si produce una propuesta;
        si no encuentra, es ambigua o no puede proponer, es conversación y la
        atiende el modelo. Una ORDEN siempre recibe respuesta honesta."""
        if self._links is None:  # la conversación no llega aquí sin servicio
            return None
        tipo = peticion.tipo
        if peticion.declarativa:
            reply, propuesta = None, False
            if tipo is TipoPeticionEnlace.RELACIONAR and peticion.a and peticion.b:
                try:
                    reply, propuesta = await self._relate(session_id, peticion.a, peticion.b)
                except MemoryError:
                    reply, propuesta = None, False  # es conversación: la atiende el modelo
            if propuesta:
                return reply
            # Detectada pero sin propuesta: también cierra la ventana del «sí».
            await self._links.discard_replay(session_id)
            return None
        propuesta = False
        if tipo is TipoPeticionEnlace.RELACIONAR and peticion.a and peticion.b:
            try:
                # Solo una ORDEN deja una aclaración con estado (M2-D2); una
                # afirmación ambigua sigue siendo conversación, sin estado.
                reply, propuesta = await self._relate(
                    session_id, peticion.a, peticion.b,
                    tema_si_vacio=not peticion.marcador_fuerte, aclarar=True,
                )
            except MemoryError:
                # Un sobre que no abre entre los candidatos: respuesta segura,
                # sin contenido ni nada confirmable.
                reply, propuesta = CapabilityReply(text=_LINK_READ_ERROR), False
            if reply is None:
                # Solo el marcador coloquial («lo de») y ningún recuerdo en
                # ningún lado: es un tema, no la memoria del usuario. Conversación.
                await self._links.discard_replay(session_id)
                return None
        elif tipo is TipoPeticionEnlace.VARIAS:
            reply = CapabilityReply(text=_LINK_ONE_AT_A_TIME)
        elif tipo is TipoPeticionEnlace.CORTE_AMBIGUO:
            reply = CapabilityReply(text=_LINK_AMBIGUOUS_CUT)
        elif tipo is TipoPeticionEnlace.DESVINCULAR:
            reply = CapabilityReply(text=_LINK_UNLINK)
        else:
            reply = CapabilityReply(text=_LINK_WHICH)
        if not propuesta:
            # Una propuesta ya retira el ledger en su transacción. Cualquier
            # otra respuesta de esta ruta también: un «sí» posterior no debe
            # reproducir la confirmación de otra operación anterior.
            await self._links.discard_replay(session_id)
        if peticion.otras_clausulas:
            return CapabilityReply(
                text=f"{reply.text}\n{_LINK_OTHER_CLAUSES}", evidence=reply.evidence
            )
        return reply

    async def _resolve_side(self, referencia: str) -> list | None:
        """Candidatos PERMITIDOS (P2, puerta en SQL antes del límite) que
        contienen todas las palabras significativas de la referencia. None si
        la referencia no tiene contenido que la identifique."""
        busqueda = terminos_de_busqueda(referencia)
        if not busqueda:
            return None
        return await self._service.resolve(
            busqueda, allowed=LINKABLE_SENSITIVITIES, require_all_terms=True
        )

    async def _relate(
        self, session_id: str, a_text: str, b_text: str, *, tema_si_vacio: bool = False,
        aclarar: bool = False,
    ) -> tuple[CapabilityReply | None, bool]:
        """(respuesta, ¿quedó algo pendiente creado en la transacción que retira
        el ledger: una propuesta o una aclaración?). Respuesta None: ningún
        lado encontró nada y `tema_si_vacio` (solo el marcador coloquial).

        `aclarar` (M2-D2, solo órdenes): con 2 a 5 candidatos en algún lado se
        guarda una aclaración ligada a la sesión para elegir sin repetir la
        orden; sin él (afirmaciones), la aclaración es sin estado, como en
        M2-D1."""
        assert self._links is not None
        lados: list[tuple[str, list]] = []
        for texto in (a_text, b_text):
            refs = await self._resolve_side(texto)
            if refs is None:
                return CapabilityReply(
                    text=f"¿A qué recuerdo te refieres con «{texto}»? Dímelo con "
                    "palabras de ese recuerdo."
                ), False
            lados.append((texto, refs))
        (a_text, a_refs), (b_text, b_refs) = lados
        # Mismo mensaje exista o no un recuerdo privado o muy sensible: nunca
        # se consultó, listó ni descifró.
        if not a_refs and not b_refs:
            if tema_si_vacio:
                return None, False
            return CapabilityReply(
                text=f"No encuentro recuerdos sobre «{a_text}» ni sobre «{b_text}» "
                f"que pueda usar para eso. {_LINK_NOT_FOUND_HINT}"
            ), False
        for texto, refs in lados:
            if not refs:
                return CapabilityReply(
                    text=f"No encuentro un recuerdo sobre «{texto}» que pueda usar "
                    f"para eso. {_LINK_NOT_FOUND_HINT}"
                ), False
        # Nunca se elige: con más de un candidato en cualquier lado se pide
        # detalle, aunque uno de ellos sea el único del otro lado. Solo si los
        # dos lados son el MISMO único recuerdo, no hay nada que relacionar.
        if len(a_refs) > 1 or len(b_refs) > 1:
            if aclarar and len(a_refs) <= LINK_MAX_OPTIONS and len(b_refs) <= LINK_MAX_OPTIONS:
                return await self._begin_clarification(
                    session_id, ((a_text, a_refs), (b_text, b_refs)))
            return self._render_link_ambiguity(((a_text, a_refs), (b_text, b_refs))), False
        if a_refs[0].id == b_refs[0].id:
            return CapabilityReply(text=_LINK_SAME), False
        try:
            outcome = await self._links.propose(session_id, a_refs[0].id, b_refs[0].id)
        except DuplicateLinkError:
            return await self._duplicate(session_id, a_refs[0].id, b_refs[0].id)
        except MemoryError as error:
            return self._link_proposal_error(error), False
        return self._render_link_preview(outcome, reconfirm=False), True

    async def _duplicate(
        self, session_id: str, a_id: str, b_id: str, *,
        consuming: ClarificationConsumption | None = None,
    ) -> tuple[CapabilityReply, bool]:
        """El par ya tiene un enlace activo. Si sigue vigente, no hay nada que
        hacer. Si quedó desactualizado (un extremo cambió), M2-C ya no lo
        sigue: decir «ya están relacionados» sería falso, así que se propone
        reconfirmarlo con las versiones vigentes (la misma operación de la
        CLI, con la misma confirmación). Con `consuming` (M2-D2) la
        reconfirmación consume la aclaración en su transacción; si la
        aclaración ya no es la leída, la excepción la atiende quien consume."""
        assert self._links is not None
        view = await self._links.active_link_between(a_id, b_id)
        if view is not None and view.vigente:
            return CapabilityReply(
                text="Esos dos recuerdos ya están relacionados; no hay nada que confirmar."
            ), False
        if view is None:
            return CapabilityReply(
                text="Esa relación cambió mientras la revisaba; pídemelo otra vez."
            ), False
        if view.motivo == "carga_discordante":
            return CapabilityReply(
                text="Esos dos recuerdos ya tienen una relación que no puedo "
                "comprobar; no cambié nada."
            ), False
        try:
            outcome = await self._links.propose_reconfirmation(
                session_id, view.link_id, consuming=consuming)
        except (ClarificationGoneError, ClarificationChangedError):
            raise
        except MemoryError as error:
            return self._link_proposal_error(error), False
        return self._render_link_preview(outcome, reconfirm=True), True

    @staticmethod
    def _link_proposal_error(error: MemoryError) -> CapabilityReply:
        """Texto honesto para un fallo al PROPONER. Ningún caso deja nada
        confirmable (la reserva y la inserción son una sola transacción)."""
        if isinstance(error, SelfLinkError):
            return CapabilityReply(text=_LINK_SAME)
        if isinstance(error, LinkEndpointUnavailableError):
            return CapabilityReply(text=ENDPOINT_UNAVAILABLE_MESSAGE)
        if isinstance(error, PendingProposalExistsError):
            return CapabilityReply(
                text="Ya hay algo pendiente en esta sesión; resuélvelo antes."
            )
        if isinstance(error, ProposalRateLimitedError):
            return CapabilityReply(text=_LINK_RATE_LIMITED)
        if isinstance(error, LinkNotFoundError):
            return CapabilityReply(text="Esa relación ya no existe; no cambié nada.")
        if isinstance(error, LinkIntegrityError):
            return CapabilityReply(text="No pude comprobar esa relación; no cambié nada.")
        if isinstance(error, MemoryConflictError):
            return CapabilityReply(text=str(error))
        raise error

    @staticmethod
    def _render_link_preview(outcome, *, reconfirm: bool) -> CapabilityReply:  # noqa: ANN001
        """Vista previa para la conversación: los dos recuerdos (el contenido
        que validó el servicio), sin ids ni etiquetas técnicas, qué significa
        relacionarlos y la pregunta."""
        cabecera = _LINK_RECONFIRM if reconfirm else _LINK_PROPOSE
        extremos = (
            [f"• «{contenido}»" for contenido in outcome.contents]
            if outcome.contents else list(outcome.preview_lines)
        )
        lines = [cabecera, *extremos, LINK_MEANING_LINE, LINK_QUESTION]
        return CapabilityReply(text="\n".join(lines))

    @staticmethod
    def _render_link_ambiguity(lados) -> CapabilityReply:  # noqa: ANN001
        """Aclaración ACOTADA y SIN estado, solo con candidatos permitidos: la
        de una afirmación ambigua o la de un lado con más de 5 candidatos (no
        se listan: listar las más recientes sería elegir por recencia). Una
        ORDEN con 2 a 5 por lado guarda la aclaración ligada a la sesión
        (M2-D2, `_begin_clarification`)."""
        lines: list[str] = []
        for texto, refs in lados:
            if len(refs) > LINK_MAX_OPTIONS:
                lines.append(
                    f"Tengo muchos recuerdos que encajan con «{texto}»; dímelo con "
                    "más detalle."
                )
            elif len(refs) > 1:
                lines.append(f"Tengo varios recuerdos que encajan con «{texto}»:")
                lines.extend(f"• {ref.label}" for ref in refs)
        lines.append(
            "No elijo por ti. Pídemelo otra vez con más detalle de cuál quieres, "
            "por ejemplo con otra palabra de ese recuerdo. (Todavía no puedo "
            "tomar la elección por número.)"
        )
        return CapabilityReply(text="\n".join(lines))

    async def _link_followup(self, session_id: str, text: str) -> CapabilityReply:
        assert self._links is not None
        # Clasificación cerrada del mensaje COMPLETO, propia de esta ruta: el
        # helper compartido acepta «sí, no» o «¿sí?» mirando solo la primera
        # palabra normalizada, y aquí un sí que no es inequívoco no activa.
        respuesta = clasificar_respuesta(text)
        if respuesta is RespuestaAPropuesta.CONFIRMAR:
            return await self._confirm_link(session_id)
        if respuesta is RespuestaAPropuesta.RECHAZAR:
            # M2-E: rechazar y silenciar van en la MISMA puerta que protege la
            # comprobación tardía y la creación de sugerencias, así que una
            # respuesta en vuelo no puede colarse entre las dos. La
            # procedencia sale del sobre autenticado de la propuesta que de
            # verdad se borró: rechazar un enlace que el usuario pidió no silencia.
            async with self._silencio.puerta(self._owner, session_id):

                async def silenciar_si_venia_del_modelo(
                    procedencia: ProvenanceKind | None,
                ) -> None:
                    if procedencia is ProvenanceKind.LLM_SUGGESTED:
                        await self._silencio.silenciar_bajo_puerta(
                            self._owner, session_id)

                # El silencio va DENTRO del trabajo que consuma el borrado: si
                # cancelan el turno cuando la transacción ya confirmó, el
                # rechazo no queda consumado sin su silencio (y la cancelación
                # se propaga después, con la puerta ya libre). Por eso el
                # ayudante llama a `silenciar_bajo_puerta`, que NO toma el
                # candado: tomarlo aquí bloquearía a la tarea interna contra
                # la puerta que sostiene la externa.
                rechazada, _ = await self._links.reject_detallado(
                    session_id, al_borrar=silenciar_si_venia_del_modelo)
            if rechazada:
                return CapabilityReply(text="Va, no los relaciono.")
            return CapabilityReply(text="No hay ninguna propuesta pendiente.")
        # Ni sí ni no inequívocos, u otro texto: no se activa ni se descarta.
        # Se vuelve a mostrar lo que un «sí» confirmaría, releído y verificado
        # (nunca una versión distinta de la sellada), sin proponer de nuevo,
        # sin evento de propuesta mostrada y sin renovar el TTL.
        try:
            outcome = await self._links.pending_outcome(session_id)
        except LinkIntegrityError:
            await self._links.reject(session_id)
            return CapabilityReply(text=_LINK_UNVERIFIABLE)
        except (LinkEndpointUnavailableError, MemoryConflictError):
            await self._links.reject(session_id)
            return CapabilityReply(text=_LINK_CHANGED)
        if outcome is None:
            return CapabilityReply(text=_LINK_EXPIRED)
        vista = self._render_link_preview(outcome, reconfirm=outcome.reconfirms is not None)
        cabecera = (
            _LINK_UNCLEAR_HEAD if respuesta is RespuestaAPropuesta.ACLARAR
            else _LINK_PENDING_HEAD
        )
        return CapabilityReply(text=f"{cabecera}\n{vista.text}")

    # ------------------------------------------------------------------
    # Aclaración ligada a la sesión (M2-D2)
    # ------------------------------------------------------------------

    async def _begin_clarification(
        self, session_id: str, lados: tuple[tuple[str, list], tuple[str, list]]
    ) -> tuple[CapabilityReply, bool]:
        """Guarda la lista de cada lado (id + versión, en el orden mostrado) y
        muestra SOLO la del primer lado con varios candidatos. Las etiquetas
        son las que `resolve` abrió bajo la puerta, de esa misma versión.
        Elegir no crea nada: después viene la propuesta de siempre."""
        assert self._links is not None
        sides = (
            tuple((ref.id, ref.row_version) for ref in lados[0][1]),
            tuple((ref.id, ref.row_version) for ref in lados[1][1]),
        )
        try:
            state = await self._links.begin_clarification(session_id, sides)
        except MemoryError as error:
            return self._link_proposal_error(error), False
        assert state.envelope is not None
        pendiente = state.envelope.pendiente
        texto, refs = lados[pendiente]
        lines = [f"Tengo varios recuerdos que encajan con «{texto}»:"]
        lines += [f"{i}. «{ref.label}»" for i, ref in enumerate(refs, start=1)]
        lines.append(_CLAR_HOW)
        if pendiente == 0 and len(lados[1][1]) > 1:
            lines.append(_CLAR_NEXT_SIDE_NOTE)
        return CapabilityReply(text="\n".join(lines)), True

    async def _clarification_followup(
        self, session_id: str, state: ClarificationState, text: str
    ) -> CapabilityReply:
        """Respuesta del usuario con una aclaración vigente. Solo un ordinal dentro
        de rango o una palabra con exactamente una coincidencia entre los
        mostrados eligen; nada distinto cambia el estado ni renueva el
        vencimiento. Una orden nueva de relacionar la sustituye. Nunca
        devuelve None (esta rama la atiende siempre en local)."""
        assert self._links is not None
        if state.envelope is None:
            return await self._cancel_with(session_id, state, _CLAR_UNVERIFIABLE)
        peticion = detectar_enlace(text)
        if (
            peticion is not None and peticion.tipo is TipoPeticionEnlace.RELACIONAR
            and not peticion.declarativa and peticion.a and peticion.b
        ):
            return await self._replace_clarification(session_id, state, peticion)
        n = len(state.envelope.sides[state.envelope.pendiente].candidates)
        eleccion = interpretar_eleccion(text, n)
        tipo = eleccion.tipo
        if tipo is TipoEleccion.CANCELAR:
            return await self._cancel_with(session_id, state, _CLAR_CANCELLED)
        if tipo is TipoEleccion.ORDINAL and eleccion.posicion is not None:
            return await self._choose(session_id, state, eleccion.posicion)
        if tipo is TipoEleccion.PALABRA and eleccion.referencia:
            return await self._choose_by_word(session_id, state, eleccion.referencia)
        cabecera = {
            TipoEleccion.CONFIRMAR: _CLAR_PREMATURE,
            TipoEleccion.DELEGAR: _CLAR_DELEGATE,
            TipoEleccion.AMBIGUA: _CLAR_AMBIGUOUS,
            TipoEleccion.FUERA_DE_RANGO: f"Elige un número entre 1 y {n}.",
        }.get(tipo)
        return await self._relist(session_id, state, cabecera)

    async def _choose(
        self, session_id: str, state: ClarificationState, posicion: int
    ) -> CapabilityReply:
        assert self._links is not None
        choice = await self._links.choose_in_clarification(session_id, state, posicion)
        if choice.kind == "advanced" and choice.state is not None:
            return await self._relist(
                session_id, choice.state, None, titulo=f"Va. Ahora {_CLAR_SIDE[1]}:")
        if choice.kind == "complete":
            return await self._propose_from_clarification(session_id, choice)
        if choice.kind == "candidate_changed":
            return await self._cancel_with(session_id, state, _CLAR_CHANGED)
        if choice.kind == "candidate_unavailable":
            return await self._cancel_with(session_id, state, _CLAR_UNAVAILABLE)
        return await self._after_lost_race(session_id)  # 'gone' | 'changed'

    async def _choose_by_word(
        self, session_id: str, state: ClarificationState, referencia: str
    ) -> CapabilityReply:
        """La referencia YA aceptada por la gramática se busca solo entre los
        candidatos mostrados del lado pendiente (en SQL, con la puerta y todas
        las palabras). Cero o varias coincidencias no cambian nada."""
        assert state.envelope is not None
        terminos = terminos_de_busqueda(referencia)
        if not terminos:
            return await self._relist(session_id, state, _CLAR_AMBIGUOUS)
        lado = state.envelope.sides[state.envelope.pendiente]
        sellados = {c.id: c.v for c in lado.candidates}
        refs = await self._service.resolve(
            terminos, allowed=LINKABLE_SENSITIVITIES, require_all_terms=True,
            within_ids=tuple(sellados),
        )
        if any(ref.row_version != sellados.get(ref.id) for ref in refs):
            return await self._cancel_with(session_id, state, _CLAR_CHANGED)
        if not refs:
            return await self._relist(
                session_id, state, f"Ninguno de los que te mostré lleva «{referencia}».")
        if len(refs) > 1:
            return await self._relist(
                session_id, state,
                f"Más de uno de los que te mostré lleva «{referencia}»; dime el número.")
        posicion = [c.id for c in lado.candidates].index(refs[0].id) + 1
        return await self._choose(session_id, state, posicion)

    async def _propose_from_clarification(
        self, session_id: str, choice: ClarificationChoice
    ) -> CapabilityReply:
        """Los dos lados quedaron con un candidato: la propuesta de siempre,
        consumiendo la aclaración en su misma transacción. Si la transacción
        falla, el servicio la deshace (la aclaración sigue igual) y aquí se
        decide cancelarla, condicionado a id + versión."""
        assert self._links is not None and choice.consumption is not None
        consumo = choice.consumption
        state = consumo.state
        (a_id, _), (b_id, _) = consumo.a, consumo.b
        if a_id == b_id:
            return await self._cancel_with(session_id, state, _LINK_SAME)
        try:
            outcome = await self._links.propose(session_id, a_id, b_id, consuming=consumo)
        except DuplicateLinkError:
            try:
                reply, creada = await self._duplicate(session_id, a_id, b_id, consuming=consumo)
            except (ClarificationGoneError, ClarificationChangedError):
                return await self._after_lost_race(session_id)
            if creada:
                return reply
            return await self._cancel_with(session_id, state, reply.text)
        except (ClarificationGoneError, ClarificationChangedError):
            return await self._after_lost_race(session_id)
        except MemoryError as error:
            return await self._cancel_with(session_id, state, self._clarification_error_text(error))
        return self._render_link_preview(outcome, reconfirm=False)

    def _clarification_error_text(self, error: MemoryError) -> str:
        """El mismo aviso que al elegir en un lado intermedio: un recuerdo de
        la lista (elegido, fijo o no elegido) cambió o ya no está disponible
        desde que el usuario lo vio. No disponible y no permitido, indistinguibles."""
        if isinstance(error, LinkEndpointUnavailableError):
            return _CLAR_UNAVAILABLE
        if isinstance(error, MemoryConflictError):
            return _CLAR_CHANGED
        try:
            return self._link_proposal_error(error).text
        except MemoryError:
            return _LINK_READ_ERROR  # un sobre que no abre: sin contenido ni detalle

    async def _replace_clarification(
        self, session_id: str, state: ClarificationState, peticion: PeticionDeEnlace
    ) -> CapabilityReply:
        """Una orden nueva de relacionar sustituye la aclaración: primero se
        cancela la leída (id + versión); si esa cancelación pierde la carrera,
        no se sigue como si hubiera ganado. Son dos transacciones: si entre
        ellas otra cosa ocupa la sesión, la respuesta es la de siempre («Ya
        hay algo pendiente…»)."""
        assert self._links is not None and peticion.a and peticion.b
        if not await self._links.cancel_clarification(session_id, state):
            return await self._after_lost_race(session_id)
        try:
            reply, creada = await self._relate(
                session_id, peticion.a, peticion.b, tema_si_vacio=False, aclarar=True)
        except MemoryError:
            reply, creada = CapabilityReply(text=_LINK_READ_ERROR), False
        if reply is None:  # no ocurre sin `tema_si_vacio`; nunca se devuelve None
            reply = CapabilityReply(text=_LINK_WHICH)
        if not creada:
            await self._links.discard_replay(session_id)
        if peticion.otras_clausulas:
            return CapabilityReply(text=f"{reply.text}\n{_LINK_OTHER_CLAUSES}", evidence=reply.evidence)
        return reply

    async def _relist(
        self, session_id: str, state: ClarificationState, cabecera: str | None, *,
        titulo: str | None = None, revalidar: bool = True,
    ) -> CapabilityReply:
        """Vuelve a mostrar la lista del lado pendiente, releída con la versión
        que el usuario vio y la puerta comprobada antes de descifrar. Si algo cambió
        o ya no está disponible, se cancela (id + versión) con texto honesto:
        nunca se muestra otra versión.

        Antes de descifrar nada se relee la aclaración: si otro turno la
        adelantó, la sustituyó o la canceló entre el principio de este turno y
        ahora, mostrar la lista de `state` enseñaría un lado que ya no es el
        pendiente. `revalidar=False` lo usa quien acaba de leerla (evita releer
        dos veces y la recursión con `_after_lost_race`). Esto acota la ventana,
        no la elimina: entre esta relectura y el envío del texto no hay más
        espera, pero fuera de las intercalaciones probadas no está demostrado."""
        assert self._links is not None and state.envelope is not None
        if revalidar:
            actual = await self._links.clarification_of(session_id)
            if (actual is None or not actual.vigente
                    or actual.clarification_id != state.clarification_id
                    or actual.row_version != state.row_version):
                return await self._after_lost_race(session_id)
        pendiente = state.envelope.pendiente
        try:
            etiquetas = await self._links.clarification_labels(state, pendiente)
        except LinkEndpointUnavailableError:
            return await self._cancel_with(session_id, state, _CLAR_UNAVAILABLE)
        except MemoryConflictError:
            return await self._cancel_with(session_id, state, _CLAR_CHANGED)
        except MemoryError:
            return await self._cancel_with(session_id, state, _CLAR_UNVERIFIABLE)
        lines = [cabecera] if cabecera else []
        lines.append(titulo or f"Sigue pendiente elegir {_CLAR_SIDE[pendiente]}:")
        lines += [f"{i}. «{etiqueta}»" for i, etiqueta in enumerate(etiquetas, start=1)]
        lines.append(_CLAR_ANSWER)
        return CapabilityReply(text="\n".join(lines))

    async def _cancel_with(
        self, session_id: str, state: ClarificationState, texto: str
    ) -> CapabilityReply:
        """Cancela la aclaración TAL COMO SE LEYÓ (id + versión) y responde
        `texto`. Si otro turno la cambió antes, no toca su estado."""
        assert self._links is not None
        if await self._links.cancel_clarification(session_id, state):
            return CapabilityReply(text=texto)
        return await self._after_lost_race(session_id)

    async def _after_lost_race(self, session_id: str) -> CapabilityReply:
        """Otro turno cambió la aclaración primero: nada de lo pedido se hizo.
        Si sigue pendiente, se muestra lo vigente; si no, se dice."""
        assert self._links is not None
        actual = await self._links.clarification_of(session_id)
        if actual is not None and actual.vigente and actual.envelope is not None:
            return await self._relist(session_id, actual, _CLAR_CONCURRENT, revalidar=False)
        return CapabilityReply(text=_CLAR_GONE)

    async def _confirm_link(self, session_id: str) -> CapabilityReply:
        """Confirma EXACTAMENTE la propuesta sellada de esta sesión (ids y
        versiones que el usuario vio). Solo una activación real emite evidencia."""
        assert self._links is not None
        result = await self._links.confirm(session_id)
        if result.evidence is not None:
            if result.estado_posterior == "retirado":
                text = (
                    "Los relacioné, pero uno de los dos recuerdos se olvidó justo "
                    "después, así que la relación ya no existe."
                )
            elif result.estado_posterior == "desactualizado":
                text = (
                    "Los relacioné, pero uno de los dos recuerdos cambió justo "
                    "después: la relación queda desactualizada y no se usará "
                    "hasta reconfirmarla (pídemelo otra vez y te la propongo)."
                )
            else:
                text = "Listo, quedaron relacionados."
            return CapabilityReply(text=text, evidence=(result.evidence,))
        if result.kind == "no_proposal":
            # No hubo nada que confirmar en ESTE turno. Puede ser que otro
            # turno de la misma sesión acabara de confirmarlo: entonces se
            # recuerda lo que sí ocurrió, en vez de responder «no hay ninguna
            # propuesta pendiente» —cierto, pero poco informativo—. Si este
            # turno llegó a leer una propuesta, se exige que el registro sea
            # el de ESA: uno antiguo no puede enmascarar otro resultado.
            recuerdo = await self.handle_link_confirmation_replay(
                session_id, attempted_proposal_id=result.attempted_proposal_id)
            if recuerdo is not None:
                return recuerdo
        if result.kind in _LINK_DISCARD_KINDS:
            await self._links.reject(session_id)
            return CapabilityReply(text=_LINK_UNVERIFIABLE)
        return CapabilityReply(text=_LINK_CONFIRM_TEXT.get(result.kind, _LINK_UNVERIFIABLE))

    @staticmethod
    def _matches(tokens: list[str], words: frozenset[str]) -> bool:
        return 0 < len(tokens) <= 2 and tokens[0] in words
