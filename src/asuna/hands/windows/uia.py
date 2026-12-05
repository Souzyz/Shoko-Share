"""Cliente de UI Automation por ctypes puro (sin comtypes).

`IUIAutomation` se crea con `CoCreateInstance(CLSID_CUIAutomation)` en el hilo
trabajador del anfitrión (MTA) y sus métodos se llaman por la tabla virtual
con `WINFUNCTYPE`. Reglas de propiedad:
- todo elemento, arreglo, patrón, rango y condición obtenido se libera
  (`Release`) cuando deja de usarse;
- la tabla de refs se QUEDA con la referencia del elemento que describe
  (transferencia de propiedad, equivalente a AddRef + Release local) y la
  libera al descartar su época;
- cada BSTR se libera con `SysFreeString` y cada VARIANT con `VariantClear`.

Una ref («e<época>.<n>») solo vale mientras su identidad se pueda revalidar:
id de ejecución idéntico, mismo rol y mismo AutomationId, y la ventana de
nivel superior viva con el mismo pid (esto último lo comprueba el anfitrión).
"""

from __future__ import annotations

import ctypes
import re
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass
from typing import Callable

from asuna.hands.models import HandsError, Rect
from asuna.hands.windows import win32
from asuna.hands.windows.protocol import CONTROL_TYPES

# --- Identificadores COM ------------------------------------------------------

CLSID_CUIAUTOMATION = "{ff48dba4-60ef-4201-aa87-54103eef594e}"
IID_IUIAUTOMATION = "{30cbe57d-d9d0-452a-ab13-7ac5ac4825ee}"

PATTERN_INVOKE, PATTERN_VALUE, PATTERN_EXPANDCOLLAPSE = 10000, 10002, 10005
PATTERN_SELECTIONITEM, PATTERN_TEXT, PATTERN_TOGGLE = 10010, 10014, 10015
PATTERN_IIDS: dict[int, str] = {
    PATTERN_INVOKE: "{fb377fbe-8ea6-46d5-9c73-6499642d3059}",
    PATTERN_VALUE: "{a94cd8b1-0844-4cd6-9d2d-640537ab39e9}",
    PATTERN_EXPANDCOLLAPSE: "{619be086-1f4e-4ee4-bafa-210128738730}",
    PATTERN_SELECTIONITEM: "{a8efa66a-0fda-421a-9194-38021f3578ea}",
    PATTERN_TEXT: "{32eba289-3583-42c9-9c59-3b6d9a1e9b6a}",
    PATTERN_TOGGLE: "{94cf8058-9b8d-4ab9-8bfd-4cd0a33c8c70}",
}

# Propiedades cacheadas en cada nodo de la instantánea.
PROP_RUNTIME_ID = 30000
PROP_BOUNDING_RECT = 30001
PROP_PROCESS_ID = 30002
PROP_CONTROL_TYPE = 30003
PROP_NAME = 30005
PROP_HAS_FOCUS = 30008
PROP_FOCUSABLE = 30009
PROP_ENABLED = 30010
PROP_AUTOMATION_ID = 30011
PROP_CLASS_NAME = 30012
PROP_IS_PASSWORD = 30019
PROP_NATIVE_HWND = 30020
PROP_OFFSCREEN = 30022
PROP_TOGGLE_STATE = 30086  # TogglePattern.ToggleState
PROP_SELECTED = 30079  # SelectionItem.IsSelected
PROP_EXPAND_STATE = 30070  # ExpandCollapse.ExpandCollapseState
PROP_LEGACY_VALUE = 30093  # LegacyIAccessible.Value (URLs de enlaces Chromium)
# Disponibilidad de patrones → nombre del protocolo.
PATTERN_AVAILABLE_PROPS: tuple[tuple[int, str], ...] = (
    (30031, "invoke"), (30043, "value"), (30040, "text"), (30041, "toggle"),
    (30036, "selectionitem"), (30028, "expandcollapse"), (30033, "rangevalue"),
    (30034, "scroll"), (30044, "window"),
)
CACHED_PROPS: tuple[int, ...] = (
    PROP_RUNTIME_ID, PROP_BOUNDING_RECT, PROP_PROCESS_ID, PROP_CONTROL_TYPE, PROP_NAME,
    PROP_HAS_FOCUS, PROP_FOCUSABLE, PROP_ENABLED, PROP_AUTOMATION_ID, PROP_CLASS_NAME,
    PROP_IS_PASSWORD, PROP_NATIVE_HWND, PROP_OFFSCREEN, PROP_TOGGLE_STATE, PROP_LEGACY_VALUE,
    PROP_SELECTED, PROP_EXPAND_STATE,
) + tuple(p for p, _ in PATTERN_AVAILABLE_PROPS)

# HRESULT relevantes (sin signo).
UIA_E_ELEMENTNOTENABLED = 0x80040200
UIA_E_ELEMENTNOTAVAILABLE = 0x80040201
UIA_E_NOCLICKABLEPOINT = 0x80040202
UIA_E_NOTSUPPORTED = 0x80040204
UIA_E_INVALIDOPERATION = 0x80131509
UIA_E_TIMEOUT = 0x80131505
E_ACCESSDENIED = 0x80070005
_GONE_HRESULTS = frozenset({UIA_E_ELEMENTNOTAVAILABLE, 0x80010108, 0x800706BA, 0x800401FD, 0x80070578})

VT_EMPTY, VT_I4, VT_BSTR, VT_BOOL, VT_ARRAY = 0, 3, 8, 11, 0x2000
COINIT_MULTITHREADED = 0x0
CLSCTX_INPROC_SERVER = 0x1
TOGGLE_STATES = {0: "off", 1: "on", 2: "indeterminate"}
EXPAND_STATES = {0: "collapsed", 1: "expanded", 2: "partially_expanded", 3: "leaf"}

MAX_NAME = 1000
MAX_ID = 256
MAX_SNAPSHOT_VALUE = 2000
WIN32_LEAF_CLASSES = frozenset({"button", "static"})
WIN32_LEAF_ROLES = frozenset({"button", "checkbox", "radiobutton", "text", "image"})


# --- Estructuras COM ----------------------------------------------------------


class GUID(ctypes.Structure):
    _fields_ = [("Data1", ctypes.c_uint32), ("Data2", ctypes.c_uint16), ("Data3", ctypes.c_uint16),
                ("Data4", ctypes.c_ubyte * 8)]

    @classmethod
    def parse(cls, text: str) -> "GUID":
        return cls.from_buffer_copy(uuid.UUID(text).bytes_le)


class _BRECORD(ctypes.Structure):
    _fields_ = [("pvRecord", ctypes.c_void_p), ("pRecInfo", ctypes.c_void_p)]


class _VARIANT_UNION(ctypes.Union):
    _fields_ = [("llVal", ctypes.c_longlong), ("lVal", ctypes.c_int32), ("boolVal", ctypes.c_short),
                ("bstrVal", ctypes.c_void_p), ("parray", ctypes.c_void_p), ("rec", _BRECORD),
                ("dblVal", ctypes.c_double)]


class VARIANT(ctypes.Structure):
    """VARIANT de 24 bytes en x64 (se pasa por valor en CreatePropertyCondition)."""

    _fields_ = [("vt", ctypes.c_ushort), ("r1", ctypes.c_ushort), ("r2", ctypes.c_ushort),
                ("r3", ctypes.c_ushort), ("u", _VARIANT_UNION)]


class ComError(Exception):
    """HRESULT de fallo de una llamada COM (sin contenido)."""

    def __init__(self, hresult: int) -> None:
        super().__init__(f"HRESULT 0x{hresult & 0xFFFFFFFF:08X}")
        self.hresult = hresult & 0xFFFFFFFF


def hands_error_from_com(exc: ComError, *, attempted: bool = False) -> HandsError:
    code = exc.hresult
    if code in _GONE_HRESULTS:
        return HandsError("target_gone", "el elemento ya no existe", attempted=attempted)
    if code == UIA_E_ELEMENTNOTENABLED:
        return HandsError("unsupported", "el elemento está deshabilitado", attempted=attempted,
                          detail={"reason": "disabled"})
    if code in (UIA_E_NOTSUPPORTED, UIA_E_INVALIDOPERATION):
        return HandsError("pattern_unsupported", "el elemento no admite la acción", attempted=attempted)
    if code == UIA_E_TIMEOUT:
        return HandsError("timeout", "la aplicación no respondió", attempted=attempted)
    if code == E_ACCESSDENIED:
        return HandsError("unsupported", "acceso denegado por el sistema", attempted=attempted,
                          detail={"reason": "access_denied"})
    return HandsError("internal", "fallo de UI Automation", attempted=attempted,
                      detail={"hresult": f"0x{code:08X}"})


# --- Llamadas por tabla virtual ----------------------------------------------------

_PROTOS: dict[tuple, object] = {}


def _proto(restype, argtypes: tuple):
    key = (restype, argtypes)
    proto = _PROTOS.get(key)
    if proto is None:
        proto = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)
        _PROTOS[key] = proto
    return proto


def vcall(obj: int, index: int, argtypes: tuple = (), *args, restype=ctypes.c_long):
    """Llama al método `index` de la tabla virtual del objeto COM `obj`."""
    if not obj:
        raise ComError(0x80004003)  # E_POINTER
    vtbl = ctypes.cast(ctypes.c_void_p(obj), ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))[0]
    fn = _proto(restype, argtypes)(vtbl[index])
    return fn(obj, *args)


def check(hr: int) -> None:
    if hr < 0:
        raise ComError(hr)


def release(obj: int | None) -> None:
    if obj:
        vcall(obj, 2, (), restype=ctypes.c_ulong)


def add_ref(obj: int | None) -> None:
    if obj:
        vcall(obj, 1, (), restype=ctypes.c_ulong)


class _Ole:
    def __init__(self) -> None:
        ole32 = ctypes.WinDLL("ole32")
        oleaut32 = ctypes.WinDLL("oleaut32")
        P = ctypes.POINTER
        f = win32._fn
        self.CoInitializeEx = f(ole32, "CoInitializeEx", ctypes.c_long, ctypes.c_void_p, ctypes.c_uint32)
        self.CoUninitialize = f(ole32, "CoUninitialize", None)
        self.CoCreateInstance = f(ole32, "CoCreateInstance", ctypes.c_long, P(GUID), ctypes.c_void_p,
                                  ctypes.c_uint32, P(GUID), P(ctypes.c_void_p))
        self.SysAllocStringLen = f(oleaut32, "SysAllocStringLen", ctypes.c_void_p, ctypes.c_wchar_p,
                                   ctypes.c_uint)
        self.SysFreeString = f(oleaut32, "SysFreeString", None, ctypes.c_void_p)
        self.SysStringLen = f(oleaut32, "SysStringLen", ctypes.c_uint, ctypes.c_void_p)
        self.VariantClear = f(oleaut32, "VariantClear", ctypes.c_long, P(VARIANT))
        self.SafeArrayGetLBound = f(oleaut32, "SafeArrayGetLBound", ctypes.c_long, ctypes.c_void_p,
                                    ctypes.c_uint, P(ctypes.c_long))
        self.SafeArrayGetUBound = f(oleaut32, "SafeArrayGetUBound", ctypes.c_long, ctypes.c_void_p,
                                    ctypes.c_uint, P(ctypes.c_long))
        self.SafeArrayAccessData = f(oleaut32, "SafeArrayAccessData", ctypes.c_long, ctypes.c_void_p,
                                     P(ctypes.c_void_p))
        self.SafeArrayUnaccessData = f(oleaut32, "SafeArrayUnaccessData", ctypes.c_long, ctypes.c_void_p)
        self.SafeArrayDestroy = f(oleaut32, "SafeArrayDestroy", ctypes.c_long, ctypes.c_void_p)


_OLE: _Ole | None = None


def ole() -> _Ole:
    global _OLE
    win32.api()  # falla cerrado fuera de Windows
    if _OLE is None:
        _OLE = _Ole()
    return _OLE


def com_init_mta() -> None:
    hr = ole().CoInitializeEx(None, COINIT_MULTITHREADED)
    if hr < 0:
        raise HandsError("internal", "no se pudo iniciar COM")


def com_uninit() -> None:
    try:
        ole().CoUninitialize()
    except Exception:
        pass


def bstr_take(ptr: int | None) -> str:
    """Lee y libera un BSTR."""
    if not ptr:
        return ""
    o = ole()
    try:
        length = int(o.SysStringLen(ptr))
        return ctypes.wstring_at(ptr, length) if length else ""
    finally:
        o.SysFreeString(ptr)


def _safearray_ints(psa: int) -> tuple[int, ...]:
    o = ole()
    lower, upper = ctypes.c_long(), ctypes.c_long()
    check(o.SafeArrayGetLBound(psa, 1, ctypes.byref(lower)))
    check(o.SafeArrayGetUBound(psa, 1, ctypes.byref(upper)))
    count = upper.value - lower.value + 1
    if count <= 0:
        return ()
    data = ctypes.c_void_p()
    check(o.SafeArrayAccessData(psa, ctypes.byref(data)))
    try:
        values = ctypes.cast(data, ctypes.POINTER(ctypes.c_int32))
        return tuple(int(values[i]) for i in range(min(count, 64)))
    finally:
        o.SafeArrayUnaccessData(psa)


# --- Getters genéricos ------------------------------------------------------------


def get_ptr(obj: int, index: int, argtypes: tuple = (), *args) -> int:
    out = ctypes.c_void_p()
    check(vcall(obj, index, (*argtypes, ctypes.POINTER(ctypes.c_void_p)), *args, ctypes.byref(out)))
    return int(out.value or 0)


def get_bstr(obj: int, index: int) -> str:
    out = ctypes.c_void_p()
    check(vcall(obj, index, (ctypes.POINTER(ctypes.c_void_p),), ctypes.byref(out)))
    return bstr_take(out.value)


def get_int(obj: int, index: int) -> int:
    out = ctypes.c_int()
    check(vcall(obj, index, (ctypes.POINTER(ctypes.c_int),), ctypes.byref(out)))
    return int(out.value)


def get_bool(obj: int, index: int) -> bool:
    return get_int(obj, index) != 0


def get_rect(obj: int, index: int) -> Rect | None:
    out = win32.RECT()
    check(vcall(obj, index, (ctypes.POINTER(win32.RECT),), ctypes.byref(out)))
    rect = out.to_rect()
    return rect if rect.width > 0 and rect.height > 0 else None


# Índices de IUIAutomationElement.
EL_SET_FOCUS, EL_GET_RUNTIME_ID, EL_BUILD_UPDATED_CACHE = 3, 4, 9
EL_GET_CACHED_PROPERTY, EL_GET_CURRENT_PATTERN_AS = 12, 14
EL_CUR_PROCESS_ID, EL_CUR_CONTROL_TYPE, EL_CUR_NAME = 20, 21, 23
EL_CUR_HAS_FOCUS, EL_CUR_ENABLED, EL_CUR_AUTOMATION_ID = 26, 28, 29
EL_CUR_IS_PASSWORD, EL_CUR_NATIVE_HWND, EL_CUR_BOUNDING = 35, 36, 43
EL_CACHED_CONTROL_TYPE, EL_CACHED_NAME, EL_CACHED_HAS_FOCUS = 53, 55, 58
EL_CACHED_FOCUSABLE, EL_CACHED_ENABLED, EL_CACHED_AUTOMATION_ID = 59, 60, 61
EL_CACHED_CLASS_NAME, EL_CACHED_IS_PASSWORD, EL_CACHED_NATIVE_HWND, EL_CACHED_OFFSCREEN = 62, 67, 68, 70
EL_CACHED_BOUNDING, EL_GET_CLICKABLE_POINT = 75, 84
# IUIAutomation.
UIA_COMPARE_ELEMENTS, UIA_ELEMENT_FROM_POINT, UIA_GET_FOCUSED_ELEMENT = 3, 7, 8
UIA_ELEMENT_FROM_HANDLE_BUILD_CACHE = 10
UIA_CONTROL_VIEW_WALKER, UIA_RAW_VIEW_WALKER, UIA_CREATE_CACHE_REQUEST = 14, 16, 20
# IUIAutomationTreeWalker.
TW_GET_PARENT, TW_FIRST_CHILD_BUILD_CACHE, TW_NEXT_SIBLING_BUILD_CACHE = 3, 10, 12


# --- Tabla de refs ------------------------------------------------------------------

_REF_RE = re.compile(r"^e(\d{1,12})\.(\d{1,7})$")


def parse_ref(ref: object) -> tuple[int, int]:
    if not isinstance(ref, str):
        raise HandsError("invalid_args", "ref inválida")
    match = _REF_RE.match(ref)
    if match is None:
        raise HandsError("invalid_args", "ref inválida")
    return int(match.group(1)), int(match.group(2))


@dataclass
class RefEntry:
    ptr: int
    runtime_id: tuple[int, ...]
    hwnd: int
    pid: int
    role: str
    automation_id: str
    is_password: bool
    depth: int = 0
    parent: str | None = None

    def __repr__(self) -> str:
        return f"RefEntry(role={self.role!r}, hwnd={self.hwnd})"


class RefTable:
    """Refs de las últimas `keep` épocas; al descartar una época libera sus
    punteros. La base de época deriva del reloj para que las refs de un
    anfitrión anterior no choquen con las de uno nuevo."""

    def __init__(self, release_fn: Callable[[int], None], keep: int = 3,
                 first_epoch: int | None = None) -> None:
        self._release = release_fn
        self._keep = keep
        self._epochs: OrderedDict[int, dict[str, RefEntry]] = OrderedDict()
        self._next = first_epoch if first_epoch is not None else int(time.time() * 1000) % 10**9 + 1

    def new_epoch(self) -> int:
        epoch = self._next
        self._next += 1
        self._epochs[epoch] = {}
        while len(self._epochs) > self._keep:
            _old, entries = self._epochs.popitem(last=False)
            self._release_all(entries)
        return epoch

    def put(self, epoch: int, ref: str, entry: RefEntry) -> None:
        self._epochs[epoch][ref] = entry

    def get(self, ref: object) -> RefEntry | None:
        epoch, _n = parse_ref(ref)
        entries = self._epochs.get(epoch)
        return entries.get(ref) if entries else None  # type: ignore[arg-type]

    def epochs(self) -> tuple[int, ...]:
        return tuple(self._epochs)

    def __len__(self) -> int:
        return sum(len(e) for e in self._epochs.values())

    def clear(self) -> None:
        while self._epochs:
            _epoch, entries = self._epochs.popitem(last=False)
            self._release_all(entries)

    def _release_all(self, entries: dict[str, RefEntry]) -> None:
        for entry in entries.values():
            try:
                self._release(entry.ptr)
            except Exception:
                pass
            entry.ptr = 0


# --- Cliente --------------------------------------------------------------------------


class Uia:
    """IUIAutomation del hilo trabajador (debe llamarse siempre desde él)."""

    def __init__(self) -> None:
        o = ole()
        clsid, iid = GUID.parse(CLSID_CUIAUTOMATION), GUID.parse(IID_IUIAUTOMATION)
        out = ctypes.c_void_p()
        hr = o.CoCreateInstance(ctypes.byref(clsid), None, CLSCTX_INPROC_SERVER, ctypes.byref(iid),
                                ctypes.byref(out))
        if hr < 0 or not out.value:
            raise HandsError("internal", "UI Automation no está disponible")
        self.ptr = int(out.value)
        self.control_walker = get_ptr(self.ptr, UIA_CONTROL_VIEW_WALKER)
        self.raw_walker = get_ptr(self.ptr, UIA_RAW_VIEW_WALKER)
        self.cache = get_ptr(self.ptr, UIA_CREATE_CACHE_REQUEST)
        for prop in CACHED_PROPS:
            check(vcall(self.cache, 3, (ctypes.c_int,), prop))  # AddProperty
        self.refs = RefTable(release)
        self._pattern_iids = {pid: GUID.parse(text) for pid, text in PATTERN_IIDS.items()}

    def close(self) -> None:
        self.refs.clear()
        for name in ("cache", "raw_walker", "control_walker", "ptr"):
            ptr = getattr(self, name, 0)
            setattr(self, name, 0)
            try:
                release(ptr)
            except Exception:
                pass

    # --- lectura de un elemento cacheado ---------------------------------------

    def _cached_variant(self, el: int, prop: int):
        var = VARIANT()
        check(vcall(el, EL_GET_CACHED_PROPERTY, (ctypes.c_int, ctypes.POINTER(VARIANT)), prop,
                    ctypes.byref(var)))
        try:
            vt = var.vt
            if vt == VT_BOOL:
                return var.u.boolVal != 0
            if vt == VT_I4:
                return int(var.u.lVal)
            if vt == VT_BSTR:
                ptr = var.u.bstrVal
                return ctypes.wstring_at(ptr, min(int(ole().SysStringLen(ptr)), MAX_SNAPSHOT_VALUE)) if ptr else ""
            if vt == (VT_ARRAY | VT_I4) and var.u.parray:
                return _safearray_ints(var.u.parray)
            return None
        finally:
            ole().VariantClear(ctypes.byref(var))

    def _safe(self, fn, default):
        try:
            return fn()
        except (ComError, OSError, HandsError):
            return default

    def _cached_info(self, el: int) -> dict:
        ct = self._safe(lambda: get_int(el, EL_CACHED_CONTROL_TYPE), 0)
        info = {
            "role": CONTROL_TYPES.get(ct, "custom"),
            "name": self._safe(lambda: get_bstr(el, EL_CACHED_NAME), "")[:MAX_NAME],
            "automation_id": self._safe(lambda: get_bstr(el, EL_CACHED_AUTOMATION_ID), "")[:MAX_ID],
            "class_name": self._safe(lambda: get_bstr(el, EL_CACHED_CLASS_NAME), "")[:MAX_ID],
            "rect": self._safe(lambda: get_rect(el, EL_CACHED_BOUNDING), None),
            "enabled": self._safe(lambda: get_bool(el, EL_CACHED_ENABLED), False),
            "focusable": self._safe(lambda: get_bool(el, EL_CACHED_FOCUSABLE), False),
            "focused": self._safe(lambda: get_bool(el, EL_CACHED_HAS_FOCUS), False),
            "offscreen": self._safe(lambda: get_bool(el, EL_CACHED_OFFSCREEN), False),
            # Si no se puede saber, se trata como contraseña (falla cerrado: ni se
            # lee su valor ni se escribe en él).
            "is_password": self._safe(lambda: get_bool(el, EL_CACHED_IS_PASSWORD), True),
        }
        patterns = []
        for prop, name in PATTERN_AVAILABLE_PROPS:
            if self._safe(lambda p=prop: self._cached_variant(el, p), None) is True:
                patterns.append(name)
        info["patterns"] = patterns
        # Estado de la casilla leído de la caché (la misma lectura que hace
        # `element()` con una caché renovada): None si no se puede saber.
        toggle_state = None
        if "toggle" in patterns:
            raw_state = self._safe(lambda: self._cached_variant(el, PROP_TOGGLE_STATE), None)
            if isinstance(raw_state, int) and not isinstance(raw_state, bool):
                toggle_state = TOGGLE_STATES.get(raw_state)
        info["toggle_state"] = toggle_state
        selected = self._safe(lambda: self._cached_variant(el, PROP_SELECTED), None) if "selectionitem" in patterns else None
        info["selected"] = selected if isinstance(selected, bool) else None
        expanded = self._safe(lambda: self._cached_variant(el, PROP_EXPAND_STATE), None) if "expandcollapse" in patterns else None
        info["expand_state"] = EXPAND_STATES.get(expanded) if type(expanded) is int else None
        rid = self._safe(lambda: self._cached_variant(el, PROP_RUNTIME_ID), None)
        if not isinstance(rid, tuple) or not rid:
            rid = self._safe(lambda: self.runtime_id(el), ())
        info["runtime_id"] = rid
        value = None
        if "value" in patterns and not info["is_password"]:
            value = self._safe(lambda: self._value_of(el), None)
            if value is not None:
                value = value[:MAX_SNAPSHOT_VALUE]
        if value is None and info["role"] == "hyperlink" and not info["is_password"]:
            legacy = self._safe(lambda: self._cached_variant(el, PROP_LEGACY_VALUE), None)
            if isinstance(legacy, str) and legacy.startswith(("https://", "http://")):
                value = legacy[:MAX_SNAPSHOT_VALUE]
        info["value"] = value
        info["native_hwnd"] = self._safe(lambda: get_ptr(el, EL_CACHED_NATIVE_HWND), 0)
        return info

    @staticmethod
    def _is_win32_leaf(info: dict) -> bool:
        """Controles Win32 estándar sin hijos: el proxy de UIA no les expone
        partes, así que no se paga la consulta de «primer hijo» (~3 ms por nodo
        en ventanas con muchos HWND). Todo lo demás se recorre normalmente."""
        native = info.get("native_hwnd") or 0
        return (bool(native) and info["class_name"].lower() in WIN32_LEAF_CLASSES
                and info["role"] in WIN32_LEAF_ROLES and not win32.has_child_windows(native))

    def _value_of(self, el: int) -> str | None:
        vp = self._pattern(el, PATTERN_VALUE, required=False)
        if not vp:
            return None
        try:
            return get_bstr(vp, 4)  # CurrentValue
        finally:
            release(vp)

    def runtime_id(self, el: int) -> tuple[int, ...]:
        out = ctypes.c_void_p()
        check(vcall(el, EL_GET_RUNTIME_ID, (ctypes.POINTER(ctypes.c_void_p),), ctypes.byref(out)))
        if not out.value:
            return ()
        try:
            return _safearray_ints(out.value)
        finally:
            ole().SafeArrayDestroy(out.value)

    @staticmethod
    def _element_dict(ref: str, hwnd: int, info: dict, depth: int, parent: str | None) -> dict:
        rect = info["rect"]
        return {
            "ref": ref, "hwnd": hwnd, "role": info["role"], "name": info["name"],
            "automation_id": info["automation_id"], "class_name": info["class_name"],
            "rect": rect.to_list() if rect else None, "enabled": bool(info["enabled"]),
            "focusable": bool(info["focusable"]), "focused": bool(info["focused"]),
            "offscreen": bool(info["offscreen"]), "patterns": list(info["patterns"]),
            "value": info["value"], "is_password": bool(info["is_password"]),
            "depth": depth, "parent": parent, "toggle_state": info.get("toggle_state"),
            "selected": info.get("selected"), "expand_state": info.get("expand_state"),
        }

    # --- instantánea ----------------------------------------------------------

    def snapshot(self, hwnd: int, pid: int, max_nodes: int, max_depth: int,
                 should_stop: Callable[[], bool] = lambda: False) -> dict:
        try:
            root = get_ptr(self.ptr, UIA_ELEMENT_FROM_HANDLE_BUILD_CACHE, (ctypes.c_void_p, ctypes.c_void_p),
                           hwnd, self.cache)
        except ComError as exc:
            raise hands_error_from_com(exc) from None
        if not root:
            raise HandsError("target_gone", "la ventana ya no expone su árbol")
        epoch = self.refs.new_epoch()
        elements: list[dict] = []
        state = {"n": 0, "truncated": False}

        def first_child(el: int) -> int:
            return get_ptr(self.control_walker, TW_FIRST_CHILD_BUILD_CACHE, (ctypes.c_void_p, ctypes.c_void_p),
                           el, self.cache)

        def next_sibling(el: int) -> int:
            return get_ptr(self.control_walker, TW_NEXT_SIBLING_BUILD_CACHE,
                           (ctypes.c_void_p, ctypes.c_void_p), el, self.cache)

        def visit(el: int, depth: int, parent: str | None) -> None:
            # `el` es propiedad de visit: queda en la tabla de refs.
            state["n"] += 1
            ref = f"e{epoch}.{state['n']}"
            info = self._cached_info(el)
            self.refs.put(epoch, ref, RefEntry(el, tuple(info["runtime_id"]), hwnd, pid, info["role"],
                                               info["automation_id"], bool(info["is_password"]), depth,
                                               parent))
            elements.append(self._element_dict(ref, hwnd, info, depth, parent))
            if self._is_win32_leaf(info):
                return
            try:
                child = first_child(el)
            except ComError:
                state["truncated"] = True
                return
            if child and depth >= max_depth:
                release(child)
                state["truncated"] = True
                return
            while child:
                if state["n"] >= max_nodes or should_stop():
                    release(child)
                    state["truncated"] = True
                    return
                visit(child, depth + 1, ref)
                try:
                    child = next_sibling(child)
                except ComError:
                    state["truncated"] = True
                    return

        visit(root, 0, None)
        return {"epoch": epoch, "elements": elements, "truncated": state["truncated"]}

    # --- revalidación y acciones ---------------------------------------------------

    def revalidate(self, entry: RefEntry) -> None:
        """Identidad del elemento: id de ejecución, rol y AutomationId."""
        if not entry.ptr:
            raise HandsError("target_gone", "la ref ya no es válida")
        try:
            rid = self.runtime_id(entry.ptr)
            role = CONTROL_TYPES.get(get_int(entry.ptr, EL_CUR_CONTROL_TYPE), "custom")
            aid = get_bstr(entry.ptr, EL_CUR_AUTOMATION_ID)[:MAX_ID]
        except ComError as exc:
            raise hands_error_from_com(exc) from None
        if not rid:
            raise HandsError("target_gone", "el elemento ya no existe")
        if rid != entry.runtime_id or role != entry.role or aid != entry.automation_id:
            raise HandsError("target_changed", "el elemento cambió de identidad")

    def element_dict(self, ref: str, entry: RefEntry) -> dict:
        try:
            fresh = get_ptr(entry.ptr, EL_BUILD_UPDATED_CACHE, (ctypes.c_void_p,), self.cache)
        except ComError as exc:
            raise hands_error_from_com(exc) from None
        try:
            info = self._cached_info(fresh)
        finally:
            release(fresh)
        return self._element_dict(ref, entry.hwnd, info, entry.depth, entry.parent)

    def is_password(self, entry: RefEntry) -> bool:
        if entry.is_password:
            return True
        try:
            return get_bool(entry.ptr, EL_CUR_IS_PASSWORD)
        except ComError as exc:
            raise hands_error_from_com(exc) from None

    def is_enabled(self, entry: RefEntry) -> bool:
        try:
            return get_bool(entry.ptr, EL_CUR_ENABLED)
        except ComError as exc:
            raise hands_error_from_com(exc) from None

    def _pattern(self, el: int, pattern_id: int, *, required: bool = True) -> int:
        iid = self._pattern_iids[pattern_id]
        out = ctypes.c_void_p()
        hr = vcall(el, EL_GET_CURRENT_PATTERN_AS, (ctypes.c_int, ctypes.POINTER(GUID),
                                                   ctypes.POINTER(ctypes.c_void_p)),
                   pattern_id, ctypes.byref(iid), ctypes.byref(out))
        if hr < 0:
            if (hr & 0xFFFFFFFF) in _GONE_HRESULTS:
                raise HandsError("target_gone", "el elemento ya no existe")
            if required:
                raise HandsError("pattern_unsupported", "el elemento no admite la acción")
            return 0
        if not out.value:
            if required:
                raise HandsError("pattern_unsupported", "el elemento no admite la acción")
            return 0
        return int(out.value)

    def _effect(self, obj: int, index: int, argtypes: tuple = (), *args) -> None:
        """Llamada con efecto: un fallo se reporta como intentado."""
        try:
            check(vcall(obj, index, argtypes, *args))
        except ComError as exc:
            raise hands_error_from_com(exc, attempted=True) from None

    def _require_enabled(self, entry: RefEntry) -> None:
        if not self.is_enabled(entry):
            raise HandsError("unsupported", "el elemento está deshabilitado", detail={"reason": "disabled"})

    def set_value(self, entry: RefEntry, text: str) -> str:
        if self.is_password(entry):
            raise HandsError("policy_denied", "Manos nunca escribe en campos de contraseña")
        vp = self._pattern(entry.ptr, PATTERN_VALUE)
        try:
            try:
                read_only = get_bool(vp, 5)  # CurrentIsReadOnly
            except ComError as exc:
                raise hands_error_from_com(exc) from None
            if read_only:
                raise HandsError("read_only", "el campo es de solo lectura")
            self._require_enabled(entry)
            o = ole()
            bstr = o.SysAllocStringLen(text, len(text.encode("utf-16-le")) // 2)
            if not bstr:
                raise HandsError("internal", "sin memoria para el texto")
            try:
                self._effect(vp, 3, (ctypes.c_void_p,), bstr)  # SetValue
            finally:
                o.SysFreeString(bstr)
            try:
                return get_bstr(vp, 4)
            except ComError as exc:
                raise hands_error_from_com(exc, attempted=True) from None
        finally:
            release(vp)

    def invoke(self, entry: RefEntry) -> None:
        ip = self._pattern(entry.ptr, PATTERN_INVOKE)
        try:
            self._require_enabled(entry)
            self._effect(ip, 3)
        finally:
            release(ip)

    def toggle(self, entry: RefEntry, settle_s: float = 1.0) -> str:
        """Alterna y devuelve el estado leído DESPUÉS del efecto. Los proxies
        Win32 aplican el clic de forma asíncrona, así que se espera (acotado)
        a que el estado cambie; si no cambia, se devuelve el que haya."""
        tp = self._pattern(entry.ptr, PATTERN_TOGGLE)
        try:
            self._require_enabled(entry)
            try:
                before = get_int(tp, 4)  # CurrentToggleState
            except ComError as exc:
                raise hands_error_from_com(exc) from None
            self._effect(tp, 3)
            try:
                state = get_int(tp, 4)
                deadline = time.monotonic() + settle_s
                while state == before and time.monotonic() < deadline:
                    time.sleep(0.03)
                    state = get_int(tp, 4)
                return TOGGLE_STATES.get(state, "indeterminate")
            except ComError as exc:
                raise hands_error_from_com(exc, attempted=True) from None
        finally:
            release(tp)

    def select(self, entry: RefEntry) -> None:
        sp = self._pattern(entry.ptr, PATTERN_SELECTIONITEM)
        try:
            self._require_enabled(entry)
            self._effect(sp, 3)
        finally:
            release(sp)

    def expand(self, entry: RefEntry, expand: bool) -> None:
        ep = self._pattern(entry.ptr, PATTERN_EXPANDCOLLAPSE)
        try:
            self._require_enabled(entry)
            self._effect(ep, 3 if expand else 4)
        finally:
            release(ep)

    def read_text(self, entry: RefEntry, max_chars: int) -> tuple[str, bool, str]:
        if self.is_password(entry):
            raise HandsError("policy_denied", "Manos nunca lee campos de contraseña")
        text: str | None = None
        source = "name"
        try:
            vp = self._pattern(entry.ptr, PATTERN_VALUE, required=False)
            if vp:
                try:
                    text, source = get_bstr(vp, 4), "value"
                finally:
                    release(vp)
            if text is None:
                tp = self._pattern(entry.ptr, PATTERN_TEXT, required=False)
                if tp:
                    try:
                        rng = get_ptr(tp, 7)  # DocumentRange
                        try:
                            out = ctypes.c_void_p()
                            check(vcall(rng, 12, (ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)),
                                        max_chars + 1, ctypes.byref(out)))
                            text, source = bstr_take(out.value), "text"
                        finally:
                            release(rng)
                    finally:
                        release(tp)
            if text is None:
                text, source = get_bstr(entry.ptr, EL_CUR_NAME), "name"
        except ComError as exc:
            raise hands_error_from_com(exc) from None
        truncated = len(text) > max_chars
        return text[:max_chars], truncated, source

    def set_focus(self, entry: RefEntry) -> None:
        try:
            check(vcall(entry.ptr, EL_SET_FOCUS))
        except ComError as exc:
            raise hands_error_from_com(exc) from None

    def has_focus(self, entry: RefEntry) -> bool:
        try:
            return get_bool(entry.ptr, EL_CUR_HAS_FOCUS)
        except ComError as exc:
            raise hands_error_from_com(exc) from None

    def focus_state(self) -> tuple[tuple[int, ...], bool]:
        """(id de ejecución, es contraseña) del elemento con el foco del teclado.

        Falla CERRADO: si UI Automation no puede decir qué elemento tiene el
        foco, su identidad o si es una contraseña, lanza `policy_denied` con
        detail.reason `focus_unknown` (nadie escribe a ciegas)."""
        def unknown() -> HandsError:
            return HandsError("policy_denied", "no se pudo comprobar el elemento con el foco",
                              detail={"reason": "focus_unknown"})

        try:
            el = get_ptr(self.ptr, UIA_GET_FOCUSED_ELEMENT)
        except ComError:
            raise unknown() from None
        if not el:
            raise unknown()
        try:
            is_password = get_bool(el, EL_CUR_IS_PASSWORD)
            rid = self.runtime_id(el)
        except ComError:
            raise unknown() from None
        finally:
            release(el)
        if not rid:
            raise unknown()
        return rid, is_password

    def focused_is_password(self) -> bool:
        """¿El elemento con el foco es una contraseña? Si no se sabe, True."""
        try:
            return self.focus_state()[1]
        except HandsError:
            return True

    def current_rect(self, entry: RefEntry) -> Rect | None:
        try:
            return get_rect(entry.ptr, EL_CUR_BOUNDING)
        except ComError as exc:
            raise hands_error_from_com(exc) from None

    def clickable_point(self, entry: RefEntry) -> tuple[int, int] | None:
        point, got = win32.POINT(), ctypes.c_int(0)
        hr = vcall(entry.ptr, EL_GET_CLICKABLE_POINT, (ctypes.POINTER(win32.POINT), ctypes.POINTER(ctypes.c_int)),
                   ctypes.byref(point), ctypes.byref(got))
        if hr < 0 or not got.value:
            return None
        return int(point.x), int(point.y)

    def point_hits(self, entry: RefEntry, x: int, y: int, max_steps: int = 64) -> bool:
        """¿El elemento en (x, y) es `entry` o uno de sus descendientes?"""
        try:
            el = get_ptr(self.ptr, UIA_ELEMENT_FROM_POINT, (win32.POINT,), win32.POINT(x, y))
        except ComError:
            return False
        steps = 0
        try:
            while el and steps < max_steps:
                same = ctypes.c_int(0)
                hr = vcall(self.ptr, UIA_COMPARE_ELEMENTS, (ctypes.c_void_p, ctypes.c_void_p,
                                                            ctypes.POINTER(ctypes.c_int)),
                           el, entry.ptr, ctypes.byref(same))
                if hr >= 0 and same.value:
                    return True
                try:
                    parent = get_ptr(self.raw_walker, TW_GET_PARENT, (ctypes.c_void_p,), el)
                except ComError:
                    parent = 0
                release(el)
                el = parent
                steps += 1
            return False
        finally:
            release(el)
