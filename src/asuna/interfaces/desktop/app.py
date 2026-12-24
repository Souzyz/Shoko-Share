"""Arranque de la interfaz Desktop: `python -m asuna desktop`.

Integra el event loop de Qt con asyncio vía qasync, arranca el DesktopLifecycle
(candado de instancia → Gate → build_app → scheduler in-process → fachada) y
muestra la shell «Brasa».

Robustez:
- El botón Reintentar del Gate re-lee la configuración/clave, está serializado
  (BootController), se deshabilita mientras arranca y no permite dos boots.
- Cerrar con ✕ minimiza a la bandeja SOLO si la bandeja existe; en Gate o sin
  bandeja, cierra de forma segura (nunca un proceso invisible irrecuperable).
- Un fallo inesperado de arranque limpia todo, libera el mutex y muestra un
  fallo seguro (sin claves, rutas, prompts ni contenido).
- Todas las tareas asyncio se rastrean (sin huérfanas ni sin observar).

Las cuatro superficies vivas (Conversación, Recordatorios, Memoria y Estado)
se cablean tras el boot: un controlador + binder cada una, arrancados una sola
vez (idempotente) y cerrados coordinadamente antes del lifecycle.
"""

from __future__ import annotations

import logging

from asuna import __version__
from asuna.config.factory import build_settings
from asuna.config.locations import current_locations
from asuna.identidad import NOMBRE_PERSONAJE
from asuna.logging_bootstrap import bootstrap_stage1, bootstrap_stage2
from asuna.persona.install import PersonaInstallError, ensure_factory_persona
from asuna.shutdown_trace import hito
from asuna.interfaces.desktop.controllers.conversation import (
    ConversationController,
)
from asuna.interfaces.desktop.controllers.memory import MemoryController
from asuna.interfaces.desktop.controllers.reminders import RemindersController
from asuna.interfaces.desktop.controllers.status import StatusController
from asuna.interfaces.desktop.conversation_binder import ConversationBinder
from asuna.interfaces.desktop.memory_binder import MemoryBinder
from asuna.interfaces.desktop.reminders_binder import RemindersBinder
from asuna.interfaces.desktop.status_binder import StatusBinder
from asuna.interfaces.desktop.session_end import SessionEndCoordinator
from asuna.interfaces.desktop.single_instance import (
    ALREADY_OPEN_MESSAGE,
    WindowsMutexGuard,
)

logger = logging.getLogger(__name__)


async def drain_pending(tasks, current) -> None:  # noqa: ANN001
    """Cancela y ESPERA todas las tareas pendientes (excepto `current`), para
    que el loop se cierre sin tareas huérfanas ni sin observar."""
    pending = [t for t in list(tasks) if t is not current and not t.done()]
    for task in pending:
        task.cancel()
    for task in pending:
        try:
            await task
        except BaseException:  # noqa: BLE001 - drenaje best-effort
            pass


def ensure_conversation(
    state, *, view, facade, availability, spawn, on_ember, on_chip, initial_session=None
):  # noqa: ANN001
    """Crea (UNA sola vez) el ConversationController y su binder, los conecta y
    arranca. Idempotente: si ya existe en `state`, lo devuelve sin recrear (no se
    recrea por navegación ni por renders). `availability` es la disponibilidad
    REAL del boot (`facade.get_status()`), inyectada al controlador para que su
    primer snapshot/chip use el valor auténtico. Agnóstico de Qt (la vista es un
    port duck-typed)."""
    existing = state.get("conversation")
    if existing is not None:
        return existing
    binder = ConversationBinder(view, on_ember=on_ember, on_chip=on_chip)
    controller = ConversationController(
        facade, binder, spawn, availability=availability, initial_session=initial_session
    )
    binder.attach(controller)
    state["conversation"] = controller
    controller.start()
    return controller


def ensure_reminders(state, *, view, facade, spawn, availability):  # noqa: ANN001
    """Crea (UNA sola vez) el RemindersController y su binder, los conecta y
    arranca. Idempotente. `availability` es la disponibilidad REAL del boot (solo
    cosmética para Recordatorios: el CRUD local no depende del proveedor)."""
    existing = state.get("reminders")
    if existing is not None:
        return existing
    binder = RemindersBinder(view)
    controller = RemindersController(facade, binder, spawn, availability=availability)
    binder.attach(controller)
    state["reminders"] = controller
    controller.start()
    return controller


def ensure_memory(state, *, view, facade, spawn):  # noqa: ANN001
    """Crea (UNA sola vez) el MemoryController y su binder, los conecta y
    arranca. Idempotente. Arranca OCULTO: no consulta ni descifra memoria hasta
    la primera visita (`on_shown`)."""
    existing = state.get("memory")
    if existing is not None:
        return existing
    binder = MemoryBinder(view)
    controller = MemoryController(facade, binder, spawn)
    binder.attach(controller)
    state["memory"] = controller
    controller.start()
    return controller


def ensure_status(state, *, view, facade, spawn):  # noqa: ANN001
    """Crea (UNA sola vez) el StatusController y su binder, los conecta y
    arranca. Idempotente. Arranca OCULTO: no consulta hasta la primera visita
    (`on_shown`); «Actualizar estado» es la ÚNICA acción (solo lectura; sin
    sondas, toasts ni reinicios). Sin globals: vive en `state`."""
    existing = state.get("status")
    if existing is not None:
        return existing
    binder = StatusBinder(view)
    controller = StatusController(facade, binder, spawn)
    binder.attach(controller)
    state["status"] = controller
    controller.start()
    return controller


# Superficies vivas con visibilidad gobernada por navegación/ventana:
# (área del riel, slot en `state`). El despacho es DINÁMICO (lee `state` en
# cada evento), así un boot posterior queda cubierto sin reconectar señales.
SURFACE_AREAS = (
    ("conversacion", "notes"),
    ("hoy", "routine"),
    ("hoy", "agenda"),
    ("recordatorios", "reminders"),
    ("memoria", "memory"),
    ("estado", "status"),
)


def reservar_cierre(state) -> bool:  # noqa: ANN001
    """Guarda IDEMPOTENTE del cierre: devuelve True SOLO la primera vez y deja
    la reserva marcada en `state`. Clics repetidos en «Cerrar ASUNA», ✕
    repetida o señales concurrentes (fin de sesión) obtienen False y no
    programan una segunda limpieza. PURA sobre `state`, sin globals."""
    if state.get("cerrando"):
        return False
    state["cerrando"] = True
    return True


# Aviso ÚNICO del primer ocultamiento a bandeja. El diagnóstico del cierre
# C10.7 demostró que ✕ / Alt+F4 / «Cerrar ventana» de la barra de tareas
# ocultan por diseño y el proceso sigue vivo: sin explicación, eso se lee
# como «Shoko no cierra». Texto fijo, sin contenido ni datos, sin persistencia.
TRAY_HIDE_TITLE = NOMBRE_PERSONAJE
TRAY_HIDE_TEXT = (
    f"Sigo aquí en la bandeja. Para cerrar {NOMBRE_PERSONAJE}, haz clic "
    f"derecho en este icono y elige «Cerrar {NOMBRE_PERSONAJE}»."
)


def avisar_primer_ocultamiento(state, tray) -> bool:  # noqa: ANN001
    """Solicita el aviso del primer ocultamiento A LO SUMO una vez por proceso.

    La intención se marca en `state` ANTES de invocar el backend: si
    `showMessage` falla o la plataforma no lo soporta, se degrada en silencio
    y JAMÁS se reintenta (el ocultamiento en sí nunca se ve afectado).
    Devuelve True solo la primera vez (aviso solicitado); False después."""
    if state.get("aviso_bandeja_mostrado"):
        return False
    state["aviso_bandeja_mostrado"] = True
    if tray is not None:
        try:
            tray.showMessage(TRAY_HIDE_TITLE, TRAY_HIDE_TEXT)
        except Exception:  # noqa: BLE001 - degradación silenciosa
            logger.warning(
                "El aviso de bandeja no pudo mostrarse; se continúa."
            )
    return True


def dispatch_area_changed(state, key) -> None:  # noqa: ANN001
    """Entrar a una superficie la muestra; TODA superficie que deja de estar
    activa recibe `on_hidden` (purga de privacidad)."""
    for area, slot in SURFACE_AREAS:
        controller = state.get(slot)
        if controller is None:
            continue
        if key == area:
            controller.on_shown()
        else:
            controller.on_hidden()


def dispatch_window_hidden(state) -> None:  # noqa: ANN001
    """Ocultar/minimizar la ventana oculta TODAS las superficies vivas."""
    for _area, slot in SURFACE_AREAS:
        controller = state.get(slot)
        if controller is not None:
            controller.on_hidden()


def dispatch_window_shown(state, current_area) -> None:  # noqa: ANN001
    """Al volver, SOLO la superficie activa recibe `on_shown`."""
    for area, slot in SURFACE_AREAS:
        controller = state.get(slot)
        if controller is not None and current_area == area:
            controller.on_shown()


def wire_visibility_once(state, connectors) -> bool:  # noqa: ANN001
    """Conecta las señales globales de visibilidad EXACTAMENTE una vez (una
    sola bandera para todas las superficies). `do_boot()` repetido no duplica
    handlers, cargas, purgas ni rechazos."""
    if state.get("surface_visibility_wired"):
        return False
    for connect in connectors:
        connect()
    state["surface_visibility_wired"] = True
    return True


async def close_ui_and_lifecycle(
    controllers, lifecycle, tasks, current, nombres=None
) -> None:  # noqa: ANN001
    """Cierre coordinado GENERAL: cierra cada controlador de la interfaz
    (Recordatorios, Conversación) —intentando TODOS aunque uno falle o sea
    cancelado, conservando el primer error para registrarlo—, luego el lifecycle
    (scheduler → AppContext → mutex) y por último drena las tareas de app.py. Un
    fallo de un controlador JAMÁS impide cerrar el AppContext ni liberar el mutex;
    cancelaciones repetidas no dejan tareas huérfanas.

    `nombres` (opcional, paralelo a `controllers`) etiqueta los hitos
    diagnósticos por controlador con un identificador CERRADO; sin él se usa
    `otro`. Los hitos solo dejan constancia: no alteran orden ni semántica."""
    first: BaseException | None = None
    for indice, controller in enumerate(controllers):
        if controller is None:
            continue
        etiqueta = (
            nombres[indice]
            if nombres is not None and indice < len(nombres)
            else "otro"
        )
        hito(f"controlador.{etiqueta}.inicio")
        try:
            await controller.aclose()
        except BaseException as error:  # noqa: BLE001
            logger.error(
                "Cierre de un controlador con error (%s).",
                type(error).__name__,
            )
            first = first or error
        hito(f"controlador.{etiqueta}.fin")
    try:
        await lifecycle.shutdown()
    except BaseException as error:  # noqa: BLE001
        logger.error("Cierre del lifecycle con error (%s).", type(error).__name__)
        first = first or error
    hito("drain.inicio")
    await drain_pending(tasks, current)
    hito("drain.fin")
    if first is not None:
        logger.error(
            "Cierre completado con incidencias (%s); recursos liberados.",
            type(first).__name__,
        )


async def close_conversation_and_lifecycle(
    conversation, lifecycle, tasks, current
) -> None:  # noqa: ANN001
    """Envoltura COMPATIBLE de un solo controlador (Conversación)."""
    await close_ui_and_lifecycle(
        [conversation], lifecycle, tasks, current, nombres=("conversation",)
    )


def _ember_for(availability: str) -> str:
    """Estado de la brasa derivado de la disponibilidad conocida por Desktop (sin
    sondas ni segunda fuente de verdad): hueca si el proveedor no está."""
    if availability in ("sin_conexion", "no_disponible"):
        return "sin_conexion"
    return "serena"


def run_desktop(argv: list[str] | None = None, *, updates=None, resume_session=None) -> int:
    import asyncio

    from asuna.interfaces.desktop.event_loop import QtEventLoop
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication, QSystemTrayIcon

    from asuna.config.locations import LocationsError
    from asuna.interfaces.desktop.boot import BootController
    from asuna.interfaces.desktop.lifecycle import DesktopLifecycle
    from asuna.interfaces.desktop.main_window import (
        MainWindow,
        decide_window_close,
    )

    app = QApplication.instance() or QApplication(argv or [])
    from asuna.interfaces.desktop import motion
    motion.initialize(app)
    app.setQuitOnLastWindowClosed(False)  # ✕ decide bandeja vs salida
    _apply_app_icon(app)
    loop = QtEventLoop(app)
    asyncio.set_event_loop(loop)

    guard = WindowsMutexGuard()
    window = MainWindow()
    # QApplication (diálogos, barra de tareas de ventanas sin icono propio)
    # sigue el MISMO estado mapeado que la ventana: una única señal honesta
    # (set_ember → icon_state_changed), conectada una sola vez por proceso.
    window.icon_state_changed.connect(lambda estado: _apply_app_icon(app, estado))
    tray_available = QSystemTrayIcon.isSystemTrayAvailable()
    # Ubicaciones del proceso resueltas UNA sola vez (fijas mientras vive el
    # proceso). Es PURO (no toca disco): resolverlo antes del mutex no crea nada.
    # En instalado sin LOCALAPPDATA falla de forma tipada: se muestra un fallo
    # seguro sin abrir base, proveedor ni scheduler.
    try:
        locations = current_locations()
    except LocationsError:
        logger.error("No se pudo determinar la ubicación de datos de ASUNA.")
        window.show_boot_failure()
        window.showMaximized()
        with loop:
            loop.run_forever()
        return 1

    def _on_locked() -> None:
        # Corre SOLO tras adquirir el mutex y ANTES del Gate: logging de etapa 1
        # e instalación de la Persona de fábrica. Una segunda instancia jamás
        # llega aquí ⇒ no crea logs, data ni Persona antes de perder el candado.
        bootstrap_stage1(locations)
        try:
            ensure_factory_persona(locations.persona_dir)
        except (PersonaInstallError, OSError):
            logger.warning("No se pudo instalar la Persona de fábrica; se continúa.")

    lifecycle = DesktopLifecycle(
        lambda: build_settings(locations=locations), guard, on_locked=_on_locked
    )
    controller = BootController(lifecycle)
    state: dict[str, object] = {"tray": None}
    tasks: set[asyncio.Task] = set()

    def spawn(coro) -> asyncio.Task:  # noqa: ANN001
        task = asyncio.ensure_future(coro)
        tasks.add(task)

        def _done(finished: asyncio.Task) -> None:
            tasks.discard(finished)
            if not finished.cancelled() and finished.exception() is not None:
                logger.error(
                    "Tarea Desktop terminó con error (%s).",
                    type(finished.exception()).__name__,
                )

        task.add_done_callback(_done)
        return task

    def chat_spawn(coro) -> asyncio.Task:  # noqa: ANN001
        """Crea y rastrea una tarea de chat: la registra en app.py (drain) Y en
        el lifecycle (track_chat_task), de modo que el cierre la cancele y espere.
        El ConversationController usa EXCLUSIVAMENTE esta frontera."""
        task = spawn(coro)
        lifecycle.track_chat_task(task)
        return task

    async def do_boot() -> None:
        try:
            result = await controller.boot()
        except BaseException as error:  # noqa: BLE001 - fallo seguro
            logger.error(
                "Arranque Desktop fallido (%s).", type(error).__name__
            )
            window.show_boot_failure()
            window.showMaximized()
            return
        if result is None:
            return  # un arranque ya estaba en curso (doble clic ignorado)
        if result.status == "already_running":
            # Segunda instancia: aviso VISIBLE y salida limpia. El lifecycle ya
            # rechazó el arranque por el mutex ANTES de abrir base, proveedor,
            # scheduler o fachada: aquí no existe AppContext alguno.
            _show_already_open()
            app.quit()
            return
        if result.status == "gate":
            window.show_gate(result.gate.value)
            window.showMaximized()
            return
        if result.status in ("closing", "closed"):
            # Se pidió cerrar durante el arranque: el flujo de cierre se encarga.
            return
        facade = result.facade
        # Logging etapa 2: nivel/rotación reales y el Redactor que el lifecycle
        # CAPTURÓ en el boot con la clave maestra EXACTA usada para AppContext.
        # No se vuelve a leer la clave ni el archivo tras el boot: si el archivo
        # cambia después, se sigue redactando la clave realmente usada.
        if lifecycle.settings is not None:
            bootstrap_stage2(
                lifecycle.settings, redactor=lifecycle.stage2_redactor()
            )
        status = await facade.get_status()
        availability = status.proveedor.disponibilidad
        window.set_provider(status.proveedor.proveedor, availability)
        # Brasa derivada de la disponibilidad REAL del boot (fuente única): riel
        # y bloque vacío de Hoy coherentes; hueca si el proveedor no está.
        base_ember = _ember_for(availability)
        window.set_ember(base_ember)
        window.show_today(await facade.get_today(), ember=base_ember)
        if "avatar" not in state:
            from asuna.interfaces.desktop.avatar import attach_avatar
            state["avatar"] = attach_avatar(window, facade)
        # Conversación real: un solo controlador + binder, arrancado una vez con
        # la disponibilidad REAL del boot (no se sobrescribe el chip correcto).
        provider_name = status.proveedor.proveedor
        if "voice" not in state and lifecycle.settings is not None:
            from asuna.interfaces.desktop.voice import attach_voice
            voice_settings = lifecycle.settings.voice
            if voice_settings.stt_model_path is None:
                voice_settings = voice_settings.model_copy(update={
                    "stt_model_path": lifecycle.settings.paths.data_dir / "voice-models" / "whisper-small"})
            from asuna.voice.usage import VoiceCharge
            state["voice"] = attach_voice(
                window, voice_settings, lifecycle.settings.paths.data_dir,
                charge=VoiceCharge(facade.charge_voice, lifecycle.settings.pricing, voice_settings.fish_model))
            avatar = state.get("avatar")
            if avatar is not None:
                player = state["voice"].player
                if player is not None:
                    player.level.connect(avatar.set_speech_level)
        ensure_conversation(
            state,
            view=window.conversation,
            facade=facade,
            availability=status.proveedor.disponibilidad,
            spawn=chat_spawn,
            on_ember=window.set_ember,
            on_chip=lambda av: window.set_provider(provider_name, av),
            initial_session=resume_session,
        )
        # Recordatorios y Memoria reales (un controlador + binder cada uno).
        ensure_reminders(
            state,
            view=window.reminders,
            facade=facade,
            spawn=chat_spawn,
            availability=status.proveedor.disponibilidad,
        )
        ensure_memory(
            state,
            view=window.memory,
            facade=facade,
            spawn=chat_spawn,
        )
        ensure_status(
            state,
            view=window.estado,
            facade=facade,
            spawn=chat_spawn,
        )
        if "study" not in state:
            from asuna.interfaces.desktop.controllers.study import StudyController
            from asuna.interfaces.desktop.views.study import StudyDesk
            desk = StudyDesk(window.conversation)
            window.conversation.install_study_desk(desk)
            study = StudyController(desk, window.conversation, facade,
                                    state["conversation"], chat_spawn)
            state["study"] = study
            study.on_snapshot(state["conversation"].current_snapshot())
            window.study_action.setEnabled(True)
        if "notes" not in state:
            from asuna.interfaces.desktop.controllers.notes import NotesController
            state["notes"] = NotesController(window, facade)
        if ("hands" not in state and lifecycle.settings is not None
                and getattr(facade, "hands_available", False)):
            # Manos: tarjeta de la tarea, indicador flotante, Detener, bandeja
            # y atajo global mientras haya tarea. Tareas rastreadas por el
            # cierre (chat_spawn). El Player del avatar es de Shoko: protegido.
            from asuna.interfaces.desktop.hands import HandsController
            state["hands"] = HandsController(window, facade, chat_spawn,
                                             hotkey=lifecycle.settings.hands.stop_hotkey)
            avatar_state = state.get("avatar")
            if avatar_state is not None:
                def _avatar_pids(avatar=avatar_state):  # noqa: ANN001
                    process = getattr(avatar, "process", None)
                    pid = int(process.processId()) if process is not None else 0
                    return (pid,) if pid > 0 else ()
                facade.hands_protect(_avatar_pids)
            state["hands"].start()
        if "initiative" not in state and lifecycle.settings is not None:
            from asuna.interfaces.desktop.initiative import InitiativeController
            state["initiative"] = InitiativeController(
                window, facade, lifecycle.settings.paths.data_dir, lifecycle.settings.timezone)
            await state["initiative"].refresh_preferences()
        if "routine" not in state and lifecycle.settings is not None and lifecycle.settings.routine.enabled:
            from asuna.interfaces.desktop.controllers.routine import RoutineController
            async def refresh_day_context():
                if window.current_area() == "hoy" and window.isVisible():
                    window.today.render(await facade.get_today())
                initiative = state.get("initiative")
                refresher = getattr(initiative, "refresh_preferences", None)
                if refresher is not None:
                    await refresher()
            state["routine"] = RoutineController(window.today, facade,
                on_changed=lambda: spawn(refresh_day_context()))
            await state["routine"].refresh()
        if "agenda" not in state and lifecycle.settings is not None and lifecycle.settings.agenda.enabled:
            from asuna.interfaces.desktop.controllers.agenda import AgendaController
            async def agenda_changed():
                if window.current_area() == "hoy" and window.isVisible():
                    window.today.render(await facade.get_today())
            state["agenda"] = AgendaController(window.today, facade,
                on_changed=lambda: spawn(agenda_changed()))
            await state["agenda"].refresh(update_stale=True)
        # Señales globales de visibilidad: EXACTAMENTE una vez (una sola
        # bandera para todas las superficies; do_boot es re-llamable).
        wire_visibility_once(state, (
            lambda: window.area_changed.connect(_on_area_changed),
            lambda: window.window_hidden.connect(_on_window_hidden),
            lambda: window.window_shown.connect(_on_window_shown),
        ))
        if updates is not None and "updates" not in state:
            from asuna.interfaces.desktop.updates import UpdateController
            state["updates"] = UpdateController(window, state, updates, facade, spawn, on_quit)
        if resume_session:
            window._on_area("conversacion")
        window.showMaximized()
        if tray_available:
            _install_tray(app, window, state, on_quit)

    def _on_area_changed(key: str) -> None:
        dispatch_area_changed(state, key)

    def _on_window_hidden() -> None:
        dispatch_window_hidden(state)

    def _on_window_shown() -> None:
        dispatch_window_shown(state, window.current_area())

    def on_retry() -> None:
        if controller.booting:
            return
        window.gate.set_retry_enabled(False)
        spawn(do_boot())

    async def _shutdown_and_quit() -> None:
        hito("ui.entrada")
        await close_ui_and_lifecycle(
            [
                state.get("updates"),
                state.get("hands"),
                state.get("initiative"),
                state.get("study"),
                state.get("notes"),
                state.get("routine"),
                state.get("agenda"),
                state.get("voice"),
                state.get("status"),
                state.get("memory"),
                state.get("reminders"),
                state.get("conversation"),
            ],
            lifecycle, tasks, asyncio.current_task(),
            nombres=("updates", "hands", "initiative", "study", "notes", "routine", "agenda", "voice", "status", "memory", "reminders", "conversation"),
        )
        avatar = state.get("avatar")
        if avatar is not None:
            try:
                await avatar.aclose()
            except Exception:
                logger.error("El avatar no confirmó su cierre dentro del límite.")
        # Permiso de cierre DEFINITIVO justo después de completar la limpieza
        # y ANTES de `app.quit()`: así el cierre que Qt pide a la ventana se
        # acepta en vez de rebotar como una nueva solicitud (bucle infinito).
        hito("permiso_definitivo.inicio")
        window.permitir_cierre_definitivo()
        hito("permiso_definitivo.fin")
        hito("app_quit.inicio")
        app.quit()
        hito("app_quit.fin")

    def on_quit() -> None:
        # Guarda IDEMPOTENTE fijada ANTES de crear la tarea: clics repetidos en
        # «Cerrar ASUNA», ✕ repetida o señales concurrentes (fin de sesión)
        # programan EXACTAMENTE una limpieza; las demás son no-op.
        if not reservar_cierre(state):
            return
        hands = state.get("hands")
        if hands is not None:
            hands.emergency_stop()  # ninguna acción nueva de Manos tras cerrar
        voice = state.get("voice")
        if voice is not None:
            voice.stop()
        avatar = state.get("avatar")
        if avatar is not None:
            avatar.stop()  # deja de leer presencia antes de cerrar el núcleo
        spawn(_shutdown_and_quit())

    # Fin de sesión de Windows (logout/apagado): la señal es solo el disparador.
    # El coordinador marca session_end, PROGRAMA una vez el cierre normal y
    # devuelve el control a Windows de inmediato (sin bloquear ni bombear).
    session_coordinator = SessionEndCoordinator(request_close=on_quit)

    def on_close() -> None:
        # ✕: minimiza a bandeja si existe (y no estamos en Gate); si no, sale.
        # Durante un fin de sesión JAMÁS oculta: cierra.
        decision = decide_window_close(
            window.is_gate_mode(),
            tray_available,
            session_end=session_coordinator.session_end,
        )
        if decision == "hide":
            window.hide()
            # Primera vez: explicar que ASUNA sigue viva y CÓMO cerrarla de
            # verdad (el aviso jamás bloquea ni repite; ver el helper).
            avisar_primer_ocultamiento(state, state.get("tray"))
        else:
            on_quit()

    def _on_commit_data(*_args: object) -> None:
        # Disparador de fin de sesión de Qt (commitDataRequest). Solo dispara el
        # coordinador; no interactúa con el QSessionManager ni bloquea.
        if updates is not None:
            updates.requested = False  # never reopen during Windows logout/shutdown
        session_coordinator.on_session_end()

    window.gate.retry_requested.connect(on_retry)
    window.close_requested.connect(on_close)
    # Fin de sesión de Windows: conexión DIRECTA conforme al contrato de
    # session management de Qt — el callback jamás muestra diálogos, no
    # bloquea, no bombea eventos ni ejecuta aquí el cierre pesado: solo marca
    # el fin de sesión, programa UNA vez el cierre coordinado y regresa.
    # La API de "fallback session management" de Qt 5 NO existe en Qt 6 /
    # PySide6 6.11.1 (el smoke real C10.7 atrapó el AttributeError en el
    # arranque congelado); aquí no se llama ninguna API de sesión adicional.
    app.commitDataRequest.connect(
        _on_commit_data, Qt.ConnectionType.DirectConnection
    )

    with loop:
        spawn(do_boot())
        loop.run_forever()
    return 0


def _apply_app_icon(app, estado: str = "normal") -> None:  # noqa: ANN001
    """Icono de aplicación (retrato P6 del estado mapeado) para toda ventana y
    diálogo del proceso. Cosmético y fail-open: un paquete sin assets no
    impide arrancar ni filtra rutas."""
    from asuna.interfaces.desktop.resources import ResourceError, load_app_icon

    try:
        app.setWindowIcon(load_app_icon(estado))
    except ResourceError:
        logger.warning("Assets del icono no disponibles; se continúa sin icono.")


def _show_already_open() -> None:
    """Aviso VISIBLE de segunda instancia: un MessageBox simple con el texto
    exacto, sin abrir base, proveedor, scheduler ni fachada."""
    from PySide6.QtWidgets import QMessageBox

    box = QMessageBox()
    box.setWindowTitle(NOMBRE_PERSONAJE)
    box.setIcon(QMessageBox.Icon.Information)
    box.setText(ALREADY_OPEN_MESSAGE)
    box.exec()


def _tray_icon(estado: str = "normal"):  # noqa: ANN202 - QIcon
    """Icono de la bandeja para el estado mapeado (P6 normal por defecto). Si
    faltara el paquete de assets, degrada a un pixmap neutro sin romper."""
    from PySide6.QtGui import QIcon, QPixmap

    from asuna.interfaces.desktop.resources import ResourceError, load_app_icon

    try:
        return load_app_icon(estado)
    except ResourceError:
        pixmap = QPixmap(32, 32)
        pixmap.fill()
        return QIcon(pixmap)


def _install_tray(app, window, state, on_close):  # noqa: ANN001, ANN201
    """Instala la bandeja UNA sola vez (idempotente: llamadas posteriores
    devuelven el MISMO QSystemTrayIcon sin recrear menú, acciones ni
    conexiones). La bandeja nace con el estado VIGENTE del icono (aunque se
    instale después del primer cambio) y a partir de ahí sigue la señal
    honesta `icon_state_changed` actualizando SOLO el QIcon."""
    from PySide6.QtGui import QAction
    from PySide6.QtWidgets import QMenu, QSystemTrayIcon

    existing = state.get("tray")
    if existing is not None:
        return existing
    tray = QSystemTrayIcon(_tray_icon(window.icon_state()), parent=window)
    # Versión VISIBLE sin tocar las superficies selladas (misma fuente única
    # asuna.__version__) + el gesto de cierre real, descubrible sin abrir nada.
    tray.setToolTip(f"{NOMBRE_PERSONAJE} {__version__} · clic derecho para cerrar")
    # El menú se ancla a la ventana: sin padre, el recolector de Python puede
    # destruir el QMenu aunque la bandeja lo referencie del lado C++.
    # `trayMenu` activa el QSS propio de Brasa: sin él, el popup conserva el
    # fondo claro/nativo y hereda texto claro — ilegible (P1 del diagnóstico
    # del cierre C10.7).
    menu = QMenu(window)
    menu.setObjectName("trayMenu")
    menu.setAccessibleName(f"Menú de {NOMBRE_PERSONAJE}")
    abrir = QAction(f"Abrir {NOMBRE_PERSONAJE}", menu)
    abrir.triggered.connect(window.showNormal)
    cerrar = QAction(f"Cerrar {NOMBRE_PERSONAJE}", menu)
    cerrar.triggered.connect(on_close)
    menu.addAction(abrir)
    menu.addAction(window.reduced_motion_action)
    menu.addAction(window.avatar_action)
    menu.addAction(window.companion_action)
    menu.addAction(window.display_action)
    menu.addAction(window.initiative_action)
    hands_stop = getattr(window, "hands_stop_action", None)
    if hands_stop is not None:
        menu.addAction(hands_stop)
    observation_stop = getattr(window, "observation_stop_action", None)
    if observation_stop is not None:
        menu.addAction(observation_stop)
    menu.addSeparator()
    if getattr(window, "update_action", None) is not None:
        menu.addAction(window.update_action)
    menu.addAction(cerrar)
    tray.setContextMenu(menu)
    tray.show()
    window.icon_state_changed.connect(
        lambda estado: tray.setIcon(_tray_icon(estado))
    )
    state["tray"] = tray  # referencia fuerte (no GC)
    return tray
