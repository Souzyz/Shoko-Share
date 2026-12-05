"""Protocolo del proceso anfitrión de Windows (JSON por líneas, UTF-8).

El anfitrión (`python -m asuna.hands.windows.host --parent-pid N`) aísla UI
Automation, Win32, la captura, los ganchos de entrada y el atajo global en un
proceso propio: si un control de otra aplicación se cuelga, el proceso de
Shoko lo mata y lo reinicia sin bloquear Qt. El proceso es «per-monitor DPI
aware (v2)»: todas las coordenadas son píxeles físicos del escritorio virtual.

Mensajes:
- Petición  (Shoko → anfitrión): {"id": int, "op": str, "args": {...}}
- Respuesta (anfitrión → Shoko): {"id": int, "ok": true, "result": {...}}
                                 {"id": int, "ok": false, "error": {"code": str,
                                  "message": str, "attempted": bool, "detail": {...}}}
- Evento    (anfitrión → Shoko): {"event": str, "data": {...}}

Operaciones (args → result). `expect_pid` protege contra la reutilización de
un HWND: si la ventana ya no pertenece a ese proceso, error `target_changed`.

- hello {} → {pid, version, dpi_awareness, protected_pids}
- protect {pids} → {protected_pids}
- monitors {} → {monitors: [{index, device, primary, rect, work, dpi, scale}]}
- windows {include_minimized, include_protected} → {windows: [WINDOW]}
- window_info {hwnd} → {window: WINDOW}
- launch {path, args, cwd} → {pid}
- wait_window {pids, process_names, class_names, title_contains, exclude_hwnds,
               timeout_s} → {window: WINDOW | null}
- focus {hwnd, expect_pid} → {window}
- place {hwnd, expect_pid, rect|null, state|null, monitor|null} → {window}
- close {hwnd, expect_pid} → {closed}
- snapshot {hwnd, expect_pid, max_nodes, max_depth} → {epoch, elements: [ELEMENT], truncated}
- element {ref, hwnd|null, expect_pid|null} → {element: ELEMENT}
- set_value {ref, text, hwnd|null, expect_pid|null} → {value}
- invoke {ref, hwnd|null, expect_pid|null} → {}
- toggle {ref, hwnd|null, expect_pid|null} → {state}
- select {ref, hwnd|null, expect_pid|null} → {}
- expand {ref, expand, hwnd|null, expect_pid|null} → {}
- read_text {ref, max_chars, hwnd|null, expect_pid|null} → {text, truncated, source}
- type_text {hwnd, expect_pid, text, ref|null, caret, per_char_delay_ms} → {sent, total}
- keys {hwnd, expect_pid, keys: [str]} → {}
- click {hwnd, expect_pid, ref|null, point|null, capture_id|null, button, double} → {}
- capture {hwnd|null, monitor|null, max_width} → {capture_id, rect, width, height, png_b64}
- guard_start {watch_input, hotkey|null} → {hotkey_registered}
- guard_arm {} → {}
- guard_status {} → {input_since_arm, last_input_kind, running, failed}
- guard_stop {} → {}
- stop {} → {}          (se atiende sin cola: activa el interruptor de parada)
- reset_stop {} → {}
- cancel {id} → {}      (sin cola: la petición `id` no empieza o se interrumpe)
- shutdown {} → {}

Reglas de las operaciones:
- Refs ligadas a su ventana: cada ref recuerda la ventana (hwnd + pid) de la
  instantánea que la produjo. Con `hwnd`/`expect_pid` (ambos o ninguno), una
  ref de OTRA ventana o de otro proceso da `target_changed`; la ventana debe
  seguir existiendo (si no, `target_gone`), ser de `expect_pid` y no estar
  protegida. `type_text` y `click` con ref aplican siempre esa misma regla con
  su `hwnd`/`expect_pid`. Todo antes de cualquier efecto (`attempted=false`).
- Protegidos: el pid padre (la ventana principal de Shoko, SIN sus hijos: el
  navegador CDP o los servidores que lance una tarea no se protegen por ser
  hijos), el propio anfitrión, y los pids de `protect` (reemplaza el conjunto)
  CON sus descendientes. Una ventana se protege si su pid o su pid efectivo
  (`app_pid`) lo están.
- `app_pid`/`app_process`: en marcos compartidos (ApplicationFrameWindow de
  ApplicationFrameHost, apps de la Tienda) son el proceso de la CoreWindow
  hija que pinta el contenido (p. ej. calculatorapp.exe); 0/"" si no hay (otra
  clase, o la app suspendida sacó su CoreWindow del marco). `wait_window`
  compara pids y nombres con el pid del marco Y con el efectivo.
- App colgada (IsHungAppWindow del marco o de su CoreWindow): `focus`,
  `place`, `close`, `snapshot`, las operaciones por ref y la entrada se niegan
  antes del efecto con `timeout` y detail.reason `hung`.
- Entrada (`type_text`, `keys`, `click`): se niega sin efecto si el usuario mantiene
  un modificador, si el guardián vio entrada desde el armado, si el guardián
  pedido murió o quedó ciego (`unsupported`, detail.reason `guard_down` o
  `guard_blind`) o si el elemento con el foco es una contraseña o no se puede
  comprobar (`policy_denied`, detail.reason `password_field` o
  `focus_unknown`). Antes de CADA carácter o acorde se revalidan la ventana
  (hwnd + pid), el primer plano estricto, la parada, la cancelación, al usuario y
  el foco; en `type_text` el foco además no puede cambiar de elemento
  (`target_changed`, detail.reason `focus_changed`). Las negativas a mitad
  llevan `attempted=true` y detail {sent, total}.
- `keys` nunca envía la parada, la atención segura, bloquear, ni atajos
  globales que saquen de la ventana (tecla Windows, alt+tab, alt+esc,
  ctrl+esc, ctrl+shift+esc).
- `launch` solo ejecuta `.exe` (un `.bat`/`.cmd` pasaría sus argumentos por
  cmd.exe, que interpreta metacaracteres).

WINDOW  = {hwnd, pid, process, title, class_name, rect, monitor, visible,
           minimized, maximized, foreground, protected, app_pid, app_process}
ELEMENT = {ref, hwnd, role, name, automation_id, class_name, rect|null, enabled,
           focusable, focused, offscreen, patterns, value|null, is_password,
           depth, parent|null, toggle_state: "on"|"off"|"indeterminate"|null,
           selected: bool|null,
           expand_state: "collapsed"|"expanded"|"partially_expanded"|"leaf"|null}

`toggle_state` sale de TogglePattern.ToggleState (en `snapshot` y, renovado,
en `element`); `toggle` devuelve el estado leído DESPUÉS del efecto, así que
un estado igual al anterior significa que la app no cambió la casilla.

Eventos: user_input {kind: "keyboard"|"mouse", injected: bool},
hotkey {name: "stop"}, display_changed {}, guard_error {code: input_hooks_failed
| input_hooks_blind | guard_exited | guard_failed, kind?}.

La entrada que inyecta el propio anfitrión lleva `dwExtraInfo = INJECT_TAG`;
cualquier otra entrada (física o inyectada por otro programa) cuenta como
intervención del usuario mientras el guardián está armado.
"""

from __future__ import annotations

PROTOCOL_VERSION = 2
INJECT_TAG = 0x53484F4B  # «SHOK»

MUTATING_OPS: frozenset[str] = frozenset({
    "launch", "focus", "place", "close", "set_value", "invoke", "toggle", "select",
    "expand", "type_text", "keys", "click",
})
READ_OPS: frozenset[str] = frozenset({
    "hello", "protect", "monitors", "windows", "window_info", "wait_window", "snapshot",
    "element", "read_text", "capture", "guard_start", "guard_arm", "guard_status",
    "guard_stop", "stop", "reset_stop", "cancel", "shutdown",
})
# Se atienden en el hilo lector del anfitrión, sin pasar por la cola.
IMMEDIATE_OPS: frozenset[str] = frozenset({"stop", "reset_stop", "cancel", "shutdown"})
ALL_OPS: frozenset[str] = MUTATING_OPS | READ_OPS

# Plazos por operación (s) que aplica el cliente; al vencer, el anfitrión se
# reinicia y una operación mutante queda con resultado incierto.
DEFAULT_TIMEOUTS: dict[str, float] = {
    "hello": 10.0, "wait_window": 35.0, "snapshot": 20.0, "type_text": 120.0,
    "capture": 15.0, "launch": 15.0, "close": 10.0,
}
FALLBACK_TIMEOUT_S = 10.0

# Roles UIA (ControlType) con nombre estable en minúsculas.
CONTROL_TYPES: dict[int, str] = {
    50000: "button", 50001: "calendar", 50002: "checkbox", 50003: "combobox",
    50004: "edit", 50005: "hyperlink", 50006: "image", 50007: "listitem",
    50008: "list", 50009: "menu", 50010: "menubar", 50011: "menuitem",
    50012: "progressbar", 50013: "radiobutton", 50014: "scrollbar", 50015: "slider",
    50016: "spinner", 50017: "statusbar", 50018: "tab", 50019: "tabitem",
    50020: "text", 50021: "toolbar", 50022: "tooltip", 50023: "tree",
    50024: "treeitem", 50025: "custom", 50026: "group", 50027: "thumb",
    50028: "datagrid", 50029: "dataitem", 50030: "document", 50031: "splitbutton",
    50032: "window", 50033: "pane", 50034: "header", 50035: "headeritem",
    50036: "table", 50037: "titlebar", 50038: "separator", 50039: "semanticzoom",
    50040: "appbar",
}
PATTERNS: dict[int, str] = {
    10000: "invoke", 10001: "selection", 10002: "value", 10003: "rangevalue",
    10004: "scroll", 10005: "expandcollapse", 10006: "grid", 10007: "griditem",
    10009: "window", 10010: "selectionitem", 10014: "text", 10015: "toggle",
    10016: "transform", 10018: "legacyiaccessible",
}
