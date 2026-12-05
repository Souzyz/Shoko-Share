"""Fachada visual FALSA para las previews y capturas del checkpoint.

Produce DTOs deterministas con datos ficticios y seguros: sin datos reales de
el usuario, sin red, sin proveedores, sin descifrar nada. Refleja la forma de la
PresentationFacade real para que la shell se construya igual.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta

from asuna.interfaces.desktop.controllers.conversation import (
    ConfirmationView,
    ConversationSnapshot,
    ConversationState,
    SessionItemView,
    TurnView,
)
from asuna.interfaces.desktop.controllers.reminders import (
    ReminderEditorView,
    ReminderItemView,
    ReminderPreviewView,
    RemindersSnapshot,
    RemindersState,
)
from asuna.interfaces.presentation.dtos import (
    ConfirmCardDTO,
    ReminderCardDTO,
    ReminderEditorContextDTO,
    SessionListItemDTO,
    TodayDTO,
)
from asuna.interfaces.presentation.refs import PendingActionRef

_SALUDO = "Buenas tardes, el usuario."
_ZONA_FALSA = "America/Mexico_City"
# «Ahora» FIJO de las previews: jueves 6 de agosto de 2026, 07:37. Determinista
# a propósito —las capturas no pueden depender del reloj de quien las genera—.
_AHORA_FALSO = datetime(2026, 8, 6, 7, 37)


def _contexto_falso(
    *, vigencia_segundos: int = 60
) -> ReminderEditorContextDTO:
    return ReminderEditorContextDTO(
        zona_horaria=_ZONA_FALSA,
        ahora_local=_AHORA_FALSO,
        generado_en=_AHORA_FALSO,
        vigente_hasta=_AHORA_FALSO + timedelta(seconds=vigencia_segundos),
    )


def _fake_ref() -> PendingActionRef:
    return PendingActionRef(
        capability_kind="memory", session_id="preview",
        action_id="preview-action", row_version=0, action_kind="create",
    )


def fake_confirm_card() -> ConfirmCardDTO:
    return ConfirmCardDTO(
        ref=_fake_ref(),
        lineas=(
            "Voy a guardar:",
            "«Tu dentista es la Dra. Ríos, consultorio en Roma Norte.»",
            "Se guardará cifrado; solo tú podrás consultarlo.",
        ),
        reforzada=False,
    )


def _reminders() -> tuple[ReminderCardDTO, ...]:
    return (
        ReminderCardDTO(
            reminder_id="r1", row_version=1, contenido="Llamar a mamá",
            estado="scheduled", cuando="17:00", recurrencia="una sola vez",
        ),
        ReminderCardDTO(
            reminder_id="r2", row_version=1, contenido="Gimnasio",
            estado="scheduled", cuando="19:30",
            recurrencia="cada lunes y jueves",
        ),
        ReminderCardDTO(
            reminder_id="r3", row_version=3, contenido="Pagar la luz",
            estado="delivered", cuando="ayer, 12:00", recurrencia="una sola vez",
            puede_posponer=True, atrasado=True,
        ),
    )


def today_empty() -> TodayDTO:
    return TodayDTO(
        saludo=_SALUDO,
        # La línea de contexto NO repite el mensaje del bloque vacío.
        linea_contexto="La tarde está tranquila.",
        estado_linea="Todo en orden · Nube",
        vacio=True,
    )


def today_empty_offline() -> TodayDTO:
    return TodayDTO(
        saludo=_SALUDO,
        linea_contexto="La tarde está tranquila.",
        # Nunca «Todo en orden» mientras hay un aviso activo.
        estado_linea="Sin conexión · Nube",
        vacio=True,
    )


def today_with_data() -> TodayDTO:
    return TodayDTO(
        saludo=_SALUDO,
        linea_contexto="Tienes 3 recordatorios hoy.",
        proximos=_reminders(),
        estado_linea="Todo en orden · Nube",
        vacio=False,
    )


def today_with_confirmation() -> TodayDTO:
    return TodayDTO(
        saludo=_SALUDO,
        linea_contexto="Tienes una confirmación pendiente.",
        confirmacion=fake_confirm_card(),
        estado_linea="Todo en orden · Nube",
        vacio=False,
    )


def sessions() -> tuple[SessionListItemDTO, ...]:
    return (
        SessionListItemDTO(
            session_id="d1", titulo="Conversación del 21 de julio, 10:32",
            creada_iso="2026-07-21T10:32:00", turnos=6, activa=True,
        ),
        SessionListItemDTO(
            session_id="d2", titulo="Conversación del 20 de julio, 21:04",
            creada_iso="2026-07-20T21:04:00", turnos=4,
        ),
    )


# --- Snapshots FALSOS de conversación para previews/capturas (sin refs) -------


def _session_items(active: str = "d1") -> tuple[SessionItemView, ...]:
    return (
        SessionItemView(
            session_id="d1", titulo="Conversación del 21 de julio, 10:32",
            turnos=6, activa=(active == "d1"),
        ),
        SessionItemView(
            session_id="d2", titulo="Conversación del 20 de julio, 21:04",
            turnos=4, activa=(active == "d2"),
        ),
    )


def conversation_empty() -> ConversationSnapshot:
    return ConversationSnapshot(
        estado=ConversationState.READY,
        sesiones=_session_items(),
        session_activa="d1",
        turnos=(),
        confirmacion=None,
        disponibilidad="disponible",
        puede_enviar=True,
        pensando=False,
        aviso=None,
    )


def conversation_with_confirmation() -> ConversationSnapshot:
    return ConversationSnapshot(
        estado=ConversationState.PENDING_CONFIRMATION,
        sesiones=_session_items(),
        session_activa="d1",
        turnos=(
            TurnView(
                rol="user",
                texto="Recuerda que mi dentista es la Dra. Ríos.",
                guardado=True,
            ),
            TurnView(rol="assistant", texto="Entendido.", guardado=True),
        ),
        confirmacion=ConfirmationView(
            lineas=(
                "Voy a guardar:",
                "«Tu dentista es la Dra. Ríos, consultorio en Roma Norte.»",
                "Se guardará cifrado; solo tú podrás consultarlo.",
            ),
            reforzada=False,
            procesando=False,
            puede_confirmar=True,
        ),
        disponibilidad="disponible",
        puede_enviar=True,
        pensando=False,
        aviso=None,
    )


def conversation_offline() -> ConversationSnapshot:
    return ConversationSnapshot(
        estado=ConversationState.PROVIDER_UNAVAILABLE,
        sesiones=_session_items(),
        session_activa="d1",
        turnos=(),
        confirmacion=None,
        disponibilidad="sin_conexion",
        puede_enviar=True,
        pensando=False,
        aviso=None,
    )


def _conv_sessions(active_turnos: int) -> tuple[SessionItemView, ...]:
    return (
        SessionItemView(
            session_id="d1", titulo="Conversación del 21 de julio, 10:32",
            turnos=active_turnos, activa=True,
        ),
        SessionItemView(
            session_id="d2", titulo="Conversación del 20 de julio, 21:04",
            turnos=4, activa=False,
        ),
    )


def conversation_history() -> ConversationSnapshot:
    """Hilo realista y largo (10 turnos, todos persistidos) para auditar
    tipografía, ritmo y wrapping; suficientemente largo para scroll vertical a
    900×600. Datos ficticios seguros, sin refs."""
    turnos = (
        TurnView(rol="user", texto="Hola, ¿cómo amaneciste?", guardado=True),
        TurnView(
            rol="assistant",
            texto="Con calma. Aquí estoy para lo que necesites hoy.",
            guardado=True,
        ),
        TurnView(
            rol="user",
            texto="Quiero organizar mi semana, pero sin agobiarme.",
            guardado=True,
        ),
        TurnView(
            rol="assistant",
            texto=(
                "Perfecto. Podemos empezar por lo esencial y dejar espacio para "
                "descansar. Si me cuentas qué tienes en mente —pendientes, ideas "
                "sueltas o cosas que te gustaría no olvidar— las vamos ordenando "
                "poco a poco, sin llenar cada hueco. La idea es que la semana te "
                "acompañe, no que te persiga."
            ),
            guardado=True,
        ),
        TurnView(
            rol="user",
            texto="Suena bien. Lo primero es comprar despensa el sábado.",
            guardado=True,
        ),
        TurnView(
            rol="assistant",
            texto=(
                "Lo tengo presente. ¿Quieres que te lo recuerde el sábado por la "
                "mañana?"
            ),
            guardado=True,
        ),
        TurnView(rol="user", texto="Sí, a media mañana está bien.", guardado=True),
        TurnView(
            rol="assistant",
            texto="De acuerdo. Cuando quieras lo dejamos fijo.",
            guardado=True,
        ),
        TurnView(
            rol="user",
            texto="Gracias, me ayudas a sentirme menos disperso.",
            guardado=True,
        ),
        TurnView(
            rol="assistant", texto="Para eso estoy. Vamos a tu ritmo.",
            guardado=True,
        ),
    )
    return ConversationSnapshot(
        estado=ConversationState.READY,
        sesiones=_conv_sessions(len(turnos)),
        session_activa="d1",
        turnos=turnos,
        confirmacion=None,
        disponibilidad="disponible",
        puede_enviar=True,
        pensando=False,
        aviso=None,
    )


def conversation_thinking() -> ConversationSnapshot:
    """Estado «pensando» tal como lo produce el controlador durante un envío:
    historial persistido + último turno OPTIMISTA del usuario (guardado=False),
    pensando=True, compositor deshabilitado. Sin confirmación ni refs."""
    turnos = (
        TurnView(
            rol="user", texto="¿Me ayudas a planear el fin de semana?",
            guardado=True,
        ),
        TurnView(
            rol="assistant", texto="Claro, cuéntame qué te gustaría hacer.",
            guardado=True,
        ),
        TurnView(
            rol="user",
            texto="Quiero descansar, pero también ver a mis amigos.",
            guardado=True,
        ),
        TurnView(
            rol="assistant",
            texto="Suena a un buen equilibrio. ¿Ya tienes algo en mente?",
            guardado=True,
        ),
        # Último turno OPTIMISTA (aún no persistido): el único con guardado=False.
        TurnView(
            rol="user", texto="Estaba pensando en un picnic el domingo.",
            guardado=False,
        ),
    )
    return ConversationSnapshot(
        estado=ConversationState.SENDING,
        sesiones=_conv_sessions(4),
        session_activa="d1",
        turnos=turnos,
        confirmacion=None,
        disponibilidad="disponible",
        puede_enviar=False,
        pensando=True,
        aviso=None,
    )


# --- Snapshots FALSOS de Recordatorios para previews/capturas (sin refs) ------


def _ritem(
    rid, contenido, cuando, recurrencia, estado="scheduled", *,
    atrasado=False, procesando=False, completar=True, posponer=False,
    cancelar=True, editar=True, actualizado="",
) -> ReminderItemView:
    return ReminderItemView(
        reminder_id=rid, row_version=1, contenido=contenido, cuando=cuando,
        recurrencia=recurrencia, estado=estado, actualizado=actualizado,
        atrasado=atrasado, procesando=procesando,
        puede_completar=completar and not procesando,
        puede_posponer=posponer and not procesando,
        puede_cancelar=cancelar and not procesando,
        puede_editar=editar and not procesando,
    )


def _rboard(**kw) -> RemindersSnapshot:
    base = dict(
        estado=RemindersState.READY, disponibilidad="disponible",
        puede_crear=True,
    )
    base.update(kw)
    return RemindersSnapshot(**base)


def reminders_empty() -> RemindersSnapshot:
    return _rboard()


def reminders_list() -> RemindersSnapshot:
    return _rboard(
        pendientes=(
            _ritem("d1", "Pagar la luz", "ayer · 12:00", "Una sola vez",
                   estado="delivered", atrasado=True, posponer=True),
        ),
        hoy=(
            _ritem("h1", "Llamar a mamá", "hoy · 17:00", "Una sola vez"),
            _ritem("h2", "Gimnasio", "hoy · 19:30",
                   "Cada lunes y jueves a las 19:30"),
        ),
        proximos=(
            _ritem("p1", "Regar las plantas", "mañana · 09:00",
                   "Cada día a las 09:00"),
            _ritem("p2", "Renovar la tarjeta del metro", "vie 24 · 17:00",
                   "Una sola vez"),
        ),
        historial_total=3,
    )


def reminders_recurrent() -> RemindersSnapshot:
    return _rboard(
        hoy=(
            _ritem("h2", "Gimnasio", "hoy · 19:30",
                   "Cada lunes y jueves a las 19:30"),
            _ritem("h3", "Tomar agua", "hoy · 16:30", "Cada 90 minutos"),
        ),
        proximos=(
            _ritem("p3", "Llamar a la abuela", "dom 26 · 18:00",
                   "Cada domingo a las 18:00"),
            _ritem("p4", "Pagar la renta", "vie 31 · 09:00",
                   "Cada mes el día 31 a las 09:00"),
        ),
    )


def reminders_editor() -> RemindersSnapshot:
    from datetime import time

    return _rboard(
        estado=RemindersState.EDITING,
        hoy=(_ritem("h1", "Llamar a mamá", "hoy · 17:00", "Una sola vez"),),
        editor=ReminderEditorView(
            modo="crear", contenido="Gimnasio", recurrencia="weekly",
            hora=time(19, 30), dias_semana=(0, 3),
        ),
        contexto=_contexto_falso(),
        zona_horaria=_ZONA_FALSA,
        puede_crear=False,
    )


def reminders_editor_una_vez() -> RemindersSnapshot:
    """«Una vez» con fecha y hora elegidas: accesos rápidos, rueda de cuartos
    y el resumen honesto («Quedaría para…»)."""
    from datetime import time

    return _rboard(
        estado=RemindersState.EDITING,
        editor=ReminderEditorView(
            modo="crear", contenido="Renovar la tarjeta del metro",
            recurrencia="once", fecha=date(2026, 8, 13), hora=time(19, 30),
        ),
        contexto=_contexto_falso(),
        zona_horaria=_ZONA_FALSA,
        puede_crear=False,
    )


def reminders_editor_hora_exacta() -> RemindersSnapshot:
    """Editar un recordatorio cuya hora NO cae en un cuarto: 07:37 aparece
    como valor propio entre 07:30 y 07:45 (§A8), sin desplazar la cuadrícula."""
    from datetime import time

    return _rboard(
        estado=RemindersState.EDITING,
        editor=ReminderEditorView(
            modo="editar", contenido="Tomar la pastilla",
            recurrencia="daily", hora=time(7, 37),
        ),
        contexto=_contexto_falso(),
        zona_horaria=_ZONA_FALSA,
        puede_crear=False,
    )


def reminders_editor_mensual() -> RemindersSnapshot:
    """«Cada mes» con el día 31 elegido: los 31 días completos y el aviso
    condicionado, en lenguaje condicional (§A1-A4)."""
    from datetime import time

    return _rboard(
        estado=RemindersState.EDITING,
        editor=ReminderEditorView(
            modo="crear", contenido="Pagar la renta", recurrencia="monthly",
            dia_mes=31, hora=time(9, 0),
        ),
        contexto=_contexto_falso(),
        zona_horaria=_ZONA_FALSA,
        puede_crear=False,
    )


def reminders_editor_intervalo() -> RemindersSnapshot:
    """«Por intervalo» con un valor existente que no es frecuente: 37 minutos
    convive con 30 y 45 sin sustituirlos."""
    return _rboard(
        estado=RemindersState.EDITING,
        editor=ReminderEditorView(
            modo="editar", contenido="Tomar agua", recurrencia="interval",
            intervalo_min=37,
        ),
        contexto=_contexto_falso(),
        zona_horaria=_ZONA_FALSA,
        puede_crear=False,
    )


def reminders_editor_sin_contexto() -> RemindersSnapshot:
    """Degradación honesta (§A7): el refresco del contexto falló. Los atajos
    quedan deshabilitados con motivo, nada se marca como pasado y el resumen
    dice la fecha completa; la zona horaria CONOCIDA se conserva."""
    from datetime import time

    return _rboard(
        estado=RemindersState.EDITING,
        editor=ReminderEditorView(
            modo="crear", contenido="Renovar la tarjeta del metro",
            recurrencia="once", fecha=date(2026, 8, 13), hora=time(19, 30),
        ),
        contexto=None,
        zona_horaria=_ZONA_FALSA,
        puede_crear=False,
    )


def reminders_confirmation() -> RemindersSnapshot:
    return _rboard(
        estado=RemindersState.PENDING_CONFIRMATION,
        confirmacion=ReminderPreviewView(
            operacion="crear",
            lineas=(
                "Operación: Crear recordatorio",
                "Contenido: «Pagar la renta»",
                "Primera vez: viernes 31 de julio de 2026, 09:00",
                "Zona horaria: America/Mexico_City",
                "Recurrencia: cada mes el día 31 a las 09:00",
                "Política mensual: si el mes no tiene ese día, se recorre al "
                "último día del mes.",
                "Privacidad: la notificación no mostrará el contenido (dirá solo "
                "que tienes un recordatorio).",
            ),
        ),
        puede_crear=False,
    )


def reminders_delivered() -> RemindersSnapshot:
    return _rboard(
        pendientes=(
            _ritem("d1", "Pagar la luz", "hoy · 12:00", "Una sola vez",
                   estado="delivered", atrasado=True, posponer=True),
            _ritem("c1", "Sacar la basura", "hoy · 20:00", "Una sola vez",
                   estado="claimed", procesando=True),
        ),
        hoy=(_ritem("h1", "Llamar a mamá", "hoy · 17:00", "Una sola vez"),),
    )


def reminders_error() -> RemindersSnapshot:
    return _rboard(estado=RemindersState.ERROR, puede_crear=False)


def reminders_cargando() -> RemindersSnapshot:
    """Primera carga en curso: «Un momento…» con la geometría de siempre
    (encabezado y botón en su sitio; nada salta cuando lleguen los datos)."""
    return _rboard(
        estado=RemindersState.LOADING, cargando=True, puede_crear=False
    )


def reminders_offline() -> RemindersSnapshot:
    return _rboard(
        disponibilidad="sin_conexion",
        hoy=(_ritem("h1", "Llamar a mamá", "hoy · 17:00", "Una sola vez"),),
        proximos=(
            _ritem("p1", "Regar las plantas", "mañana · 09:00",
                   "Cada día a las 09:00"),
        ),
    )


_LARGO = (
    "Recoger la receta del especialista en la farmacia del centro y confirmar "
    "el próximo control médico del mes que viene por la mañana temprano"
)


def reminders_largo() -> RemindersSnapshot:
    """Contenido y recurrencia LARGOS para verificar la elisión real de dos
    líneas (contenido) y de una línea (recurrencia) a ambas resoluciones."""
    return _rboard(
        hoy=(
            _ritem("h1", _LARGO, "hoy · 09:00",
                   "Cada lunes, martes, miércoles, jueves y viernes a las 09:00"),
            _ritem("h2", "Comprar café", "hoy · 18:00", "Una sola vez"),
        ),
    )


def reminders_historial() -> RemindersSnapshot:
    """Historial DESPLEGADO con fechas reales de actualización y más de 50
    terminados (para la nota «Se muestran los 50 más recientes.»)."""
    hist = (
        _ritem("t1", "Pagar el gas", "", "", estado="completed",
               actualizado="24 jul, 09:12", completar=False, cancelar=False,
               editar=False),
        _ritem("t2", "Sacar la basura", "", "", estado="cancelled",
               actualizado="23 jul, 20:03", completar=False, cancelar=False,
               editar=False),
        _ritem("t3", "Recordatorio de prueba de entrega larga que se elide",
               "", "", estado="failed", actualizado="22 jul, 14:47",
               completar=False, cancelar=False, editar=False),
    )
    return _rboard(
        hoy=(_ritem("h1", "Llamar a mamá", "hoy · 17:00", "Una sola vez"),),
        historial=hist,
        historial_total=57,   # > 50: activa la nota
        mostrar_historial=True,
    )


# --- Snapshots FALSOS de Memoria para previews/capturas (sin refs operables) --


def _rpaginacion(**kw):  # noqa: ANN001
    from asuna.interfaces.desktop.controllers.paginacion import PaginacionView

    base = dict(
        cargados=50, total=120, hay_mas=True, cargando=False, aviso=None,
        paginas=1, puede_cargar=True,
    )
    base.update(kw)
    return PaginacionView(**base)


_CONTENIDOS_PENDIENTES = (
    "Pagar la luz", "Llamar al dentista", "Comprar pilas", "Revisar el correo",
    "Sacar la basura", "Enviar el informe", "Recoger la ropa de la tintorería",
    "Renovar la credencial", "Comprar el regalo de Ana", "Cita con el contador",
    "Cambiar el filtro del agua", "Pedir la receta de Bruno",
)


def _rtablero_paginado():
    pendientes = tuple(
        _ritem(
            f"d{i:03d}", _CONTENIDOS_PENDIENTES[i % len(_CONTENIDOS_PENDIENTES)],
            f"ayer · {8 + i % 12:02d}:00", "Una sola vez",
            estado="delivered", atrasado=True, posponer=True,
        )
        for i in range(50)
    )
    return dict(
        pendientes=pendientes, totales=(60, 30, 30), historial_total=3,
    )


def reminders_paginado() -> RemindersSnapshot:
    return _rboard(**_rtablero_paginado(), paginacion=_rpaginacion())


def reminders_cargando_mas() -> RemindersSnapshot:
    return _rboard(
        **_rtablero_paginado(),
        paginacion=_rpaginacion(cargando=True, puede_cargar=False),
        foco="cargar_mas",
    )


def reminders_error_pagina() -> RemindersSnapshot:
    return _rboard(
        **_rtablero_paginado(),
        paginacion=_rpaginacion(aviso="No pude cargar más recordatorios."),
        foco="cargar_mas",
    )


def _mref(mid: str, sens: str) -> "CandidateRef":
    from asuna.interfaces.presentation.refs import CandidateRef

    return CandidateRef(
        memory_id=mid, row_version=0, sensitivity=sens, category="cotidiano"
    )


def _mitem(
    mid, sens="everyday", etiqueta="", nivel="Cotidiano", *,
    revelado=False, revision=None,
):  # noqa: ANN001
    from asuna.interfaces.desktop.controllers.memory import MemoryItemView

    return MemoryItemView(
        candidate=_mref(mid, sens),
        etiqueta=etiqueta if sens == "everyday" else "",
        protegido=sens != "everyday",
        nivel=nivel,
        fecha="12 jul",
        revision_line=revision,
        revelado=revelado,
    )


def _mgroup(categoria, *filas, total=0):  # noqa: ANN001
    from asuna.interfaces.desktop.controllers.memory import MemoryGroupView

    return MemoryGroupView(categoria=categoria, filas=tuple(filas), total=total)


def _msnap(**kw):  # noqa: ANN001
    from asuna.interfaces.desktop.controllers.memory import (
        MemorySnapshot,
        MemoryState,
    )

    base = dict(estado=MemoryState.READY)
    base.update(kw)
    return MemorySnapshot(**base)


def _mdetail(contenido, encabezado, *, expira=False, revision=None):  # noqa: ANN001
    from asuna.interfaces.desktop.controllers.memory import MemoryDetailView

    return MemoryDetailView(
        memory_id="d1", contenido=contenido, encabezado=encabezado,
        revision_line=revision, expira_pronto=expira,
    )


def _minventario_grupos():
    return (
        _mgroup(
            "Cotidiano",
            _mitem("e1", etiqueta="Te gusta el café de olla sin azúcar"),
            _mitem("e2", etiqueta="Los martes juegas fútbol con Diego"),
        ),
        _mgroup(
            "Personas",
            _mitem("p1", sens="personal", nivel="Recuerdo personal"),
        ),
        _mgroup(
            "Salud",
            _mitem(
                "hs1", sens="highly_sensitive",
                nivel="Recuerdo especialmente protegido",
                revision="Revisar antes del 18 de octubre de 2026",
            ),
        ),
        _mgroup(
            "Finanzas",
            _mitem("pr1", sens="private", nivel="Recuerdo protegido"),
        ),
    )


def memoria_vacia():
    return _msnap()


def memoria_inventario():
    return _msnap(
        contexto="Cuido 5 recuerdos tuyos, cifrados.",
        grupos=_minventario_grupos(),
    )


def memoria_cotidiano_detalle():
    from asuna.interfaces.desktop.controllers.memory import MemoryState

    return _msnap(
        estado=MemoryState.REVEALED,
        contexto="Cuido 5 recuerdos tuyos, cifrados.",
        grupos=(
            _mgroup(
                "Cotidiano",
                _mitem(
                    "e1", etiqueta="Te gusta el café de olla sin azúcar",
                    revelado=True,
                ),
                _mitem("e2", etiqueta="Los martes juegas fútbol con Diego"),
            ),
        ),
        detalle=_mdetail(
            "Te gusta el café de olla sin azúcar, sobre todo en las mañanas "
            "frías.",
            "Guardado el 12 de julio · Cotidiano",
        ),
    )


def memoria_velo():
    return _msnap(
        contexto="Cuido 3 recuerdos tuyos, cifrados.",
        grupos=(
            _mgroup(
                "Personas",
                _mitem("p1", sens="personal", nivel="Recuerdo personal"),
            ),
            _mgroup(
                "Salud",
                _mitem(
                    "hs1", sens="highly_sensitive",
                    nivel="Recuerdo especialmente protegido",
                    revision="Revisar antes del 18 de octubre de 2026",
                ),
            ),
            _mgroup(
                "Finanzas",
                _mitem("pr1", sens="private", nivel="Recuerdo protegido"),
            ),
        ),
    )


def memoria_reforzada():
    from asuna.interfaces.desktop.controllers.memory import (
        AccessPromptView,
        MemoryState,
    )

    return _msnap(
        estado=MemoryState.ACCESS_PROMPT,
        contexto="Cuido 5 recuerdos tuyos, cifrados.",
        grupos=_minventario_grupos(),
        acceso=AccessPromptView(),
    )


def memoria_revelado():
    from asuna.interfaces.desktop.controllers.memory import MemoryState

    return _msnap(
        estado=MemoryState.REVEALED,
        contexto="Cuido 2 recuerdos tuyos, cifrados.",
        grupos=(
            _mgroup(
                "Salud",
                _mitem(
                    "hs1", sens="highly_sensitive",
                    nivel="Recuerdo especialmente protegido",
                    revelado=True,
                ),
                _mitem("pr1", sens="private", nivel="Recuerdo protegido"),
            ),
        ),
        detalle=_mdetail(
            "Tu tipo de sangre es O positivo.",
            "Guardado el 12 de julio · Recuerdo especialmente protegido",
            expira=True,  # cubre el estado «exposición próxima a vencer»
        ),
    )


def memoria_correccion():
    from asuna.interfaces.desktop.controllers.memory import (
        MemoryEditorView,
        MemoryState,
    )

    return _msnap(
        estado=MemoryState.EDITING,
        contexto="Cuido 5 recuerdos tuyos, cifrados.",
        grupos=(
            _mgroup(
                "Cotidiano",
                _mitem("e2", etiqueta="Los martes juegas fútbol con Diego"),
            ),
        ),
        editor=MemoryEditorView(
            contenido="Los martes juegas fútbol con Diego en el parque.",
        ),
    )


def _texto_limite_1800() -> str:
    """Contenido ficticio SEGURO de exactamente 1800 caracteres, determinista
    (para la escena del contador del editor). Sin datos reales."""
    base = (
        "Los martes juegas fútbol con Diego en el parque y después toman "
        "café de olla sin azúcar mientras platican de la semana. "
    )
    return (base * ((1800 // len(base)) + 1))[:1800]


def memoria_correccion_limite():
    """Editor en el LÍMITE visual del contador: 1800 caracteres exactos
    (aparece «1800/2000») con el aviso temporal de la concesión."""
    from asuna.interfaces.desktop.controllers.memory import (
        MemoryEditorView,
        MemoryState,
    )

    return _msnap(
        estado=MemoryState.EDITING,
        contexto="Cuido 5 recuerdos tuyos, cifrados.",
        grupos=(
            _mgroup(
                "Cotidiano",
                _mitem("e2", etiqueta="Los martes juegas fútbol con Diego"),
            ),
        ),
        editor=MemoryEditorView(
            contenido=_texto_limite_1800(), expira_pronto=True,
        ),
    )


def memoria_confirmacion():
    """Tarjeta de confirmación de corrección (normal, no reforzada) con los
    tres botones «Sí»/«No»/«Cancela» y el aviso temporal de la concesión."""
    from asuna.interfaces.desktop.controllers.memory import (
        MemoryConfirmationView,
        MemoryState,
    )

    return _msnap(
        estado=MemoryState.PENDING_CONFIRMATION,
        contexto="Cuido 5 recuerdos tuyos, cifrados.",
        grupos=(
            _mgroup(
                "Cotidiano",
                _mitem("e2", etiqueta="Los martes juegas fútbol con Diego"),
            ),
        ),
        confirmacion=MemoryConfirmationView(
            lineas=(
                "Voy a corregirlo a:",
                "«Los martes juegas fútbol con Diego en el parque.»",
            ),
            expira_pronto=True,
        ),
    )


def memoria_olvido():
    from asuna.interfaces.desktop.controllers.memory import (
        ForgetPromptView,
        MemoryState,
    )

    return _msnap(
        estado=MemoryState.FORGET_PROMPT,
        contexto="Cuido 5 recuerdos tuyos, cifrados.",
        grupos=(
            _mgroup(
                "Cotidiano",
                _mitem(
                    "e1", etiqueta="Te gusta el café de olla sin azúcar",
                    revelado=True,
                ),
            ),
        ),
        detalle=_mdetail(
            "Te gusta el café de olla sin azúcar, sobre todo en las mañanas "
            "frías.",
            "Guardado el 12 de julio · Cotidiano",
        ),
        olvido=ForgetPromptView(),
    )


def memoria_stale():
    return _msnap(
        contexto="Cuido 5 recuerdos tuyos, cifrados.",
        grupos=_minventario_grupos(),
        aviso="Ese recuerdo cambió; te muestro cómo está ahora.",
    )


def memoria_protegida():
    from asuna.interfaces.desktop.controllers.memory import MemoryState

    return _msnap(estado=MemoryState.UNAVAILABLE)


# --- Paginación (consolidación pre-voz): bloque suplementario -----------------


def _paginacion(**kw):  # noqa: ANN001
    from asuna.interfaces.desktop.controllers.paginacion import PaginacionView

    base = dict(
        cargados=50, total=130, hay_mas=True, cargando=False, aviso=None,
        paginas=1, puede_cargar=True,
    )
    base.update(kw)
    return PaginacionView(**base)


_ETIQUETAS_COTIDIANO = (
    "Te gusta el café de olla sin azúcar",
    "Los martes juegas fútbol con Diego",
    "Prefieres las reuniones por la mañana",
    "El pan de la esquina cierra a las ocho",
    "Tomas el tren de las 7:40",
    "Tu librería favorita está en la Roma",
    "Los domingos desayunas con tus papás",
    "Usas el teclado en español de México",
    "Te cansa la luz blanca por la noche",
    "El gato se llama Bruno",
    "Prefieres pagar la luz por la app",
    "Riegas las plantas los jueves",
)


def _minventario_paginado(cargados: int = 50):
    """Inventario con `cargados` filas a la vista de un total mayor: 44
    cotidianas (etiquetas ficticias rotadas) y 6 personales veladas."""
    filas_cot = tuple(
        _mitem(f"e{i:03d}", etiqueta=_ETIQUETAS_COTIDIANO[i % len(_ETIQUETAS_COTIDIANO)])
        for i in range(max(cargados - 6, 1))
    )
    filas_per = tuple(
        _mitem(f"p{i:03d}", sens="personal", nivel="Recuerdo personal")
        for i in range(min(6, cargados))
    )
    return (
        _mgroup("Cotidiano", *filas_cot, total=96),
        _mgroup("Personas", *filas_per, total=34),
    )


def memoria_cargando():
    """Carga INICIAL del inventario: aún no hay grupos. Distinta de
    `memoria_cargando_mas`, que ya tiene filas a la vista."""
    return _msnap(cargando=True)


def memoria_paginada():
    return _msnap(
        contexto="Cuido 130 recuerdos tuyos, cifrados.",
        grupos=_minventario_paginado(),
        paginacion=_paginacion(),
    )


def memoria_cargando_mas():
    return _msnap(
        contexto="Cuido 130 recuerdos tuyos, cifrados.",
        grupos=_minventario_paginado(),
        paginacion=_paginacion(cargando=True, puede_cargar=False),
        foco="cargar_mas",
    )


def memoria_error_pagina():
    return _msnap(
        contexto="Cuido 130 recuerdos tuyos, cifrados.",
        grupos=_minventario_paginado(),
        paginacion=_paginacion(aviso="No pude cargar más recuerdos."),
        foco="cargar_mas",
    )


def memoria_todo_cargado():
    return _msnap(
        contexto="Cuido 56 recuerdos tuyos, cifrados.",
        grupos=(
            _mgroup(
                "Cotidiano",
                *(
                    _mitem(f"e{i:03d}", etiqueta=_ETIQUETAS_COTIDIANO[i % len(_ETIQUETAS_COTIDIANO)])
                    for i in range(50)
                ),
                total=50,
            ),
            _mgroup(
                "Personas",
                *(
                    _mitem(f"p{i:03d}", sens="personal", nivel="Recuerdo personal")
                    for i in range(6)
                ),
                total=6,
            ),
        ),
        paginacion=_paginacion(
            cargados=56, total=56, hay_mas=False, paginas=2, puede_cargar=False,
        ),
    )


def memoria_error():
    """Fallo REAL de carga del inventario: banner sereno + reintento. Distinto
    de `memoria_protegida` (servicio no disponible)."""
    from asuna.interfaces.desktop.controllers.memory import MemoryState

    return _msnap(
        estado=MemoryState.ERROR,
        aviso="No pude abrir tu memoria.",
    )


# --- Snapshots FALSOS de Estado para previews/capturas (C9, sin refs) ---------


def _status_dto(
    proveedor="nube",  # noqa: ANN001
    disponibilidad="disponible",
    vigilancia=None,  # noqa: ANN001
    avisos=None,  # noqa: ANN001
    gasto="permitido",
    gastado_dia="4.20",
    limite_dia="30.00",
    gastado_mes="58.70",
    limite_mes="300.00",
    completitud=None,  # noqa: ANN001
):
    """`StatusDTO` COMPLETAMENTE ficticio y seguro (cifras de utilería)."""
    from asuna.interfaces.presentation.dtos import (
        BudgetDTO,
        ProviderStatusDTO,
        StatusDTO,
    )
    from asuna.interfaces.presentation.runtime import (
        AvisosEstado,
        StatusCompleteness,
        VigilanciaEstado,
    )

    return StatusDTO(
        proveedor=ProviderStatusDTO(
            proveedor=proveedor, disponibilidad=disponibilidad
        ),
        presupuesto=BudgetDTO(
            estado=gasto, dia="2026-07-22", mes="2026-07",
            gastado_dia_mxn=gastado_dia, limite_dia_mxn=limite_dia,
            gastado_mes_mxn=gastado_mes, limite_mes_mxn=limite_mes,
        ),
        cifrado_protegido=True, runtime_local="no_disponible",
        vigilancia=(
            vigilancia if vigilancia is not None else VigilanciaEstado.ACTIVA
        ),
        avisos=avisos if avisos is not None else AvisosEstado.PREPARADOS,
        completitud=(
            completitud if completitud is not None
            else StatusCompleteness.COMPLETO
        ),
        zona_horaria="America/Mexico_City",
        consultado_iso="2026-07-22T18:00:00+00:00",
    )


def _status_snap(dto):  # noqa: ANN001
    from asuna.interfaces.desktop.controllers.status import snapshot_de

    return snapshot_de(dto)


def estado_todo_bien():
    return _status_snap(_status_dto())


def estado_local():
    return _status_snap(_status_dto(proveedor="local"))


def estado_sin_conexion():
    return _status_snap(_status_dto(disponibilidad="sin_conexion"))


def estado_vigilancia_detenida():
    from asuna.interfaces.presentation.runtime import VigilanciaEstado

    return _status_snap(
        _status_dto(vigilancia=VigilanciaEstado.DETENIDA)
    )


def estado_aviso_no_aceptado():
    from asuna.interfaces.presentation.runtime import AvisosEstado

    return _status_snap(
        _status_dto(avisos=AvisosEstado.ULTIMO_INTENTO_NO_ACEPTADO)
    )


def estado_avisos_sin_senal():
    from asuna.interfaces.presentation.runtime import AvisosEstado

    return _status_snap(_status_dto(avisos=AvisosEstado.DESCONOCIDOS))


def estado_gasto_cerca():
    return _status_snap(_status_dto(
        gasto="advertencia", gastado_dia="27.80", gastado_mes="91.40",
    ))


def estado_gasto_bloqueado():
    return _status_snap(_status_dto(
        gasto="bloqueado", gastado_dia="30.00", gastado_mes="121.10",
    ))


def estado_parcial():
    from asuna.interfaces.presentation.runtime import (
        AvisosEstado,
        StatusCompleteness,
    )

    return _status_snap(_status_dto(
        avisos=AvisosEstado.DESCONOCIDOS,
        completitud=StatusCompleteness.PARCIAL,
    ))


def estado_cargando():
    from asuna.interfaces.desktop.controllers.status import (
        RESUMEN_CARGANDO,
        StatusSnapshot,
    )

    return StatusSnapshot(contexto=RESUMEN_CARGANDO, cargando=True)


def estado_detalles():
    # Mismo estado A; la escena abre el plegable en el pipeline.
    return _status_snap(_status_dto())
