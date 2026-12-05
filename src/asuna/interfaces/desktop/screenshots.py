"""Generador de capturas del checkpoint visual (fachada FALSA, sin datos reales
ni red). Cada escena se captura en las dos resoluciones que se auditan:
1920×1080 y 900×600.

Cubre Hoy (vacío, con datos, confirmación, sin conexión), Conversación,
Recordatorios —incluidas las seis escenas del selector de fecha y hora—,
Memoria, Estado y el Gate sin clave. Los datos son ficticios y el «ahora» de
las previews es FIJO: una captura no puede depender del reloj de quien la
genera.
"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from asuna.interfaces.desktop import fake_facade
from asuna.interfaces.desktop.main_window import MainWindow

# Salto DELIBERADO en dos líneas (criterio K3): ninguna línea supera 75
# caracteres a 1920×1080, y a 900×600 no hay recorte ni scroll horizontal.
_OFFLINE_HOY = (
    "No puedo conectar con el proveedor; ahora mismo no puedo conversar.\n"
    "Tus recordatorios y tu memoria siguen aquí."
)

RESOLUTIONS = {
    "1920x1080": (1920, 1080),
    "1366x768": (1366, 768),
    "900x600": (900, 600),
}


def _apply(scene: str, w: MainWindow) -> None:
    if scene == "hoy_vacio":
        w.set_ember("serena")
        w.set_provider("nube", "disponible")
        w.show_today(fake_facade.today_empty(), ember="serena")
    elif scene == "hoy_datos":
        w.set_ember("serena")
        w.set_provider("nube", "disponible")
        w.show_today(fake_facade.today_with_data())
    elif scene == "hoy_confirmacion":
        w.set_ember("atencion")
        w.set_provider("nube", "disponible")
        w.show_today(fake_facade.today_with_confirmation())
    elif scene == "hoy_sin_conexion":
        w.set_ember("sin_conexion")
        w.set_provider("nube", "sin_conexion")
        w.show_today(
            fake_facade.today_empty_offline(), banner=_OFFLINE_HOY,
            ember="sin_conexion",
        )
    elif scene == "conversacion_vacia":
        w.set_ember("serena")
        w.set_provider("nube", "disponible")
        w.show_conversation(fake_facade.conversation_empty())
    elif scene == "conversacion_historial":
        w.set_ember("serena")
        w.set_provider("nube", "disponible")
        w.show_conversation(fake_facade.conversation_history())
    elif scene == "conversacion_pensando":
        w.set_ember("pensando")
        w.set_provider("nube", "disponible")
        w.show_conversation(fake_facade.conversation_thinking())
    elif scene == "conversacion_confirmacion":
        w.set_ember("atencion")
        w.set_provider("nube", "disponible")
        w.show_conversation(fake_facade.conversation_with_confirmation())
    elif scene == "conversacion_sin_conexion":
        w.set_ember("sin_conexion")
        w.set_provider("nube", "sin_conexion")
        w.show_conversation(fake_facade.conversation_offline())
    elif scene == "recordatorios_vacio":
        w.set_ember("serena")
        w.set_provider("nube", "disponible")
        w.show_reminders(fake_facade.reminders_empty())
    elif scene == "recordatorios_lista":
        w.set_ember("serena")
        w.set_provider("nube", "disponible")
        w.show_reminders(fake_facade.reminders_list())
    elif scene == "recordatorios_recurrente":
        w.set_ember("serena")
        w.set_provider("nube", "disponible")
        w.show_reminders(fake_facade.reminders_recurrent())
    elif scene == "recordatorios_editor":
        w.set_ember("serena")
        w.set_provider("nube", "disponible")
        w.show_reminders(fake_facade.reminders_editor())
    elif scene == "recordatorios_editor_una_vez":
        w.set_ember("serena")
        w.set_provider("nube", "disponible")
        w.show_reminders(fake_facade.reminders_editor_una_vez())
    elif scene == "recordatorios_editor_calendario":
        w.set_ember("serena")
        w.set_provider("nube", "disponible")
        w.show_reminders(fake_facade.reminders_editor_una_vez())
        # La escena documenta el calendario DESPLEGADO (estado local de la
        # vista): al abrirse ocupa el lugar de los accesos rápidos.
        w.reminders._editor_widget._alternar_calendario()
    elif scene == "recordatorios_editor_hora_exacta":
        w.set_ember("serena")
        w.set_provider("nube", "disponible")
        w.show_reminders(fake_facade.reminders_editor_hora_exacta())
    elif scene == "recordatorios_editor_mensual":
        w.set_ember("serena")
        w.set_provider("nube", "disponible")
        w.show_reminders(fake_facade.reminders_editor_mensual())
    elif scene == "recordatorios_editor_intervalo":
        w.set_ember("serena")
        w.set_provider("nube", "disponible")
        w.show_reminders(fake_facade.reminders_editor_intervalo())
    elif scene == "recordatorios_editor_sin_contexto":
        w.set_ember("serena")
        w.set_provider("nube", "disponible")
        w.show_reminders(fake_facade.reminders_editor_sin_contexto())
    elif scene == "recordatorios_confirmacion":
        w.set_ember("atencion")
        w.set_provider("nube", "disponible")
        w.show_reminders(fake_facade.reminders_confirmation())
    elif scene == "recordatorios_entregado":
        w.set_ember("serena")
        w.set_provider("nube", "disponible")
        w.show_reminders(fake_facade.reminders_delivered())
    elif scene == "recordatorios_error":
        w.set_ember("serena")
        w.set_provider("nube", "disponible")
        w.show_reminders(fake_facade.reminders_error())
    elif scene == "recordatorios_cargando":
        w.set_ember("serena")
        w.set_provider("nube", "disponible")
        w.show_reminders(fake_facade.reminders_cargando())
    elif scene == "recordatorios_offline":
        w.set_ember("sin_conexion")
        w.set_provider("nube", "sin_conexion")
        w.show_reminders(fake_facade.reminders_offline())
    elif scene == "recordatorios_largo":
        w.set_ember("serena")
        w.set_provider("nube", "disponible")
        w.show_reminders(fake_facade.reminders_largo())
    elif scene == "recordatorios_historial":
        w.set_ember("serena")
        w.set_provider("nube", "disponible")
        w.show_reminders(fake_facade.reminders_historial())
    elif scene == "memoria_vacia":
        w.set_ember("serena")
        w.set_provider("nube", "disponible")
        w.show_memory(fake_facade.memoria_vacia())
    elif scene == "memoria_inventario":
        w.set_ember("serena")
        w.set_provider("nube", "disponible")
        w.show_memory(fake_facade.memoria_inventario())
    elif scene == "memoria_cotidiano_detalle":
        w.set_ember("serena")
        w.set_provider("nube", "disponible")
        w.show_memory(fake_facade.memoria_cotidiano_detalle())
    elif scene == "memoria_velo":
        w.set_ember("serena")
        w.set_provider("nube", "disponible")
        w.show_memory(fake_facade.memoria_velo())
    elif scene == "memoria_reforzada":
        w.set_ember("atencion")
        w.set_provider("nube", "disponible")
        w.show_memory(fake_facade.memoria_reforzada())
    elif scene == "memoria_revelado":
        w.set_ember("serena")
        w.set_provider("nube", "disponible")
        w.show_memory(fake_facade.memoria_revelado())
    elif scene == "memoria_correccion":
        w.set_ember("serena")
        w.set_provider("nube", "disponible")
        w.show_memory(fake_facade.memoria_correccion())
    elif scene == "memoria_correccion_limite":
        w.set_ember("serena")
        w.set_provider("nube", "disponible")
        w.show_memory(fake_facade.memoria_correccion_limite())
    elif scene == "memoria_confirmacion":
        w.set_ember("atencion")
        w.set_provider("nube", "disponible")
        w.show_memory(fake_facade.memoria_confirmacion())
    elif scene == "memoria_olvido":
        w.set_ember("serena")
        w.set_provider("nube", "disponible")
        w.show_memory(fake_facade.memoria_olvido())
    elif scene == "memoria_stale":
        w.set_ember("serena")
        w.set_provider("nube", "disponible")
        w.show_memory(fake_facade.memoria_stale())
    elif scene == "memoria_protegida":
        w.set_ember("serena")
        w.set_provider("nube", "disponible")
        w.show_memory(fake_facade.memoria_protegida())
    elif scene == "memoria_error":
        w.set_ember("serena")
        w.set_provider("nube", "disponible")
        w.show_memory(fake_facade.memoria_error())
    elif scene == "arranque_fallido":
        w.set_ember("sin_conexion")
        w.show_boot_failure()
    elif scene == "estado_todo_bien":
        w.set_ember("serena")
        w.set_provider("nube", "disponible")
        w.show_estado(fake_facade.estado_todo_bien())
    elif scene == "estado_local":
        w.set_ember("serena")
        w.set_provider("local", "disponible")
        w.show_estado(fake_facade.estado_local())
    elif scene == "estado_sin_conexion":
        w.set_ember("sin_conexion")
        w.set_provider("nube", "sin_conexion")
        w.show_estado(fake_facade.estado_sin_conexion())
    elif scene == "estado_vigilancia_detenida":
        w.set_ember("atencion")
        w.set_provider("nube", "disponible")
        w.show_estado(fake_facade.estado_vigilancia_detenida())
    elif scene == "estado_aviso_no_aceptado":
        w.set_ember("atencion")
        w.set_provider("nube", "disponible")
        w.show_estado(fake_facade.estado_aviso_no_aceptado())
    elif scene == "estado_avisos_sin_senal":
        w.set_ember("serena")
        w.set_provider("nube", "disponible")
        w.show_estado(fake_facade.estado_avisos_sin_senal())
    elif scene == "estado_gasto_cerca":
        w.set_ember("serena")
        w.set_provider("nube", "disponible")
        w.show_estado(fake_facade.estado_gasto_cerca())
    elif scene == "estado_gasto_bloqueado":
        w.set_ember("atencion")
        w.set_provider("nube", "disponible")
        w.show_estado(fake_facade.estado_gasto_bloqueado())
    elif scene == "estado_parcial":
        w.set_ember("atencion")
        w.set_provider("nube", "disponible")
        w.show_estado(fake_facade.estado_parcial())
    elif scene == "estado_cargando":
        w.set_ember("serena")
        w.set_provider("nube", "disponible")
        w.show_estado(fake_facade.estado_cargando())
    elif scene == "estado_detalles":
        w.set_ember("serena")
        w.set_provider("nube", "disponible")
        w.show_estado(fake_facade.estado_detalles())
        # La escena documenta el plegable ABIERTO (estado local de la vista).
        w.estado._toggle_detalles()
    elif scene == "gate":
        w.set_ember("sin_conexion")
        w.show_gate("key_missing")
    # --- Bloque SUPLEMENTARIO de paginación (consolidación pre-voz) ---
    elif scene == "memoria_paginada":
        w.set_ember("serena")
        w.set_provider("nube", "disponible")
        w.show_memory(fake_facade.memoria_paginada())
    elif scene == "memoria_cargando_mas":
        w.set_ember("pensando")
        w.set_provider("nube", "disponible")
        w.show_memory(fake_facade.memoria_cargando_mas())
    elif scene == "memoria_error_pagina":
        w.set_ember("serena")
        w.set_provider("nube", "disponible")
        w.show_memory(fake_facade.memoria_error_pagina())
    elif scene == "memoria_todo_cargado":
        w.set_ember("serena")
        w.set_provider("nube", "disponible")
        w.show_memory(fake_facade.memoria_todo_cargado())
    elif scene == "recordatorios_paginado":
        w.set_ember("serena")
        w.set_provider("nube", "disponible")
        w.show_reminders(fake_facade.reminders_paginado())
    elif scene == "recordatorios_cargando_mas":
        w.set_ember("pensando")
        w.set_provider("nube", "disponible")
        w.show_reminders(fake_facade.reminders_cargando_mas())
    elif scene == "recordatorios_error_pagina":
        w.set_ember("serena")
        w.set_provider("nube", "disponible")
        w.show_reminders(fake_facade.reminders_error_pagina())
    else:  # pragma: no cover
        raise ValueError(scene)


SCENES = (
    "hoy_vacio",
    "hoy_datos",
    "hoy_confirmacion",
    "hoy_sin_conexion",
    "conversacion_vacia",
    "conversacion_historial",
    "conversacion_pensando",
    "conversacion_confirmacion",
    "conversacion_sin_conexion",
    "recordatorios_vacio",
    "recordatorios_lista",
    "recordatorios_recurrente",
    "recordatorios_editor",
    "recordatorios_editor_una_vez",
    "recordatorios_editor_calendario",
    "recordatorios_editor_hora_exacta",
    "recordatorios_editor_mensual",
    "recordatorios_editor_intervalo",
    "recordatorios_editor_sin_contexto",
    "recordatorios_confirmacion",
    "recordatorios_entregado",
    "recordatorios_error",
    "recordatorios_cargando",
    "recordatorios_offline",
    "recordatorios_largo",
    "recordatorios_historial",
    "memoria_vacia",
    "memoria_inventario",
    "memoria_cotidiano_detalle",
    "memoria_velo",
    "memoria_reforzada",
    "memoria_revelado",
    "memoria_correccion",
    "memoria_correccion_limite",
    "memoria_confirmacion",
    "memoria_olvido",
    "memoria_stale",
    "memoria_protegida",
    "memoria_error",
    "estado_todo_bien",
    "estado_local",
    "estado_sin_conexion",
    "estado_vigilancia_detenida",
    "estado_aviso_no_aceptado",
    "estado_avisos_sin_senal",
    "estado_gasto_cerca",
    "estado_gasto_bloqueado",
    "estado_parcial",
    "estado_cargando",
    "estado_detalles",
    "gate",
    "arranque_fallido",
)

# Bloque SUPLEMENTARIO de paginación (consolidación pre-voz). NO forma parte
# de `SCENES`: la referencia sellada sigue siendo 52 escenas × 3 = 156.
PAGINACION_SCENES = (
    "memoria_paginada",
    "memoria_cargando_mas",
    "memoria_error_pagina",
    "memoria_todo_cargado",
    "recordatorios_paginado",
    "recordatorios_cargando_mas",
    "recordatorios_error_pagina",
)

# Escenas SOLO de Memoria (baseline de C8).
MEMORY_SCENES = (
    "memoria_vacia",
    "memoria_inventario",
    "memoria_cotidiano_detalle",
    "memoria_velo",
    "memoria_reforzada",
    "memoria_revelado",
    "memoria_correccion",
    "memoria_correccion_limite",
    "memoria_confirmacion",
    "memoria_olvido",
    "memoria_stale",
    "memoria_protegida",
)

# Escenas SOLO de Estado (baseline de C9).
ESTADO_SCENES = (
    "estado_todo_bien",
    "estado_local",
    "estado_sin_conexion",
    "estado_vigilancia_detenida",
    "estado_aviso_no_aceptado",
    "estado_avisos_sin_senal",
    "estado_gasto_cerca",
    "estado_gasto_bloqueado",
    "estado_parcial",
    "estado_cargando",
    "estado_detalles",
)

# Escenas SOLO de Recordatorios (para el baseline de C7).
REMINDER_SCENES = (
    "recordatorios_vacio",
    "recordatorios_lista",
    "recordatorios_recurrente",
    "recordatorios_editor",
    "recordatorios_editor_una_vez",
    "recordatorios_editor_calendario",
    "recordatorios_editor_hora_exacta",
    "recordatorios_editor_mensual",
    "recordatorios_editor_intervalo",
    "recordatorios_editor_sin_contexto",
    "recordatorios_confirmacion",
    "recordatorios_entregado",
    "recordatorios_error",
    "recordatorios_offline",
    "recordatorios_largo",
    "recordatorios_historial",
)

# Escenas del selector de fecha y hora (auditoría visual del microcheckpoint):
# el editor de cada recurrencia, el calendario desplegado, la hora exacta fuera
# de la cuadrícula y la degradación sin contexto.
SELECTOR_SCENES = (
    "recordatorios_editor",              # «Cada semana» (baseline vigente)
    "recordatorios_editor_una_vez",
    "recordatorios_editor_calendario",
    "recordatorios_editor_hora_exacta",
    "recordatorios_editor_mensual",
    "recordatorios_editor_intervalo",
    "recordatorios_editor_sin_contexto",
)


def _post_settle(scene: str, window: MainWindow) -> None:
    """Ajustes que solo tienen sentido con el layout ya asentado. Las escenas
    SUPLEMENTARIAS de paginación documentan el control «Cargar más», que vive
    al final de una lista de 50 filas: se desplazan al final. Las 52 escenas
    base no se tocan."""
    if scene not in PAGINACION_SCENES:
        return
    vista = window.memory if scene.startswith("memoria_") else window.reminders
    barra = vista._scroll.verticalScrollBar()
    barra.setValue(barra.maximum())


def render_all(out_dir: str | Path, scenes: tuple[str, ...] = SCENES) -> list[str]:
    """Renderiza las capturas de `scenes` × 3 resoluciones (1920×1080,
    1366×768 y 900×600). Usa el plugin de plataforma NATIVO (fuentes reales)
    pero con `WA_DontShowOnScreen`: cada ventana se distribuye y se captura sin
    aparecer en pantalla (sin parpadeos). El plugin `offscreen` de Qt no
    resuelve las fuentes en Windows y produciría cajas."""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    app = QApplication.instance() or QApplication([])
    saved: list[str] = []
    for scene in scenes:
        for res_name, (width, height) in RESOLUTIONS.items():
            window = MainWindow()
            window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
            window.resize(width, height)
            window.show()  # distribuye el layout sin mostrarse en pantalla
            app.processEvents()
            _apply(scene, window)
            window.resize(width, height)
            app.processEvents()
            app.processEvents()
            app.processEvents()
            # Aplica el autoscroll pendiente TRAS asentar el layout (el historial
            # abre al final; sin bucle de eventos que dispare el timer).
            window.conversation.flush_scroll()
            app.processEvents()
            _post_settle(scene, window)
            app.processEvents()
            path = out / f"{scene}__{res_name}.png"
            window.grab().save(str(path))
            saved.append(str(path))
            window.close()
            window.deleteLater()
            app.processEvents()
    return saved
