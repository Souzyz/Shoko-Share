"""Configuración central de ASUNA (Pydantic Settings).

Precedencia, de mayor a menor: argumentos de construcción → variables de
entorno (`ASUNA_*`) → archivo `.env` → `defaults.yaml` → valores por defecto
declarados en los modelos. Ningún otro módulo debe leer variables de entorno
ni archivos de configuración por su cuenta.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    field_validator,
    model_validator,
)
from pydantic.fields import FieldInfo
from pydantic_settings import (
    BaseSettings,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
)

from asuna.config.simple_yaml import load_simple_yaml
from asuna.config.voice import VoiceSettings
from asuna.config.web import WebSettings
from asuna.config.pdf import PdfSettings
from asuna.config.routine import RoutineSettings
from asuna.config.notion import NotionSettings
from asuna.config.actions_local import LocalActionsSettings
from asuna.config.worker_vm import WorkerVMSettings
from asuna.config.agenda import AgendaSettings
from asuna.config.hands import HandsSettings
from asuna.config.glasses import GlassesSettings
from asuna.config.shared_memory import SharedMemorySettings

# Ruta del archivo de defaults empaquetado. Derivada del propio paquete con
# pathlib: válida en Windows y en Linux sin rutas absolutas en código.
DEFAULTS_FILE: Path = Path(__file__).resolve().parent / "defaults.yaml"


class _StrictModel(BaseModel):
    """Base de los grupos de configuración: toda clave desconocida (typo en
    defaults.yaml, .env o entorno) es un error de validación, nunca se ignora."""

    model_config = ConfigDict(extra="forbid")


class IdentitySettings(_StrictModel):
    """Identidad del dueño de los datos. `owner_id` acota toda la memoria;
    JAMÁS proviene del modelo ni del texto del usuario."""

    owner_id: str = Field(default="max", min_length=1)


class PathsSettings(_StrictModel):
    """Rutas base. `data_dir` es relativa al directorio de trabajo salvo que
    la configuración indique una ruta absoluta."""

    data_dir: Path = Path("data")
    persona_dir: Path = Path("persona")

    @property
    def db_file(self) -> Path:
        return self.data_dir / "asuna.db"

    @property
    def log_dir(self) -> Path:
        return self.data_dir / "logs"


class TtlSettings(_StrictModel):
    """TTLs normativos del documento de arquitectura (decisión 7)."""

    working_memory_hours: int = Field(default=36, gt=0)
    daily_memory_days: int = Field(default=10, gt=0)
    pending_action_minutes: int = Field(default=10, gt=0)
    calendar_cache_minutes: int = Field(default=30, gt=0)


class BudgetSettings(_StrictModel):
    """Límites de gasto del gateway LLM, en pesos mexicanos."""

    # Todo lo que cobra: el modelo de lenguaje y la voz de Fish Audio.
    monthly_limit_mxn: float = Field(default=400.0, gt=0)
    # Sin valor propio es la décima parte del mes: basta cambiar UNA cifra, y
    # un error que repita llamadas no se acaba el mes completo en un día.
    daily_limit_mxn: float | None = Field(default=None, gt=0)
    warn_ratio: float = Field(default=0.8, gt=0, le=1)

    @model_validator(mode="after")
    def _derive_daily_limit(self) -> "BudgetSettings":
        if self.daily_limit_mxn is None:
            self.daily_limit_mxn = self.monthly_limit_mxn / 10
        return self


class MemorySettings(_StrictModel):
    """Límites de la memoria working y de su bloque de contexto."""

    max_working_content_chars: int = Field(default=4000, gt=0)
    max_context_chars: int = Field(default=6000, gt=0)


class SessionSettings(_StrictModel):
    """Límites de la sesión persistente: cuántos turnos recientes se
    conservan y tamaños máximos de turno y de resumen."""

    max_recent_turns: int = Field(default=20, ge=2)
    max_turn_chars: int = Field(default=8000, gt=0)
    max_summary_chars: int = Field(default=12000, gt=0)

    @field_validator("max_recent_turns")
    @classmethod
    def _must_be_even(cls, value: int) -> int:
        # Un intercambio son dos turnos: el límite debe ser par para no
        # partir pares user/assistant.
        if value % 2 != 0:
            raise ValueError("max_recent_turns debe ser par (y al menos 2)")
        return value


class LoggingSettings(_StrictModel):
    """Parámetros de los logs rotativos estructurados."""

    level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    max_bytes: int = Field(default=1_000_000, gt=0)
    backup_count: int = Field(default=5, ge=1)


class LlmSettings(_StrictModel):
    """Selección y parámetros del proveedor LLM activo."""

    provider: Literal["fake", "openai", "gemini", "local"] = "fake"
    # Snapshot por defecto para comportamiento reproducible; configurable
    # sin tocar código. El núcleo no conoce este nombre: solo el adaptador.
    model: str = Field(default="gpt-5.4-mini-2026-03-17", min_length=1)
    # Escalones (`llm/routing.py`), del mismo proveedor: con `hard_model`, lo
    # difícil y las fotos van con él; con `best_model`, lo que se pida con el mejor.
    hard_model: str | None = Field(default=None, min_length=1)
    best_model: str | None = Field(default=None, min_length=1)
    api_key: SecretStr | None = None
    timeout_s: float = Field(default=30.0, gt=0)

    @model_validator(mode="after")
    def _escalones_completos(self) -> LlmSettings:
        if self.best_model is not None and self.hard_model is None:
            raise ValueError("best_model necesita hard_model: falta el escalón de en medio")
        if self.hard_model is not None and self.provider == "local":
            raise ValueError("hard_model no aplica al proveedor local, que tiene un solo modelo")
        return self


# Hosts aceptados para el runtime local. Decisión de seguridad del usuario:
# Persona, memoria y conversaciones jamás deben salir hacia una dirección
# LAN o remota por una mala configuración; una futura conexión remota
# requerirá una decisión explícita suya (y un cambio aquí, no un override).
from asuna.llm.loopback import (  # noqa: E402 - perímetro único, sin ciclos
    LOOPBACK_HOSTS,
    LoopbackError,
    validate_loopback_url,
)
from asuna.llm.tokens import (  # noqa: E402 - estimación declarada (RV-3)
    CHARS_PER_TOKEN_TEXT,
    MARGIN,
    estimate_budget_tokens,
    estimated_capacity_chars,
)

_LOOPBACK_HOSTS = LOOPBACK_HOSTS  # compatibilidad

# Duraciones que entiende el runtime (subconjunto conservador): "-1"
# (permanente), "0" (descargar al terminar) o un entero con unidad s/m/h.
_KEEP_ALIVE_RE = re.compile(r"^(-1|0|\d+[smh])$")


# Estimación DECLARADA (no garantía) de tokens: ver `asuna.llm.tokens`.
# La configuración solo comprueba que el presupuesto de texto natural en
# caracteres, más la plantilla por mensaje y una herramienta, cabe en
# `num_ctx − max_response_tokens` con margen. El conteo verificable lo
# reporta el runtime por petición y el proveedor rechaza antes de enviar lo
# que no cabe (contenido denso, más mensajes de los supuestos).
CHARS_PER_TOKEN_CONSERVATIVE = int(CHARS_PER_TOKEN_TEXT)  # compatibilidad
# Mensajes máximos que el ensamblador emite con los límites por defecto:
# historial (max_recent_turns) + datos de referencia + mensaje actual.
MAX_PROMPT_MESSAGES_ASSUMED = 22

LocalProfileName = Literal["ligero", "calidad", "personalizado"]


class LocalProfile(_StrictModel):
    """Perfil TIPADO del cerebro local (CL-2): todo parámetro es explícito y
    acotado; no existe selección automática opaca. `num_ctx` es la ventana
    que se pide al runtime; el presupuesto de contexto en caracteres de
    `ConversationSettings` debe caber en ella (ver `input_capacity_chars`).

    Presupuestos realistas para una GPU de 8 GB: los perfiles del catálogo
    piden 8192 de contexto; ventanas mayores pueden forzar offload a CPU y
    solo se validan con medición real (CL-5), nunca por promesa."""

    model: str = Field(min_length=1)
    num_ctx: int = Field(ge=2048, le=32768)
    connect_timeout_s: float = Field(gt=0, le=60)
    generation_timeout_s: float = Field(gt=0, le=900)
    keep_alive: str
    temperature: float = Field(ge=0.0, le=2.0)
    top_p: float = Field(gt=0.0, le=1.0)
    top_k: int = Field(ge=0, le=500)
    repeat_penalty: float = Field(ge=0.5, le=2.0)
    seed: int | None = Field(default=None, ge=0)
    # Modo de razonamiento (apagado por latencia y privacidad).
    think: bool = False
    max_response_tokens: int = Field(ge=16, le=4096)
    max_response_chars: int = Field(ge=64, le=20000)
    tool_policy: Literal["none", "suggest_memory_only"] = "suggest_memory_only"
    # Imágenes: apagadas por política; el adaptador no las envía.
    images: bool = False

    @field_validator("keep_alive")
    @classmethod
    def _keep_alive_format(cls, value: str) -> str:
        if _KEEP_ALIVE_RE.match(value) is None:
            raise ValueError(
                f"keep_alive inválido: {value!r}; se espera '-1', '0' o un "
                "entero con unidad s/m/h (p. ej. '10m')."
            )
        return value

    @field_validator("images")
    @classmethod
    def _images_off(cls, value: bool) -> bool:
        if value:
            raise ValueError(
                "images=true no está soportado: la política de imágenes del "
                "cerebro local está apagada en esta etapa."
            )
        return value

    @model_validator(mode="after")
    def _response_fits_in_window(self) -> "LocalProfile":
        if self.max_response_tokens >= self.num_ctx:
            raise ValueError(
                f"max_response_tokens ({self.max_response_tokens}) debe ser "
                f"menor que num_ctx ({self.num_ctx})."
            )
        return self

    def estimated_input_capacity_chars(
        self, *, max_messages: int = MAX_PROMPT_MESSAGES_ASSUMED, tools: int = 1
    ) -> int:
        """ESTIMACIÓN (no garantía) de caracteres de texto natural que caben
        en `num_ctx − max_response_tokens` con la plantilla de `max_messages`
        mensajes, `tools` herramientas y el margen declarado en
        `asuna.llm.tokens`. Contenido denso o emojis ocupan más y los detecta
        el preflight del proveedor por petición."""
        return estimated_capacity_chars(
            self.num_ctx - self.max_response_tokens,
            max_messages=max_messages, tools=tools,
        )

    def input_capacity_chars(self) -> int:  # compatibilidad
        return self.estimated_input_capacity_chars()

    def generation_options(self) -> dict[str, int | float]:
        """Opciones que viajan en `options` de la API nativa."""
        options: dict[str, int | float] = {
            "num_ctx": self.num_ctx,
            "temperature": self.temperature,
            "top_p": self.top_p,
            "top_k": self.top_k,
            "repeat_penalty": self.repeat_penalty,
        }
        if self.seed is not None:
            options["seed"] = self.seed
        return options


_GENERATION_DEFAULTS: dict[str, float | int] = {
    "temperature": 0.7,
    "top_p": 0.9,
    "top_k": 40,
    "repeat_penalty": 1.1,
}

# Catálogo cerrado. `ligero` es el modo soportado (modelo instalado en el
# equipo de referencia); `calidad` queda PREPARADO para qwen3.5:9b sin
# descargarlo ni validarlo: sus valores son candidatos hasta medirse.
LOCAL_PROFILES: dict[str, LocalProfile] = {
    "ligero": LocalProfile(
        model="qwen3.5:4b", num_ctx=8192, connect_timeout_s=5.0,
        generation_timeout_s=120.0, keep_alive="10m", think=False,
        max_response_tokens=512, max_response_chars=4000,
        **_GENERATION_DEFAULTS,
    ),
    "calidad": LocalProfile(
        model="qwen3.5:9b", num_ctx=8192, connect_timeout_s=5.0,
        generation_timeout_s=180.0, keep_alive="10m", think=False,
        max_response_tokens=768, max_response_chars=6000,
        **_GENERATION_DEFAULTS,
    ),
}

_LEGACY_LOCAL_KEYS = ("model", "timeout_s", "think", "keep_alive")


class LocalSettings(_StrictModel):
    """Proveedor local: runtime de inferencia en loopback (p. ej. Ollama
    mediante su API nativa HTTP). Sin clave de API: no hay secretos aquí.

    Perfiles (CL-2): `perfil` elige una entrada del catálogo (`ligero`,
    `calidad`) o `personalizado`. Con `personalizado`, el perfil sale del
    bloque `personalizado` o, si falta, de las claves legadas (`model`,
    `timeout_s`, `think`, `keep_alive`) con parámetros de generación por
    defecto. Con un perfil de catálogo, las claves legadas NO se consultan y
    cambiarlas es un error: nada se ignora en silencio. El fallback solo
    existe si `fallback_model` se configura explícitamente."""

    perfil: LocalProfileName = "personalizado"  # defaults.yaml fija «ligero»
    personalizado: LocalProfile | None = None
    fallback_model: str | None = Field(default=None, min_length=1)
    base_url: str = "http://127.0.0.1:11434"
    # Claves legadas (compatibilidad): solo alimentan `personalizado`.
    model: str = Field(default="qwen3.5:4b", min_length=1)
    timeout_s: float = Field(default=120.0, gt=0)
    # Modo de razonamiento del modelo (apagado: latencia y privacidad).
    think: bool = False
    # Streaming (CL-3b) = transporte incremental hacia un búfer validado
    # completo antes de mostrar nada (sin «primer token» en la UI). Con
    # True, el plazo de generación se aplica a cada fragmento.
    stream: bool = False
    # Cuánto mantiene el runtime el modelo cargado tras cada petición.
    keep_alive: str = Field(default="10m")

    def effective_profile(self) -> LocalProfile:
        """Perfil realmente aplicado: determinista y visible (CLI `/status`)."""
        if self.perfil in LOCAL_PROFILES:
            return LOCAL_PROFILES[self.perfil]
        if self.personalizado is not None:
            return self.personalizado
        return LocalProfile(
            model=self.model, num_ctx=8192, connect_timeout_s=5.0,
            generation_timeout_s=self.timeout_s, keep_alive=self.keep_alive,
            think=self.think, max_response_tokens=512,
            max_response_chars=4000, **_GENERATION_DEFAULTS,
        )

    @model_validator(mode="after")
    def _profile_coherence(self) -> "LocalSettings":
        if self.perfil in LOCAL_PROFILES:
            fields = type(self).model_fields
            changed = [
                key for key in _LEGACY_LOCAL_KEYS
                if getattr(self, key) != fields[key].default
            ]
            if changed:
                raise ValueError(
                    f"local.perfil={self.perfil!r} fija {', '.join(changed)} "
                    "desde el catálogo: esos valores legados no se consultan "
                    "y no se ignoran en silencio. Para cambiarlos usa "
                    "local.perfil=personalizado."
                )
            if self.personalizado is not None:
                raise ValueError(
                    "local.personalizado solo se admite con "
                    "local.perfil=personalizado."
                )
        try:
            profile = self.effective_profile()
        except ValueError as error:
            raise ValueError(f"local: perfil personalizado inválido: {error}") from error
        if self.fallback_model is not None and self.fallback_model == profile.model:
            raise ValueError(
                "local.fallback_model debe ser un modelo distinto del perfil "
                f"activo ({profile.model!r}); sin fallback, déjalo vacío."
            )
        return self

    @field_validator("base_url")
    @classmethod
    def _loopback_only(cls, value: str) -> str:
        value = value.strip()
        rejection = ValueError(
            f"local.base_url inválida: {value!r}. Solo se aceptan endpoints "
            "loopback (http(s)://127.0.0.1, localhost o ::1, con puerto "
            "opcional y sin ruta, credenciales, query ni fragmento): la "
            "Persona, la memoria y las conversaciones no deben salir hacia "
            "una dirección LAN o remota por una mala configuración."
        )
        # Definición única del perímetro (léxica, sin DNS): asuna.llm.loopback.
        try:
            return validate_loopback_url(value)
        except LoopbackError as error:
            raise rejection from error

    @field_validator("keep_alive")
    @classmethod
    def _keep_alive_format(cls, value: str) -> str:
        if _KEEP_ALIVE_RE.match(value) is None:
            raise ValueError(
                f"local.keep_alive inválido: {value!r}; se espera '-1', '0' "
                "o un entero con unidad s/m/h (p. ej. '10m')."
            )
        return value


class MemoryFunctionalSettings(_StrictModel):
    """Memoria funcional: TTL de propuesta, exclusiones y límites de
    recuperación. Sin consolidación ni caducidad inteligente (memoria plena)."""

    proposal_ttl_minutes: int = Field(default=10, gt=0)
    exclusion_days: int = Field(default=90, gt=0)
    max_proposals_per_hour: int = Field(default=2, ge=1)
    review_days: int = Field(default=90, gt=0)  # solo se ALMACENA la fecha
    max_retrieved: int = Field(default=6, ge=1)
    max_retrieval_chars: int = Field(default=1500, gt=0)
    # Optional local assets. No automatic download, cloud call or GPU allocation.
    semantic_enabled: bool = True
    semantic_model_dir: Path | None = None
    semantic_min_score: float = Field(default=0.42, ge=0, le=1)
    # M2-E. Sugerencias de RELACIÓN de Shoko. Desactivado por defecto y
    # subordinado: aunque esté en True, no se declara nada si la política de
    # herramientas es `none`, si la composición no trae memoria y enlaces, o
    # si la sesión está silenciada. Solo puede restar.
    suggest_links: bool = False


class SchedulerSettings(_StrictModel):
    """Parámetros del scheduler de recordatorios (Bloque 3B)."""

    lease_seconds: int = Field(default=120, gt=0)
    max_attempts: int = Field(default=5, ge=1)
    poll_cap_s: float = Field(default=60.0, gt=0)


class NotificationsSettings(_StrictModel):
    """Notificaciones del sistema. `show_content=False` por defecto
    (decisión 2 del usuario): el toast solo dice que hay un recordatorio."""

    backend: Literal["auto", "toast", "console"] = "auto"
    show_content: bool = False


class ConversationSettings(_StrictModel):
    """Límites de la petición completa que arma ConversationService."""

    max_total_context_chars: int = Field(default=16000, gt=0)
    max_session_context_chars: int = Field(default=6000, gt=0)
    max_working_context_chars: int = Field(default=6000, gt=0)


class PresenceSettings(_StrictModel):
    """Presencia de Shoko (C11). `enabled=False` recorre el MISMO motor de
    presencia y deja siempre calma/0 (v1.2, corrección 11): no existe una
    rama que salte el pipeline. DR1 resuelta en el addendum: True por
    defecto. Ningún otro módulo lee esta bandera del entorno: llega por
    composición (`app.py`) al único ConversationService del proceso."""

    enabled: bool = True


class ModelPricing(_StrictModel):
    """Tarifa de un modelo en USD por millón de tokens."""

    input_usd_per_mtok: float = Field(ge=0)
    cached_input_usd_per_mtok: float = Field(ge=0)
    # Solo para proveedores que cobran aparte por guardar en caché (Claude).
    # Sin tarifa propia, esos tokens se cobran como entrada normal.
    cache_write_usd_per_mtok: float | None = Field(default=None, ge=0)
    output_usd_per_mtok: float = Field(ge=0)


class PricingSettings(_StrictModel):
    """Única fuente de verdad de tarifas (defaults.yaml, versionable ahí).
    El cálculo vive en llm/pricing.py; aquí solo los datos."""

    # Obligatoria: identifica de qué fecha/fuente vienen las tarifas.
    version: str = Field(min_length=1)
    usd_to_mxn: float = Field(default=20.0, gt=0)
    models: dict[str, ModelPricing] = Field(default_factory=dict)
    # Voz: USD por millón de bytes UTF-8 de texto, por modelo de Fish Audio.
    voice_usd_per_million_bytes: dict[str, float] = Field(default_factory=dict)
    # Oído: USD por hora de grabación, por modelo de Fish Audio.
    hearing_usd_per_hour: dict[str, float] = Field(default_factory=dict)


class _YamlDefaultsSource(PydanticBaseSettingsSource):
    """Fuente de pydantic-settings que lee `defaults.yaml` con el lector propio."""

    def __init__(self, settings_cls: type[BaseSettings]) -> None:
        super().__init__(settings_cls)
        self._data: dict[str, Any] | None = None

    def _load(self) -> dict[str, Any]:
        if self._data is None:
            # DEFAULTS_FILE se resuelve en el momento de la carga para que las
            # pruebas puedan sustituirlo.
            self._data = load_simple_yaml(DEFAULTS_FILE)
        return self._data

    def get_field_value(
        self, field: FieldInfo, field_name: str
    ) -> tuple[Any, str, bool]:
        value = self._load().get(field_name)
        return value, field_name, isinstance(value, dict)

    def prepare_field_value(
        self, field_name: str, field: FieldInfo, value: Any, value_is_complex: bool
    ) -> Any:
        return value

    def __call__(self) -> dict[str, Any]:
        data = self._load()
        unknown = set(data) - set(self.settings_cls.model_fields)
        if unknown:
            raise ValueError(
                f"Claves desconocidas en {DEFAULTS_FILE}: {sorted(unknown)}"
            )
        return {key: value for key, value in data.items() if value is not None}


class AsunaSettings(BaseSettings):
    """Configuración raíz del proceso ASUNA."""

    model_config = SettingsConfigDict(
        env_prefix="ASUNA_",
        env_nested_delimiter="__",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="forbid",
    )

    timezone: str = "America/Mexico_City"

    # Clave maestra Fernet. Precedencia entorno → archivo privado; la política
    # de arranque (fallar si falta, jamás autogenerar) la aplica `security/`.
    master_key: SecretStr | None = None
    master_key_file: Path | None = None

    identity: IdentitySettings = Field(default_factory=IdentitySettings)

    paths: PathsSettings = Field(default_factory=PathsSettings)
    ttl: TtlSettings = Field(default_factory=TtlSettings)
    budget: BudgetSettings = Field(default_factory=BudgetSettings)
    memory: MemorySettings = Field(default_factory=MemorySettings)
    session: SessionSettings = Field(default_factory=SessionSettings)
    logging: LoggingSettings = Field(default_factory=LoggingSettings)
    llm: LlmSettings = Field(default_factory=LlmSettings)
    local: LocalSettings = Field(default_factory=LocalSettings)
    conversation: ConversationSettings = Field(default_factory=ConversationSettings)
    presence: PresenceSettings = Field(default_factory=PresenceSettings)
    voice: VoiceSettings = Field(default_factory=VoiceSettings)
    web: WebSettings = Field(default_factory=WebSettings)
    pdf: PdfSettings = Field(default_factory=PdfSettings)
    routine: RoutineSettings = Field(default_factory=RoutineSettings)
    notion: NotionSettings = Field(default_factory=NotionSettings)
    actions_local: LocalActionsSettings = Field(default_factory=LocalActionsSettings)
    worker_vm: WorkerVMSettings = Field(default_factory=WorkerVMSettings)
    agenda: AgendaSettings = Field(default_factory=AgendaSettings)
    hands: HandsSettings = Field(default_factory=HandsSettings)
    glasses: GlassesSettings = Field(default_factory=GlassesSettings)
    shared_memory: SharedMemorySettings = Field(default_factory=SharedMemorySettings)
    scheduler: SchedulerSettings = Field(default_factory=SchedulerSettings)

    @model_validator(mode="after")
    def _context_budget_fits_local_window(self) -> "AsunaSettings":
        """Con proveedor local, el presupuesto total de contexto (caracteres)
        debe caber en `num_ctx` del perfil una vez reservada la respuesta.
        Así el límite protege al proceso: jamás se envía más de lo que la
        ventana admite ni se confía en el truncado silencioso del runtime."""
        if self.llm.provider != "local":
            return self
        profile = self.local.effective_profile()
        max_messages = self.session.max_recent_turns + 2
        window = profile.num_ctx - profile.max_response_tokens
        estimated = estimate_budget_tokens(
            self.conversation.max_total_context_chars,
            max_messages=max_messages, tools=1,
        )
        if estimated > window:
            capacity = profile.estimated_input_capacity_chars(max_messages=max_messages)
            raise ValueError(
                "conversation.max_total_context_chars "
                f"({self.conversation.max_total_context_chars}) no cabe en la "
                f"ventana de entrada del perfil local {self.local.perfil!r}: "
                f"estimación {estimated} tokens (texto a "
                f"{CHARS_PER_TOKEN_TEXT} chars/token, {max_messages} mensajes, "
                f"1 herramienta, margen {int(MARGIN * 100)} %) > "
                f"{window} = num_ctx {profile.num_ctx} − max_response_tokens "
                f"{profile.max_response_tokens}. Capacidad estimada: "
                f"{capacity} chars. Reduce el presupuesto o amplía num_ctx en "
                "un perfil personalizado. Es una estimación declarada, no una "
                "garantía: el proveedor vuelve a comprobar cada petición."
            )
        return self
    notifications: NotificationsSettings = Field(
        default_factory=NotificationsSettings
    )
    memory_functional: MemoryFunctionalSettings = Field(
        default_factory=MemoryFunctionalSettings
    )
    # Sin defaults.yaml presente, el fallback queda marcado sin tarifas:
    # ningún calculador puede construirse con él (fail-closed).
    pricing: PricingSettings = Field(
        default_factory=lambda: PricingSettings(version="sin-tarifas")
    )

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        return (
            init_settings,
            env_settings,
            dotenv_settings,
            _YamlDefaultsSource(settings_cls),
            file_secret_settings,
        )
