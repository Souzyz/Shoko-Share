"""Sistema visual «Brasa» 2: tokens de color y hoja de estilo (QSS).

Tema oscuro único del MVP. Reglas de la revisión vinculante de Fable:
- El texto y los frames son TRANSPARENTES por defecto: ninguna franja o
  rectángulo de fondo accidental. Solo las superficies con nombre pintan fondo.
- Jerarquía tipográfica exacta por objectName.
- Estados hover/pressed/focus/disabled con colores finales explícitos (contraste
  AA verificado); el foco de teclado no desplaza el layout (borde reservado).
- Banner sereno (superficie neutra + filete ember), nunca borde ámbar completo;
  el ámbar se reserva a confirmaciones (atención accionable).
- Confirmación con profundidad (superficie raised + cita en sub-superficie).
"""

from __future__ import annotations

TOKENS: dict[str, str] = {
    "bg_base": "#17141A",
    "bg_surface": "#1F1B24",
    "bg_raised": "#28232E",
    "bg_quote": "#141118",
    "text_primary": "#F2EDE7",
    "text_secondary": "#B4AAB2",  # subido para AA sobre bg_surface (>= 4.5:1)
    "text_meta": "#A99FA8",
    "text_disabled": "#8A8189",  # texto inactivo; también borde de control >= 3:1
    "ember": "#E8956D",
    "ember_press": "#D5825C",
    "ember_soft": "rgba(232, 149, 109, 0.14)",
    "ember_focus": "rgba(232, 149, 109, 0.60)",
    "ember_scroll": "rgba(232, 149, 109, 0.35)",  # hover de la manija (alfa ember)
    "confirm": "#D9A441",
    "ok": "#8FB98B",
    "danger": "#C96F6F",
    "shield": "#9C8AC9",
    "line": "rgba(255, 255, 255, 0.08)",
    "line_strong": "rgba(255, 255, 255, 0.14)",
    "ink": "#221016",  # texto sobre botón ember
}

# UI-3 · un rol nuevo, derivado: ningún color suelto. La hebra del turno de la
# asistente es la MISMA ember, nombrada por lo que hace. Consumidor único y
# real: la regla `QFrame#asunaThread`. Se mantiene aparte de TOKENS para que se
# vea de dónde sale y qué lote lo trajo. (Croma técnico: aquí no se nombra al
# personaje.)
TOKENS_UI3: dict[str, str] = {
    "thread_edge": TOKENS["ember"],
}

# Cuerpo del hilo. Vive aquí, y no suelto en el QSS, porque lo comparten dos
# consumidores que TIENEN que coincidir: la hoja de estilo que lo pinta y las
# métricas de fuente con las que la vista calcula el ancho natural de una
# burbuja. Si se separan, el ancho deja de corresponder al texto pintado.
# La conversación es dondel usuario pasa el tiempo: 16 px, no 15.
HILO_PX = 16

_UI_FONT = '"Segoe UI Variable", "Segoe UI", "Noto Sans", sans-serif'
_MONO_FONT = '"Cascadia Code", "Consolas", monospace'


def prepare_document_dialog(dialog):
    """Keep native child controls legible without painting every QWidget."""
    from PySide6.QtGui import QColor, QIcon, QPalette
    from PySide6.QtWidgets import QFileDialog, QToolButton
    if isinstance(dialog, QFileDialog):
        dialog.setOption(QFileDialog.Option.DontUseNativeDialog, True)
        # Native dark-mode icons may remain black on the Brasa toolbar.
        for name, glyph, label in (('backButton', '‹', 'Atrás'),
                                   ('forwardButton', '›', 'Adelante'),
                                   ('toParentButton', '↑', 'Carpeta superior')):
            button = dialog.findChild(QToolButton, name)
            if button is not None:
                button.setIcon(QIcon())
                button.setText(glyph)
                button.setToolTip(label)
                button.setAccessibleName(label)
    dialog.setObjectName('documentDialog')
    palette = dialog.palette()
    for role, token in ((QPalette.ColorRole.Window, 'bg_base'),
                        (QPalette.ColorRole.Base, 'bg_surface'),
                        (QPalette.ColorRole.AlternateBase, 'bg_raised'),
                        (QPalette.ColorRole.Button, 'bg_raised'),
                        (QPalette.ColorRole.WindowText, 'text_primary'),
                        (QPalette.ColorRole.Text, 'text_primary'),
                        (QPalette.ColorRole.ButtonText, 'text_primary'),
                        (QPalette.ColorRole.Highlight, 'ember'),
                        (QPalette.ColorRole.HighlightedText, 'ink')):
        palette.setColor(role, QColor(TOKENS[token]))
    for role in (QPalette.ColorRole.Text, QPalette.ColorRole.ButtonText, QPalette.ColorRole.WindowText):
        palette.setColor(QPalette.ColorGroup.Disabled, role, QColor(TOKENS['text_disabled']))
    dialog.setPalette(palette)
    # A child dialog becomes its own native window. Install the same scoped
    # rules there instead of relying on stylesheet propagation across windows.
    dialog.setStyleSheet(build_qss())


def build_qss() -> str:
    t = {**TOKENS, **TOKENS_UI3}
    return f"""
    /* Base: solo color y tipografía; NADA de fondo global (evita franjas). */
    QWidget {{ color: {t['text_primary']}; font-family: {_UI_FONT};
               font-size: 14px; }}
    QLabel {{ background-color: transparent; }}
    QWidget#chatComposer {{ background-color: {t['bg_surface']};
        border: 1px solid {t['line_strong']}; border-radius: 12px; }}
    QWidget#chatComposer QTextEdit#chatInput {{ background: transparent;
        border: 1px solid transparent; }}
    QWidget#chatComposer QTextEdit#chatInput:focus {{ border-color: {t['ember_focus']}; }}
    QWidget#studyDesk {{ background: {t['bg_surface']}; border-right: 1px solid {t['line']}; }}
    QPlainTextEdit#studySource {{ background: {t['bg_base']}; color: {t['text_primary']};
        border: 1px solid {t['line']}; border-radius: 8px; padding: 12px; font-size: 16px; }}
    QPlainTextEdit#studySource:focus {{ border-color: {t['ember_focus']}; }}
    QComboBox#studyChoice {{ background: {t['bg_raised']}; color: {t['text_primary']};
        border: 1px solid {t['line_strong']}; border-radius: 8px; padding: 7px 12px; }}
    QComboBox#studyChoice QAbstractItemView {{ background: {t['bg_surface']}; color: {t['text_primary']};
        selection-background-color: {t['ember_soft']}; selection-color: {t['text_primary']}; }}
    QPushButton#studyButton {{ background: transparent; color: {t['text_secondary']};
        border: 1px solid {t['line_strong']}; border-radius: 8px; padding: 5px 8px; }}
    QPushButton#studyButton:hover {{ background: {t['bg_raised']}; }}
    QPushButton#studyButton:focus {{ border-color: {t['ember_focus']}; }}
    QPushButton#studyButton:disabled {{ color: {t['text_disabled']}; border-color: {t['line']}; }}
    QToolButton#voiceOptions, QToolButton#conversationOptions {{ background: transparent; color: {t['text_secondary']};
        border: 1px solid transparent; border-radius: 8px; padding: 6px 18px 6px 8px; }}
    QToolButton#voiceOptions:hover, QToolButton#conversationOptions:hover {{ background: {t['bg_raised']}; }}
    QToolButton#voiceOptions:focus, QToolButton#conversationOptions:focus {{ border: 1px solid {t['ember']}; }}
    QToolButton#voiceOptions::menu-indicator, QToolButton#conversationOptions::menu-indicator {{
        subcontrol-origin: padding; subcontrol-position: right center; right: 5px; }}
    QMenu#voiceMenu, QWidget#voicePreferences {{ background: {t['bg_surface']};
        color: {t['text_primary']}; }}
    QMenu#voiceMenu {{ border: 1px solid {t['line_strong']}; padding: 4px; }}
    QCheckBox#voiceRead, QCheckBox#voiceInterrupt, QCheckBox#routineCheck {{ color: {t['text_primary']}; spacing: 8px; }}
    QCheckBox#voiceRead:disabled, QCheckBox#voiceInterrupt:disabled, QCheckBox#routineCheck:disabled {{ color: {t['text_disabled']}; }}
    QCheckBox#voiceRead::indicator, QCheckBox#voiceInterrupt::indicator, QCheckBox#routineCheck::indicator {{ width: 16px; height: 16px;
        border: 1px solid {t['text_disabled']}; border-radius: 4px;
        background-color: {t['bg_surface']}; }}
    QCheckBox#voiceRead::indicator:checked, QCheckBox#voiceInterrupt::indicator:checked, QCheckBox#routineCheck::indicator:checked {{ background-color: {t['ember']}; }}
    QLabel#webSource {{ padding: 3px; border: 1px solid transparent; }}
    QLabel#webSource:focus {{ border: 1px solid {t['ember']}; border-radius: 4px; }}
    QCheckBox#voiceRead::indicator:focus, QCheckBox#voiceInterrupt::indicator:focus, QCheckBox#routineCheck::indicator:focus {{ border: 2px solid {t['ember']}; }}
    QFrame {{ background-color: transparent; }}

    /* Superficies raíz que sí pintan el carbón base. */
    QWidget#root, QWidget#appPage, QStackedWidget#contentArea,
    QWidget#gate, QWidget#failure, QScrollArea, QScrollArea > QWidget > QWidget
    {{ background-color: {t['bg_base']}; }}

    /* Riel de navegación */
    QFrame#navRail {{ background-color: {t['bg_surface']};
        border-right: 1px solid {t['line']}; }}
    QPushButton#navButton {{ background-color: transparent;
        color: {t['text_secondary']}; border: 2px solid transparent;
        border-radius: 10px; padding: 8px 12px; text-align: left; }}
    QPushButton#navButton:hover {{ background-color: {t['bg_raised']}; }}
    QPushButton#navButton:focus {{ border: 2px solid {t['ember_focus']}; }}
    QPushButton#navButton[active="true"] {{ color: {t['ember']};
        background-color: {t['ember_soft']}; font-weight: 600; }}

    /* Panel de sesiones: se une al espacio de la conversación (bg_base) con una
       hairline; no una losa administrativa junto al riel. */
    QFrame#sessionsPanel {{ background-color: {t['bg_base']};
        border-right: 1px solid {t['line']}; }}
    QPushButton#sessionRow {{ background-color: transparent;
        color: {t['text_primary']}; border: 2px solid transparent;
        border-radius: 8px; padding: 8px 12px; text-align: left; }}
    QPushButton#sessionRow:hover {{ background-color: {t['bg_raised']}; }}
    QPushButton#sessionRow:focus {{ border: 2px solid {t['ember_focus']}; }}
    /* Fila activa: superficie ember_soft + barra interior izquierda ember (señal
       que no depende solo del color de fondo). */
    QPushButton#sessionRow[active="true"] {{
        background-color: {t['ember_soft']};
        border-left: 2px solid {t['ember']}; }}
    QLabel#sessionTitle {{ font-size: 13px; }}
    QLabel#sessionMeta {{ color: {t['text_meta']}; font-size: 12px; }}
    QPushButton#sessionsToggle {{ background-color: {t['bg_surface']};
        color: {t['text_secondary']}; border: 1px solid {t['line']};
        border-radius: 9px; padding: 6px 12px; }}
    /* «Nueva conversación»: acción discreta (borde line, 36 px con su icono). */
    QPushButton#sessionsNew {{ background-color: transparent;
        color: {t['text_secondary']}; border: 1px solid {t['line']};
        border-radius: 9px; padding: 6px 12px; font-size: 13px;
        text-align: center; }}
    QPushButton#sessionsNew:hover {{ background-color: {t['bg_raised']};
        color: {t['text_primary']}; }}
    QPushButton#sessionsNew:focus {{ border: 1px solid {t['ember_focus']}; }}
    QPushButton#sessionsNew:disabled {{ color: {t['text_disabled']};
        border-color: {t['line']}; }}

    /* Tarjetas */
    QFrame#card {{ background-color: {t['bg_surface']};
        border: 1px solid {t['line']}; border-radius: 12px; }}
    QFrame#confirmCard {{ background-color: {t['bg_raised']};
        border: 1px solid {t['confirm']}; border-radius: 14px; }}
    QFrame#handsCard {{ background-color: {t['bg_surface']};
        border: 1px solid {t['line_strong']}; border-left: 3px solid {t['ember']}; border-radius: 12px; }}
    QFrame#handsCard[tone="attention"] {{ border-left-color: {t['confirm']};
        background-color: {t['bg_raised']}; }}
    QFrame#handsCard[tone="success"] {{ border-left-color: {t['ok']}; }}
    QFrame#handsCard[tone="danger"] {{ border-left-color: {t['danger']}; }}
    QLabel#handsTitle {{ color: {t['text_primary']}; font-size: 17px; font-weight: 600; }}
    QLabel#handsStatus {{ color: {t['text_secondary']}; font-size: 12px; }}
    QLabel#handsFeedback {{ color: {t['confirm']}; font-size: 13px; }}
    QPlainTextEdit#handsContext {{ background: {t['bg_quote']}; color: {t['text_secondary']};
        border: 1px solid {t['line']}; border-radius: 6px; padding: 8px; font-size: 13px; }}
    QPlainTextEdit#handsRequest {{ background: {t['bg_surface']}; color: {t['text_primary']};
        border: 1px solid {t['line_strong']}; border-radius: 10px; padding: 12px; font-size: 15px; }}
    QPlainTextEdit#handsRequest:focus, QPlainTextEdit#handsContext:focus {{ border-color: {t['ember']}; }}
    QPlainTextEdit#handsDiff {{ background: {t['bg_quote']}; color: {t['text_primary']};
        border: 1px solid {t['line']}; padding: 12px; font-family: {_MONO_FONT}; font-size: 13px; }}
    QTabWidget#handsTabs::pane {{ border: 1px solid {t['line']}; border-radius: 10px; }}
    QTabWidget#handsTabs QTabBar::tab {{ background: transparent; color: {t['text_secondary']};
        padding: 10px 18px; border-bottom: 2px solid transparent; }}
    QTabWidget#handsTabs QTabBar::tab:selected {{ color: {t['text_primary']}; border-bottom-color: {t['ember']}; }}
    QTabWidget#handsTabs QTabBar::tab:focus {{ background: {t['bg_raised']}; }}
    QListWidget#handsHistory {{ background: {t['bg_surface']}; border: 1px solid {t['line']};
        border-radius: 8px; outline: none; font-size: 13px; }}
    QListWidget#handsHistory::item {{ padding: 12px 10px; border-bottom: 1px solid {t['line']}; }}
    QListWidget#handsHistory::item:selected {{ color: {t['text_primary']}; background: {t['bg_raised']};
        border-left: 3px solid {t['ember']}; }}
    QListWidget#handsHistory::item:hover {{ background: {t['bg_raised']}; }}
    QListWidget#handsHistory:focus {{ border-color: {t['ember']}; }}
    QSplitter#handsActivitySplit::handle {{ background: {t['bg_base']}; }}
    QSplitter#handsActivitySplit::handle:hover {{ background: {t['line']}; }}
    QDialog#documentDialog[handsCenter="true"] QPushButton#primary {{
        background: {t['ember']}; color: {t['ink']}; border: 2px solid transparent;
        border-radius: 8px; padding: 7px 14px; font-weight: 600; }}
    QDialog#documentDialog[handsCenter="true"] QPushButton#primary:hover {{ background: {t['ember_press']}; }}
    QDialog#documentDialog[handsCenter="true"] QPushButton#primary:focus {{ border-color: {t['ink']}; }}
    QDialog#documentDialog[handsCenter="true"] QPushButton#primary:disabled {{
        background: {t['bg_raised']}; color: {t['text_disabled']}; }}
    QFrame#quote {{ background-color: {t['bg_quote']};
        border-radius: 8px; }}
    QFrame#userTurn {{ background-color: {t['bg_surface']};
        border-radius: 12px; }}

    /* Tipografía por rol */
    QLabel#display {{ font-size: 30px; font-weight: 350; }}
    QLabel#contextLine {{ color: {t['text_secondary']}; font-size: 16px; }}
    QLabel#body {{ font-size: 14px; }}
    QLabel#chatBody {{ font-size: 15px; }}
    /* UI-3 · el cuerpo del hilo tiene rol propio: `chatBody` lo usa también
       Estado, y subirle el tamaño habría cambiado una superficie ajena a
       este lote. El selector va por objectName y no por tipo porque el cuerpo
       de un turno NO es un QLabel: un QLabel no parte una cadena sin espacios
       y la recorta. */
    #threadBody {{ font-size: {HILO_PX}px; }}
    QTextEdit#threadBody {{ background: transparent; border: none;
        color: {t['text_primary']}; }}
    QLabel#cardTitle {{ color: {t['text_secondary']}; font-size: 12px;
        font-weight: 600; letter-spacing: 1px; }}
    QLabel#meta {{ color: {t['text_meta']}; font-size: 12px; }}
    QLabel#statusLine {{ color: {t['text_secondary']}; font-size: 13px; }}
    QLabel#emptyBody {{ color: {t['text_secondary']}; font-size: 16px; }}

    /* Botones (3 pesos de acción) */
    QPushButton#primary {{ background-color: {t['ember']}; color: {t['ink']};
        border: 2px solid transparent; border-radius: 9px;
        padding: 7px 18px; font-size: 13px; font-weight: 600; }}
    QPushButton#primary:hover {{ background-color: #EEA079; }}
    QPushButton#primary:pressed {{ background-color: {t['ember_press']}; }}
    QPushButton#primary:focus {{ border: 2px solid {t['ink']}; }}
    QPushButton#primary:disabled {{ background-color: {t['bg_raised']};
        color: {t['text_disabled']}; }}
    QPushButton#ghost {{ background-color: transparent;
        color: {t['text_primary']}; border: 1px solid {t['text_disabled']};
        border-radius: 9px; padding: 7px 16px; font-size: 13px; }}
    QPushButton#ghost:hover {{ background-color: {t['bg_raised']}; }}
    QPushButton#ghost:focus {{ border: 1px solid {t['ember_focus']}; }}
    QPushButton#ghost:disabled {{ color: {t['text_disabled']};
        border-color: {t['line']}; }}
    QPushButton#plain {{ background-color: transparent;
        color: {t['text_secondary']}; border: 2px solid transparent;
        border-radius: 9px; padding: 7px 12px; font-size: 13px; }}
    QPushButton#plain:hover {{ color: {t['text_primary']}; }}
    QPushButton#plain:focus {{ border: 2px solid {t['ember_focus']}; }}
    QPushButton#iconGhost {{ background-color: transparent;
        border: 2px solid transparent; border-radius: 8px; padding: 4px; }}
    QPushButton#iconGhost:hover {{ background-color: {t['bg_raised']}; }}
    QPushButton#iconGhost:focus {{ border: 2px solid {t['ember_focus']}; }}

    /* Fila de recordatorio: foco de teclado VISIBLE con borde Brasa reservado
       (transparente en reposo: no desplaza el layout). */
    QFrame#reminderRow {{ border: 2px solid transparent; border-radius: 8px; }}
    QFrame#reminderRow:focus {{ border: 2px solid {t['ember_focus']}; }}

    /* Memoria «Confianza»: selectores ESPECÍFICOS (no tocan superficies
       previas). Fila con foco Brasa reservado; detalle revelado con filete
       shield (aquí habla la privacidad); editor con la gramática del campo de
       chat; el ÚNICO botón danger de ASUNA es «Sí, olvídalo». */
    QFrame#memoryRow {{ border: 2px solid transparent; border-radius: 8px; }}
    /* UI-4-A · la fila cuyo detalle está abierto. Misma señal que la fila de
       sesión activa: superficie ember_soft MÁS filete ember a la izquierda,
       para que no dependa solo del color. Va ANTES de `:focus` a propósito:
       así el anillo de teclado sigue mandando sobre el borde y las dos
       señales conviven en vez de pisarse. */
    QFrame#memoryRow[revelado="true"] {{
        background-color: {t['ember_soft']};
        border-left: 2px solid {t['ember']}; }}
    QFrame#memoryRow:focus {{ border: 2px solid {t['ember_focus']}; }}
    /* UI-4-A · el filete entre filas, con el token compartido. */
    QWidget#memoryRowSep {{ background-color: {t['line']}; }}
    /* UI-4-A · el título de un grupo encabeza una SECCIÓN de la lista, así
       que se lee más que un rótulo de tarjeta. Rol propio: `cardTitle` lo
       comparten las otras cuatro superficies. */
    QLabel#memoryGroupTitle {{ color: {t['text_primary']}; font-size: 13px;
        font-weight: 600; letter-spacing: 1px; }}
    /* UI-4-B · el contenido revelado se lee como el hilo: mismo cuerpo de
       lectura (HILO_PX). Rol propio: `body` lo comparten cinco superficies. */
    QLabel#memoryDetailBody {{ font-size: {HILO_PX}px; }}
    /* UI-4-B · el aviso de ocultación: mismo texto siempre; cuando quedan
       segundos se enciende en ámbar, el color de lo que pide atención. */
    QLabel#memoryExpiry {{ color: {t['text_meta']}; font-size: 12px; }}
    QLabel#memoryExpiry[pronto="true"] {{ color: {t['confirm']}; font-size: 13px; }}
    /* UI-4-B · el contador del editor solo aparece cerca del tope: que se
       lea. Formato «N/2000» intacto. */
    QLabel#memoryCounter {{ color: {t['confirm']}; font-size: 13px; }}
    /* UI-4-B · la tarjeta de olvido se reconoce antes de leer el botón:
       misma tarjeta, filete danger a la izquierda. El botón sigue siendo el
       único danger de ASUNA. */
    QFrame#memoryForgetCard {{ background-color: {t['bg_surface']};
        border: 1px solid {t['line']}; border-left: 3px solid {t['danger']};
        border-radius: 12px; }}
    QFrame#memoryDetail {{ background-color: {t['bg_quote']};
        border-left: 2px solid {t['shield']}; border-radius: 8px; }}
    QTextEdit#memoryEditor {{ background-color: {t['bg_surface']};
        border: 2px solid {t['line']}; border-radius: 12px; padding: 8px 12px;
        color: {t['text_primary']}; font-size: 15px; }}
    QTextEdit#memoryEditor:focus {{ border: 2px solid {t['ember_focus']}; }}
    QTextEdit#memoryEditor:disabled {{ color: {t['text_disabled']}; }}
    QPushButton#forgetDanger {{ background-color: {t['danger']};
        color: {t['ink']}; border: 2px solid transparent; border-radius: 9px;
        padding: 7px 18px; font-size: 13px; font-weight: 600; }}
    QPushButton#forgetDanger:focus {{ border: 2px solid {t['ember_focus']}; }}
    QPushButton#forgetDanger:disabled {{ background-color: {t['bg_raised']};
        color: {t['text_disabled']}; }}

    /* Estado «Serenidad» (C9): selectores ADITIVOS específicos. Anillo de
       foco Brasa RESERVADO alrededor de cada tarjeta (transparente en
       reposo: no desplaza el layout; la tarjeta interior conserva su
       hairline). Las líneas técnicas usan la monoespaciada del Gate pero SIN
       la caja del frame (QLabel hereda de QFrame; gateTech las encajonaría). */
    QFrame#estadoCardFocus {{ border: 2px solid transparent;
        border-radius: 14px; }}
    QFrame#estadoCardFocus:focus {{ border: 2px solid {t['ember_focus']}; }}
    QLabel#estadoTech {{ color: {t['text_meta']}; font-family: {_MONO_FONT};
        font-size: 12px; background: transparent; border: none; }}

    /* UI-2 · Cabecera de contexto de Conversación. PRESENTA estado; no
       confirma nada ni crea otra máquina de confirmación. Solo tres reglas:
       las que esta cabecera consume. */
    QFrame#conversationHeader {{ background-color: {t['bg_base']};
        border-bottom: 1px solid {t['line']}; }}
    QLabel#surfaceTitle {{ font-size: 21px; font-weight: 400; }}
    /* «Hay algo esperándote»: NEUTRO a propósito. En ámbar se leería como una
       acción ya realizada, y una propuesta no lo es. Se distingue del chip de
       proveedor por su FORMA (superficie + borde visible), no por el color. */
    QLabel#conversationPending {{ background-color: {t['bg_raised']};
        color: {t['text_primary']}; border: 1px solid {t['text_meta']};
        border-radius: 11px; padding: 4px 12px; font-size: 13px;
        font-weight: 600; }}

    /* Chip de proveedor: SIEMPRE sereno (nunca ámbar completo). */
    QLabel#providerChip {{ background-color: {t['bg_raised']};
        color: {t['text_secondary']}; border: 1px solid {t['line']};
        border-radius: 12px; padding: 4px 12px; font-size: 12px; }}

    /* Banner: superficie neutra + filete ember (sin borde ámbar). */
    QFrame#banner {{ background-color: {t['bg_surface']};
        border: 1px solid {t['line']}; border-left: 3px solid {t['ember']};
        border-radius: 10px; }}
    QLabel#bannerText {{ color: {t['text_primary']}; font-size: 14px; }}

    /* Campo de chat */
    QTextEdit#chatInput {{ background-color: {t['bg_surface']};
        border: 2px solid {t['line']}; border-radius: 12px; padding: 8px 12px;
        color: {t['text_primary']}; font-size: 15px; }}
    QTextEdit#chatInput:focus {{ border: 2px solid {t['ember_focus']}; }}
    QTextEdit#chatInput:disabled {{ color: {t['text_disabled']}; }}

    /* Hebra de ASUNA (margen cálido) */
    QFrame#asunaThread {{ border-left: 2px solid {t['thread_edge']}; }}
    QLabel#incomplete {{ color: {t['text_meta']}; font-style: italic; }}
    QLabel#thinking {{ color: {t['text_secondary']}; font-size: 14px; }}

    /* Scrollbar Brasa: fino, sin flechas, sin pista clara (solo aparece en el
       hilo; el Gate y Hoy no tienen áreas de scroll). */
    QScrollBar:vertical {{ background: transparent; width: 8px; margin: 0px; }}
    QScrollBar::handle:vertical {{ background-color: {t['line_strong']};
        border-radius: 4px; min-height: 32px; }}
    QScrollBar::handle:vertical:hover {{
        background-color: {t['ember_scroll']}; }}
    QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{
        height: 0px; width: 0px; background: none; border: none; }}
    QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{
        background: transparent; }}
    QScrollBar:horizontal {{ height: 0px; background: transparent; }}

    /* Recordatorios: toggles de recurrencia/días (misma señal de «activo» que la
       fila de sesión: ember_soft + texto ember + borde ember). */
    QPushButton#recToggle {{ background-color: transparent;
        color: {t['text_secondary']}; border: 1px solid {t['line_strong']};
        border-radius: 9px; padding: 4px 12px; font-size: 13px; }}
    QPushButton#recToggle:hover {{ background-color: {t['bg_raised']}; }}
    /* Toggles semanales de UN carácter (L-D): sin padding horizontal. El
       4px 12px general dejaba ~8 px útiles en un botón fijo de 32 y recortaba
       los flancos de la «M» de martes hasta leerse como «V» (P1 de la
       auditoría visual). Solo cambia el padding: tamaño, colores, bordes y
       estados siguen siendo los del recToggle general. */
    QPushButton#recToggle[dia="true"] {{ padding: 4px 0px; }}
    /* Días de relleno del calendario (mes vecino): atenuados con el mismo
       token de texto apagado del resto de la interfaz. Va ANTES que checked/
       disabled para que esos estados sigan mandando. */
    QPushButton#recToggle[relleno="true"] {{ color: {t['text_disabled']}; }}
    QPushButton#recToggle:checked {{ background-color: {t['ember_soft']};
        color: {t['ember']}; border: 1px solid {t['ember']}; }}
    /* Día pasado: no elegible. Mismo par (texto apagado + borde tenue) que
       usan sessionsNew y ghost al deshabilitarse; ni un color nuevo. El estado
       NO se transmite solo por color: el nombre accesible dice «ya pasó». */
    QPushButton#recToggle:disabled {{ color: {t['text_disabled']};
        border-color: {t['line']}; }}
    QPushButton#recToggle:focus {{ border: 1px solid {t['ember_focus']}; }}

    /* Recordatorios: inputs del formulario (misma gramática que el campo de
       chat, aplicada a los widgets estándar por objectName). */
    QLineEdit#chatInput, QDateEdit#chatInput, QTimeEdit#chatInput, QDateTimeEdit#chatInput,
    QSpinBox#chatInput {{ background-color: {t['bg_surface']};
        border: 2px solid {t['line']}; border-radius: 10px; padding: 6px 10px;
        color: {t['text_primary']}; font-size: 14px; }}
    QLineEdit#chatInput:focus, QDateEdit#chatInput:focus, QDateTimeEdit#chatInput:focus,
    QTimeEdit#chatInput:focus, QSpinBox#chatInput:focus {{
        border: 2px solid {t['ember_focus']}; }}

    /* Native date picker popups also need an explicit Brasa palette. */
    QCalendarWidget QWidget {{ background-color: {t['bg_surface']};
        color: {t['text_primary']}; }}
    QCalendarWidget QAbstractItemView {{ background-color: {t['bg_surface']};
        alternate-background-color: {t['bg_raised']}; color: {t['text_primary']};
        selection-background-color: {t['ember']}; selection-color: {t['bg_base']}; }}
    QCalendarWidget QToolButton {{ background-color: {t['bg_raised']};
        color: {t['text_primary']}; min-height: 30px; padding: 2px 6px; }}
    QCalendarWidget QMenu {{ background-color: {t['bg_surface']}; color: {t['text_primary']}; }}
    QCalendarWidget QSpinBox {{ background-color: {t['bg_surface']}; color: {t['text_primary']}; }}

    QDialog#notesDialog {{ background-color: {t['bg_base']}; color: {t['text_primary']}; }}
    QDialog#documentDialog {{ background-color: {t['bg_base']}; color: {t['text_primary']}; }}
    QDialog#documentDialog QLineEdit, QDialog#documentDialog QComboBox,
    QDialog#documentDialog QAbstractItemView {{ background-color: {t['bg_surface']};
        color: {t['text_primary']}; border: 1px solid {t['line_strong']};
        selection-background-color: {t['ember']}; selection-color: {t['ink']}; }}
    QDialog#documentDialog QLineEdit, QDialog#documentDialog QComboBox {{ padding: 6px; }}
    QDialog#documentDialog QLineEdit:focus {{ border-color: {t['ember']}; }}
    QDialog#documentDialog QHeaderView::section {{ background-color: {t['bg_raised']};
        color: {t['text_secondary']}; border: 1px solid {t['line']}; padding: 6px; }}
    QDialog#documentDialog QPushButton, QDialog#documentDialog QToolButton {{
        background-color: {t['bg_raised']}; color: {t['text_primary']};
        border: 1px solid {t['line_strong']}; border-radius: 6px; padding: 6px 10px; }}
    QDialog#documentDialog QPushButton:focus, QDialog#documentDialog QToolButton:focus {{ border-color: {t['ember']}; }}
    QDialog#documentDialog QPushButton:hover, QDialog#documentDialog QToolButton:hover {{ background-color: {t['bg_surface']}; }}
    QDialog#documentDialog QPushButton:disabled, QDialog#documentDialog QToolButton:disabled {{ color: {t['text_disabled']}; }}

    /* Gate */
    QLabel#gateTitle {{ font-size: 24px; font-weight: 400; }}
    QLabel#gateWarm {{ color: {t['text_secondary']}; font-size: 15px; }}
    QFrame#gateTech {{ background-color: {t['bg_surface']};
        border: 1px solid {t['line']}; border-radius: 10px; }}
    QLabel#gateTech {{ color: {t['text_meta']}; font-family: {_MONO_FONT};
        font-size: 12px; }}
    QLabel#gateHint {{ color: {t['text_meta']}; font-size: 12px; }}

    /* Menú de la bandeja (SOLO #trayMenu; los QMenu del sistema no se tocan).
       El popup no hereda fondo de la ventana: sin regla propia quedaba fondo
       claro/nativo con texto claro heredado — ilegible (P1 del diagnóstico
       del cierre C10.7). Tokens Brasa existentes; objetivo vertical >= 32. */
    QMenu#trayMenu, QMenu#conversationMenu {{ background-color: {t['bg_surface']};
        color: {t['text_primary']};
        border: 1px solid {t['line_strong']}; border-radius: 10px;
        padding: 6px; }}
    QMenu#trayMenu::item, QMenu#conversationMenu::item {{ background: transparent;
        color: {t['text_primary']};
        padding: 8px 16px; border-radius: 6px; min-height: 24px; }}
    QMenu#trayMenu::item:selected, QMenu#conversationMenu::item:selected {{ background-color: {t['bg_raised']};
        color: {t['text_primary']}; }}
    QMenu#trayMenu::item:disabled, QMenu#conversationMenu::item:disabled {{ color: {t['text_disabled']}; }}
    QMenu#trayMenu::separator, QMenu#conversationMenu::separator {{ height: 1px; background: {t['line']};
        margin: 6px 8px; }}
    """
