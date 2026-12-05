"""Anfitrión de escritorio de Manos (Windows): invariantes del protocolo,
funciones puras y cliente asíncrono contra un anfitrión FALSO que habla el
protocolo. Nada de aquí toca ventanas reales, la papelera ni la red.

Las pruebas reales (escritorio, app de prueba, guardián) viven en
`test_hands_windows_live.py` con doble candado.
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import struct
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import zlib
from pathlib import Path

import pytest

from asuna.hands.models import ERROR_CODES, HandsError, Rect
from asuna.hands.ports import DesktopPort, WindowMatch
from asuna.hands.windows import capture as cap_mod
from asuna.hands.windows import host as host_mod
from asuna.hands.windows import protocol as P
from asuna.hands.windows import win32
from asuna.hands.windows.host_client import WindowsHost, ref_epoch, scrub_env, window_from_dict
from asuna.hands.windows.uia import RefEntry, RefTable, parse_ref

only_windows = pytest.mark.skipif(os.name != "nt", reason="solo Windows; otras plataformas fallan cerrado")


# --- Invariantes del protocolo ------------------------------------------------------


def test_op_sets_are_disjoint_and_complete():
    assert not (P.MUTATING_OPS & P.READ_OPS)
    documented = set()
    for line in (P.__doc__ or "").splitlines():
        stripped = line.strip()
        if stripped.startswith("- ") and "{" in stripped:
            name = stripped[2:].split(" ", 1)[0]
            if name.replace("_", "").isalpha() and name.islower():
                documented.add(name)
    assert documented == set(P.ALL_OPS)


def test_host_dispatch_covers_every_op():
    assert host_mod.QUEUED_OPS | host_mod.IMMEDIATE_OPS == P.ALL_OPS
    host = host_mod.Host(0, io.BytesIO())
    assert set(host._handlers) == set(host_mod.QUEUED_OPS)
    assert host_mod.IMMEDIATE_OPS == P.IMMEDIATE_OPS == {"stop", "reset_stop", "cancel", "shutdown"}
    assert P.IMMEDIATE_OPS <= P.READ_OPS


def test_client_implements_desktop_port():
    assert isinstance(WindowsHost(), DesktopPort)


def test_inject_tag_and_timeouts():
    assert P.INJECT_TAG == 0x53484F4B
    assert set(P.DEFAULT_TIMEOUTS) <= P.ALL_OPS
    assert P.FALLBACK_TIMEOUT_S > 0


# --- Acordes --------------------------------------------------------------------------


@pytest.mark.parametrize("text, mods, key, vk, ext", [
    ("ctrl+shift+s", ("ctrl", "shift"), "s", 0x53, False),
    ("Shift+Ctrl+S", ("ctrl", "shift"), "s", 0x53, False),
    ("enter", (), "enter", 0x0D, False),
    ("return", (), "enter", 0x0D, False),
    ("f5", (), "f5", 0x74, False),
    ("alt+f4", ("alt",), "f4", 0x73, False),
    ("win+up", ("win",), "up", 0x26, True),
    ("ctrl + end", ("ctrl",), "end", 0x23, True),
    ("win", (), "win", 0x5B, True),
    ("ctrl+alt+shift+f12", ("ctrl", "alt", "shift"), "f12", 0x7B, False),
    ("ctrl+0", ("ctrl",), "0", 0x30, False),
])
def test_parse_chord(text, mods, key, vk, ext):
    chord = win32.parse_chord(text)
    assert (chord.mods, chord.key, chord.vk, chord.extended) == (mods, key, vk, ext)


@pytest.mark.parametrize("text", ["", "ctrl+", "+a", "ctrl+ctrl+a", "a+b", "ctrl+shift", "hyper+a",
                                  "ctrl+ñ", None, 5, "x" * 80])
def test_parse_chord_rejects(text):
    with pytest.raises(HandsError) as info:
        win32.parse_chord(text)
    assert info.value.code == "invalid_args"


def test_chord_denial():
    stop = win32.parse_chord("ctrl+alt+end")
    assert win32.chord_denial(win32.parse_chord("alt+ctrl+end"), stop) == "stop_hotkey"
    assert win32.chord_denial(win32.parse_chord("ctrl+alt+delete"), None) == "secure_attention"
    assert win32.chord_denial(win32.parse_chord("ctrl+alt+shift+del"), None) == "secure_attention"
    assert win32.chord_denial(win32.parse_chord("win+l"), None) == "lock_workstation"
    assert win32.chord_denial(win32.parse_chord("win+shift+l"), None) == "lock_workstation"
    assert win32.chord_denial(win32.parse_chord("alt+f4"), stop) is None
    assert win32.chord_denial(win32.parse_chord("ctrl+l"), stop) is None
    # Atajos globales que sacan la entrada de la ventana objetivo (defensa en
    # profundidad: la política del núcleo también los niega).
    for text in ("win", "win+r", "win+up", "win+d", "alt+tab", "alt+shift+tab", "ctrl+alt+tab",
                 "ctrl+esc", "ctrl+shift+esc", "alt+esc"):
        assert win32.chord_denial(win32.parse_chord(text), stop) == "global_shortcut", text
    for text in ("ctrl+tab", "tab", "shift+tab", "esc", "ctrl+shift+s", "enter"):
        assert win32.chord_denial(win32.parse_chord(text), stop) is None, text


def test_chord_sequence_presses_and_releases_in_mirror_order():
    seq = win32.chord_sequence(win32.parse_chord("ctrl+shift+s"))
    assert seq == [(0x11, False, False), (0x10, False, False), (0x53, False, False),
                   (0x53, True, False), (0x10, True, False), (0x11, True, False)]
    assert win32.chord_sequence(win32.parse_chord("win")) == [(0x5B, False, True), (0x5B, True, True)]


def test_hotkey_flags():
    chord = win32.parse_chord("ctrl+alt+shift+f12")
    assert chord.hotkey_mods == 0x1 | 0x2 | 0x4


# --- PNG ----------------------------------------------------------------------------------


def _png_chunks(data: bytes) -> list[tuple[bytes, bytes]]:
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    pos, out = 8, []
    while pos < len(data):
        (length,) = struct.unpack(">I", data[pos:pos + 4])
        kind = data[pos + 4:pos + 8]
        body = data[pos + 8:pos + 8 + length]
        (crc,) = struct.unpack(">I", data[pos + 8 + length:pos + 12 + length])
        assert crc == zlib.crc32(kind + body) & 0xFFFFFFFF
        out.append((kind, body))
        pos += 12 + length
    return out


def test_png_encoder_round_trip():
    width, height = 3, 2
    rgb = bytes(range(width * height * 3))
    png = cap_mod.encode_png(width, height, rgb)
    chunks = _png_chunks(png)
    assert [k for k, _ in chunks] == [b"IHDR", b"IDAT", b"IEND"]
    w, h, depth, color, comp, flt, inter = struct.unpack(">IIBBBBB", chunks[0][1])
    assert (w, h, depth, color, comp, flt, inter) == (3, 2, 8, 2, 0, 0, 0)
    raw = zlib.decompress(chunks[1][1])
    assert len(raw) == (width * 3 + 1) * height
    rows = [raw[i * (width * 3 + 1):(i + 1) * (width * 3 + 1)] for i in range(height)]
    assert all(r[0] == 0 for r in rows)
    assert b"".join(r[1:] for r in rows) == rgb


def test_png_encoder_rejects_inconsistent_sizes():
    with pytest.raises(ValueError):
        cap_mod.encode_png(2, 2, b"\x00" * 5)
    with pytest.raises(ValueError):
        cap_mod.encode_png(0, 2, b"")


def test_bgra_to_rgb_and_scaling():
    bgra = bytes([1, 2, 3, 255, 4, 5, 6, 0])
    assert cap_mod.bgra_to_rgb(bgra, 2, 1) == bytes([3, 2, 1, 6, 5, 4])
    assert cap_mod.scaled_size(1000, 500, 1600) == (1000, 500)
    assert cap_mod.scaled_size(3200, 900, 1600) == (1600, 450)
    assert cap_mod.scaled_size(5120, 1440, 1600) == (1600, 450)


def test_capture_registry_click_validation():
    now = [100.0]
    reg = cap_mod.CaptureRegistry(clock=lambda: now[0])
    rect = Rect(10, 10, 200, 100)
    meta = reg.add(55, rect)
    assert reg.validate_for_click(meta.capture_id, 55, rect) is meta
    for capture_id, hwnd, current, code in [
        (None, 55, rect, "invalid_args"),
        ("cap-nope", 55, rect, "target_changed"),
        (meta.capture_id, 56, rect, "target_changed"),
        (meta.capture_id, 55, Rect(11, 10, 200, 100), "target_changed"),
    ]:
        with pytest.raises(HandsError) as info:
            reg.validate_for_click(capture_id, hwnd, current)
        assert info.value.code == code
    now[0] += 10.5
    with pytest.raises(HandsError) as info:
        reg.validate_for_click(meta.capture_id, 55, rect)
    assert info.value.detail == {"reason": "stale_capture"}


def test_logical_render_scale_only_for_virtualized_windows():
    # 0 = sin conciencia, 1 = de sistema, 2 = por monitor.
    assert win32.logical_render_scale(0, 96, 144) == pytest.approx(96 / 144)
    assert win32.logical_render_scale(1, 96, 144) == pytest.approx(96 / 144)
    assert win32.logical_render_scale(1, 144, 96) == pytest.approx(1.5)
    assert win32.logical_render_scale(2, 96, 144) == 1.0  # por monitor: se pinta a tamaño físico
    assert win32.logical_render_scale(0, 96, 96) == 1.0
    assert win32.logical_render_scale(-1, 96, 144) == 1.0


def test_frame_crop_follows_the_logical_drawing_of_dpi_virtualized_windows():
    # Ventana sin conciencia de DPI en un monitor al 150 %: GetWindowRect da
    # píxeles físicos, pero PrintWindow la dibuja a tamaño lógico (×2/3).
    window = Rect(5100, 100, 5712, 559)  # 612×459 físicos
    frame = Rect(5111, 100, 5701, 548)  # sin los bordes invisibles
    assert cap_mod.frame_crop(window, frame) == Rect(11, 0, 601, 448)
    logical = cap_mod.frame_crop(window, frame, 96 / 144)
    assert logical == Rect(7, 0, 401, 299)
    assert logical.right <= round(612 * 96 / 144) and logical.bottom <= round(459 * 96 / 144)
    # Nunca sale del dibujo ni queda vacío.
    tiny = cap_mod.frame_crop(Rect(0, 0, 3, 3), Rect(0, 0, 3, 3), 0.1)
    assert tiny.width >= 1 and tiny.height >= 1 and tiny.right <= 1 and tiny.bottom <= 1


# --- Geometría y monitores ---------------------------------------------------------------


class _Mon:
    def __init__(self, name, primary, rect):
        self.name, self.primary, self.rect = name, primary, rect


def test_monitor_ordering_primary_first_then_left_top():
    raw = [_Mon("c", False, Rect(5120, 0, 7040, 1080)), _Mon("a", False, Rect(-1920, 200, 0, 1280)),
           _Mon("p", True, Rect(0, 0, 5120, 1440)), _Mon("b", False, Rect(-1920, -900, 0, 180))]
    assert [m.name for m in win32.order_monitors(raw)] == ["p", "b", "a", "c"]
    assert [m.name for m in win32.order_monitors([_Mon("x", False, Rect(0, 0, 1, 1))])] == ["x"]


def test_frame_compensation_math():
    window = Rect(93, 96, 717, 587)
    frame = Rect(100, 96, 710, 580)
    margins = win32.frame_margins(window, frame)
    assert margins == (7, 0, 7, 7)
    assert win32.window_rect_for_frame(frame, margins) == window
    target = Rect(5220, 80, 5920, 580)
    assert win32.window_rect_for_frame(target, margins) == Rect(5213, 80, 5927, 587)
    assert win32.frame_margins(Rect(0, 0, 10, 10), Rect(-5, 0, 10, 10)) == (0, 0, 0, 0)


def test_centered_and_containment():
    work = Rect(5120, 0, 7040, 1040)
    assert win32.centered_in(700, 500, work) == Rect(5730, 270, 6430, 770)
    assert win32.centered_in(4000, 3000, work) == work
    assert win32.rect_within(Rect(5125, 5, 7035, 1040), work)
    assert not win32.rect_within(Rect(5100, 5, 7035, 1040), work)
    assert win32.rect_within(Rect(5115, 5, 7035, 1040), work, tolerance=8)
    assert win32.rect_close(Rect(0, 0, 100, 100), Rect(8, -8, 92, 108), 8)
    assert not win32.rect_close(Rect(0, 0, 100, 100), Rect(9, 0, 100, 100), 8)
    assert win32.intersection_area(Rect(0, 0, 10, 10), Rect(5, 5, 20, 20)) == 25
    assert win32.intersection_area(Rect(0, 0, 10, 10), Rect(10, 0, 20, 10)) == 0


@pytest.mark.parametrize("virtual", [Rect(0, 0, 7040, 1440), Rect(-1920, -300, 5120, 1440),
                                     Rect(0, 0, 1920, 1080)])
def test_normalize_absolute_maps_every_pixel_back(virtual):
    # El sistema proyecta n → floor(n * tamaño / 65536); cada píxel debe volver a sí mismo.
    for x in range(virtual.left, virtual.right):
        nx, _ = win32.normalize_absolute(x, virtual.top, virtual)
        assert 0 <= nx <= 65535
        assert (nx * virtual.width) // 65536 == x - virtual.left
    for y in range(virtual.top, virtual.bottom):
        _, ny = win32.normalize_absolute(virtual.left, y, virtual)
        assert (ny * virtual.height) // 65536 == y - virtual.top


def test_descendants_tree():
    parents = {10: 1, 11: 10, 12: 11, 20: 10, 21: 20, 30: 99, 4: 0, 5: 4}
    assert win32.descendants([10], parents) == {11, 12, 20, 21}
    assert win32.descendants([10], parents, stop_at={20}) == {11, 12}
    assert win32.descendants([0], parents) == set()
    created = {10: 100, 11: 150, 12: 90, 20: 200, 21: None}.get
    assert win32.descendants([10], parents, created=created, unknown_ok=False) == {11, 20}
    assert win32.descendants([10], parents, created=created, unknown_ok=True) == {11, 20, 21}


# Árbol: 100 = Shoko (padre del anfitrión); 101/102 = su navegador CDP y un
# hijo; 500 = el anfitrión y 501 una app que lanzó; 700 = Player del avatar
# (protegido explícito) con 701/702 debajo; 900 = una app ajena.
_TREE = {100: (1, "shoko.exe"), 101: (100, "msedge.exe"), 102: (101, "msedge.exe"),
         500: (100, "python.exe"), 501: (500, "pythonw.exe"), 700: (1, "player.exe"),
         701: (700, "unity.exe"), 702: (701, "crashpad.exe"), 900: (1, "notepad.exe")}


def test_protected_pids_parent_alone_explicit_with_descendants():
    host = host_mod.Host(100, io.BytesIO())
    host.pid = 500
    # Sin `protect`: solo Shoko y el anfitrión; los hijos de Shoko (su
    # navegador CDP, servidores de una tarea) y las apps lanzadas no.
    assert host.protected_pids(_TREE) == {100, 500}
    host._extra_protected = frozenset({700})
    assert host.protected_pids(_TREE) == {100, 500, 700, 701, 702}
    # Aunque se proteja a un ancestro del anfitrión, la rama del anfitrión
    # (las apps de la tarea) sigue fuera.
    host._extra_protected = frozenset({100})
    assert host.protected_pids(_TREE) == {100, 101, 102, 500}
    host.parent_pid = 0
    host._extra_protected = frozenset()
    assert host.protected_pids(_TREE) == {500}


def test_protect_op_replaces_the_explicit_set(monkeypatch):
    monkeypatch.setattr(win32, "process_table", lambda: dict(_TREE))
    host = host_mod.Host(100, io.BytesIO())
    host.pid = 500
    assert host.op_protect({"pids": [700, 0]})["protected_pids"] == [100, 500, 700, 701, 702]
    assert host.op_protect({"pids": []})["protected_pids"] == [100, 500]
    with pytest.raises(HandsError):
        host.op_protect({"pids": ["700"]})


class _FakeWin32:
    """Ventanas simuladas para las pruebas del anfitrión sin tocar Win32."""

    def __init__(self, monkeypatch, windows: dict[int, dict]) -> None:
        self.windows = windows  # hwnd → {pid, class, parent, hung, children: {class: hwnd}}
        self.sent: list = []
        self.foreground = 0
        patch = lambda name, fn: monkeypatch.setattr(win32, name, fn)  # noqa: E731
        patch("is_window", lambda h: h in self.windows)
        patch("window_pid", lambda h: self.windows[h]["pid"] if h in self.windows else 0)
        patch("window_class", lambda h: self.windows.get(h, {}).get("class", ""))
        patch("ancestor", lambda h, flag: self.windows.get(h, {}).get("root", h))
        patch("find_child", lambda h, cls: self.windows.get(h, {}).get("children", {}).get(cls, 0))
        patch("is_hung", lambda h: bool(self.windows.get(h, {}).get("hung")))
        patch("process_table", lambda: dict(_TREE))
        patch("process_image_name", lambda pid: {**{p: e for p, (_pp, e) in _TREE.items()},
                                                 31: "applicationframehost.exe",
                                                 32: "calculatorapp.exe"}.get(pid))
        patch("frame_rect", lambda h: Rect(0, 0, 400, 300))
        patch("window_title", lambda h: "título privado")
        patch("monitor_from_window", lambda h: 1)
        patch("is_visible", lambda h: True)
        patch("is_minimized", lambda h: False)
        patch("is_maximized", lambda h: False)
        patch("is_foreground_strict", lambda h: h == self.foreground)
        patch("foreground_root", lambda: self.foreground)
        patch("modifiers_held", lambda: False)
        patch("vk_input", lambda vk, *, up, extended=False: ("vk", vk, up))
        patch("send_inputs", self._send)
        patch("api", self._no_real_win32)  # nada de estas pruebas llega a Win32 de verdad

    @staticmethod
    def _no_real_win32():
        raise AssertionError("la prueba intentó usar Win32 real")

    def _send(self, inputs) -> int:
        self.sent.append(list(inputs))
        return len(inputs)


class _Monitors:
    def index_of(self, _handle):
        return 1


def test_window_dict_reports_the_effective_process_of_store_frames(monkeypatch):
    # 30 = marco de ApplicationFrameHost (pid 31) con CoreWindow 33 de CalculatorApp (pid 32).
    _FakeWin32(monkeypatch, {
        30: {"pid": 31, "class": "ApplicationFrameWindow",
             "children": {"Windows.UI.Core.CoreWindow": 33}},
        33: {"pid": 32, "class": "Windows.UI.Core.CoreWindow", "root": 30},
        40: {"pid": 900, "class": "Notepad"},
        41: {"pid": 31, "class": "ApplicationFrameWindow"},  # marco sin CoreWindow (app suspendida)
    })
    host = host_mod.Host(100, io.BytesIO())
    host.pid = 500

    def info(hwnd, protected=frozenset()):
        return host.window_dict(hwnd, _Monitors(), set(protected), dict(_TREE), {}, 0)

    frame = info(30)
    assert (frame["pid"], frame["process"]) == (31, "applicationframehost.exe")
    assert (frame["app_pid"], frame["app_process"]) == (32, "calculatorapp.exe")
    assert frame["protected"] is False
    assert info(30, {32})["protected"] is True  # su contenido es de un proceso protegido
    plain = info(40)
    assert (plain["app_pid"], plain["app_process"]) == (0, "")
    assert (info(41)["app_pid"], info(41)["app_process"]) == (0, "")
    # Y el anfitrión lo aplica al validar un objetivo.
    host._extra_protected = frozenset({32})
    with pytest.raises(HandsError) as caught:
        host.validate_window(30, 31)
    assert caught.value.code == "protected_target" and caught.value.attempted is False
    host._extra_protected = frozenset()
    host.validate_window(30, 31)


# --- Tabla de refs -------------------------------------------------------------------------


def _entry(ptr):
    return RefEntry(ptr, (42, ptr), 7, 8, "edit", "", False)


def test_ref_table_keeps_three_epochs_and_releases_the_rest():
    released: list[int] = []
    table = RefTable(released.append, keep=3, first_epoch=5)
    for i in range(4):
        epoch = table.new_epoch()
        table.put(epoch, f"e{epoch}.1", _entry(100 + i))
    assert table.epochs() == (6, 7, 8)
    assert released == [100]
    assert table.get("e5.1") is None
    assert table.get("e8.1").ptr == 103
    with pytest.raises(HandsError) as info:
        table.get("x8.1")
    assert info.value.code == "invalid_args"
    table.clear()
    assert sorted(released) == [100, 101, 102, 103]
    assert len(table) == 0


def test_parse_ref_and_epoch():
    assert parse_ref("e123.4") == (123, 4)
    assert ref_epoch("e123.4") == 123
    assert ref_epoch("zzz") is None
    for bad in ("e1", "e1.", "1.2", "e-1.2", None):
        with pytest.raises(HandsError):
            parse_ref(bad)


def test_ref_entry_repr_has_no_content():
    entry = RefEntry(1, (1,), 2, 3, "edit", "secretoAutomationId", True)
    assert "secreto" not in repr(entry)


# --- Validación del anfitrión (sin Windows) ----------------------------------------------------


def test_normalize_typed_text():
    assert host_mod.normalize_typed_text("a\r\nb\rc\td") == ["a", "\n", "b", "\n", "c", "\t", "d"]
    assert host_mod.normalize_typed_text("🎉é") == ["🎉", "é"]
    with pytest.raises(HandsError):
        host_mod.normalize_typed_text("a\x07b")


def test_arg_helpers():
    assert host_mod.arg_int({"a": 3}, "a", lo=1) == 3
    for args in ({}, {"a": True}, {"a": "3"}, {"a": 0}):
        with pytest.raises(HandsError):
            host_mod.arg_int(args, "a", lo=1)
    assert host_mod.arg_int({"a": None}, "a", nullable=True) is None
    assert host_mod.arg_rect({"r": [0, 0, 10, 10]}, "r") == Rect(0, 0, 10, 10)
    for bad in ([0, 0, 0, 10], [0, 0, 10], [0, 0, 10, "x"]):
        with pytest.raises(HandsError):
            host_mod.arg_rect({"r": bad}, "r")
    with pytest.raises(HandsError):
        host_mod.arg_str({"s": "a\x00"}, "s")
    with pytest.raises(HandsError):
        host_mod.check_known({"x": 1, "y": 2}, {"x"})


def _lines(stream: io.BytesIO) -> list[dict]:
    return [json.loads(line) for line in stream.getvalue().splitlines() if line.strip()]


def test_handle_line_answers_immediate_ops_and_rejects_garbage():
    out = io.BytesIO()
    host = host_mod.Host(0, out)
    host.handle_line(b'{"id": 1, "op": "stop", "args": {}}\n')
    assert host.stop_flag.is_set()
    host.handle_line(b'{"id": 2, "op": "reset_stop"}\n')
    assert not host.stop_flag.is_set()
    host.handle_line(b'{"id": 3, "op": "no_existe", "args": {}}\n')
    host.handle_line(b'{"id": 4, "op": "windows", "args": []}\n')
    host.handle_line(b'{"id": 5, "op": "windows", garbage\n')
    host.handle_line(b'not json at all\n')
    host.handle_line(b'{"id": true, "op": "windows"}\n')
    host.handle_line(b'{"id": 6, "op": "windows", "args": {"include_minimized": false}}\n')
    replies = {r["id"]: r for r in _lines(out)}
    assert replies[1]["ok"] and replies[2]["ok"]
    for rid in (3, 4, 5):
        assert replies[rid]["ok"] is False and replies[rid]["error"]["code"] == "invalid_args"
    assert set(replies) == {1, 2, 3, 4, 5}
    assert host._queue.get_nowait() == (6, "windows", {"include_minimized": False})


def test_unexpected_exception_is_internal_without_content():
    out = io.BytesIO()
    host = host_mod.Host(0, out)

    def boom(_args):
        raise RuntimeError("Título secreto del usuario")

    host._handlers["windows"] = boom
    host._handlers["focus"] = boom
    host._execute(9, "windows", {})
    host._execute(10, "focus", {})
    text = out.getvalue().decode("ascii")
    assert "secreto" not in text and "el usuario" not in text
    replies = {r["id"]: r for r in _lines(out)}
    assert replies[9]["error"]["code"] == "internal" and replies[9]["error"]["attempted"] is False
    assert replies[10]["error"]["attempted"] is True  # operación mutante: puede haber ocurrido


def test_hands_error_passes_code_and_filters_detail():
    out = io.BytesIO()
    host = host_mod.Host(0, out)

    def fail(_args):
        raise HandsError("user_input", "el usuario usó el teclado", attempted=True,
                         detail={"sent": 2, "total": 5, "texto": "x" * 200, "obj": object()})

    host._handlers["type_text"] = fail
    host._execute(1, "type_text", {})
    (reply,) = _lines(out)
    assert reply["error"] == {"code": "user_input", "message": "el usuario usó el teclado", "attempted": True,
                              "detail": {"sent": 2, "total": 5}}


class _FakeUia:
    def __init__(self, host, stop_midway: bool) -> None:
        self.host, self.stop_midway = host, stop_midway
        self.saw_interrupt: list[bool] = []

    def snapshot(self, hwnd, pid, max_nodes, max_depth, should_stop):
        self.saw_interrupt.append(should_stop())
        if self.stop_midway:
            self.host.stop_flag.set()
        self.saw_interrupt.append(should_stop())
        return {"epoch": 1, "elements": [], "truncated": should_stop()}


@pytest.mark.parametrize("stopped_before, stop_midway, expect_error", [
    (False, False, False),  # normal
    (True, False, False),   # observar con la parada ya activa sí se permite
    (False, True, True),    # una parada DURANTE el recorrido se informa como «stopped»
])
def test_snapshot_stop_semantics(monkeypatch, stopped_before, stop_midway, expect_error):
    host = host_mod.Host(0, io.BytesIO())
    monkeypatch.setattr(host, "validate_window", lambda hwnd, pid: None)
    monkeypatch.setattr(host, "_require_responsive", lambda hwnd: None)
    fake = _FakeUia(host, stop_midway)
    host._uia = fake
    if stopped_before:
        host.stop_flag.set()
    args = {"hwnd": 5, "expect_pid": 6}
    if expect_error:
        with pytest.raises(HandsError) as info:
            host.op_snapshot(args)
        assert info.value.code == "stopped" and info.value.attempted is False
    else:
        assert host.op_snapshot(args)["truncated"] is False
    assert fake.saw_interrupt[0] is False


class _BoundUia:
    """UI Automation simulada: tabla de refs real y efectos registrados."""

    def __init__(self) -> None:
        self.refs = RefTable(lambda _ptr: None, first_epoch=5)
        self.effects: list[tuple[str, int]] = []
        self.focus: list = []  # respuestas sucesivas de focus_state (la última se repite)
        self._last_focus: object = ((42, 1), False)

    def add(self, hwnd: int, pid: int, *, password: bool = False) -> str:
        epoch = self.refs.new_epoch()
        ref = f"e{epoch}.1"
        self.refs.put(epoch, ref, RefEntry(1000 + epoch, (42, epoch), hwnd, pid, "edit", "", password))
        return ref

    def revalidate(self, entry) -> None:
        pass

    def is_password(self, entry) -> bool:
        return entry.is_password

    def _effect(self, name: str, entry, result=None):
        self.effects.append((name, entry.hwnd))
        return result

    def invoke(self, entry):
        return self._effect("invoke", entry)

    def toggle(self, entry):
        return self._effect("toggle", entry, "on")

    def select(self, entry):
        return self._effect("select", entry)

    def expand(self, entry, expand):
        return self._effect("expand", entry)

    def set_value(self, entry, text):
        return self._effect("set_value", entry, text)

    def read_text(self, entry, max_chars):
        return self._effect("read_text", entry, ("", False, "value"))

    def element_dict(self, ref, entry):
        return self._effect("element", entry, {"ref": ref})

    def set_focus(self, entry):
        self._effect("set_focus", entry)

    def has_focus(self, entry) -> bool:
        return True

    def focus_state(self):
        if self.focus:
            self._last_focus = self.focus.pop(0)
        item = self._last_focus
        if isinstance(item, Exception):
            raise item
        return item


def _bound_host() -> host_mod.Host:
    host = host_mod.Host(100, io.BytesIO())
    host.pid = 500
    host._uia = _BoundUia()
    host.bring_to_front = lambda hwnd, attempted: None
    return host


REF_OPS = (("invoke", {}), ("toggle", {}), ("select", {}), ("expand", {"expand": True}),
           ("set_value", {"text": "x"}), ("element", {}), ("read_text", {}))


def test_ref_operations_are_bound_to_the_window_of_their_snapshot(monkeypatch):
    fake = _FakeWin32(monkeypatch, {10: {"pid": 11}, 20: {"pid": 22}})
    host = _bound_host()
    uia = host._uia
    ref_a = uia.add(10, 11)
    for op, extra in REF_OPS:
        handler = host._handlers[op]
        for bad in ({"hwnd": 20, "expect_pid": 22}, {"hwnd": 10, "expect_pid": 22}):
            with pytest.raises(HandsError) as caught:
                handler({"ref": ref_a, **bad, **extra})
            assert caught.value.code == "target_changed", op
            assert caught.value.attempted is False and caught.value.detail == {"reason": "ref_window"}
        with pytest.raises(HandsError) as caught:
            handler({"ref": ref_a, "hwnd": 10, **extra})  # hwnd sin expect_pid
        assert caught.value.code == "invalid_args"
    assert uia.effects == []
    for op, extra in REF_OPS:
        host._handlers[op]({"ref": ref_a, "hwnd": 10, "expect_pid": 11, **extra})
        host._handlers[op]({"ref": ref_a, **extra})  # sin ventana: compatible con antes
    assert [name for name, _hwnd in uia.effects] == [op for op, _ in REF_OPS for _ in range(2)]
    assert {hwnd for _name, hwnd in uia.effects} == {10}
    fake.windows[10]["pid"] = 33  # HWND reutilizado por otro proceso
    with pytest.raises(HandsError) as caught:
        host.op_invoke({"ref": ref_a, "hwnd": 10, "expect_pid": 11})
    assert caught.value.code == "target_changed"
    del fake.windows[10]
    with pytest.raises(HandsError) as caught:
        host.op_invoke({"ref": ref_a, "hwnd": 10, "expect_pid": 11})
    assert caught.value.code == "target_gone" and caught.value.attempted is False


def test_type_text_and_click_refuse_a_ref_of_another_window_before_any_input(monkeypatch):
    fake = _FakeWin32(monkeypatch, {10: {"pid": 11}, 20: {"pid": 22}})
    fake.foreground = 20
    host = _bound_host()
    ref_a = host._uia.add(10, 11)
    for call in (lambda: host.op_type_text({"hwnd": 20, "expect_pid": 22, "text": "hola", "ref": ref_a}),
                 lambda: host.op_click({"hwnd": 20, "expect_pid": 22, "ref": ref_a})):
        with pytest.raises(HandsError) as caught:
            call()
        assert caught.value.code == "target_changed" and caught.value.attempted is False
    assert fake.sent == [] and host._uia.effects == []
    # Con la ventana de su instantánea sí escribe.
    fake.foreground = 10
    result = host.op_type_text({"hwnd": 10, "expect_pid": 11, "text": "ab", "ref": ref_a, "caret": "keep",
                                "per_char_delay_ms": 0})
    assert result == {"sent": 2, "total": 2} and len(fake.sent) == 2
    assert host._uia.effects == [("set_focus", 10)]


@pytest.mark.parametrize("interrupt", [None, "stop", "input", "target", "covered"])
def test_double_click_has_distinct_times_and_revalidates_between_clicks(monkeypatch, interrupt):
    fake = _FakeWin32(monkeypatch, {10: {"pid": 11}})
    fake.foreground = 10
    host = _bound_host()
    ref = host._uia.add(10, 11)
    point = (40, 40)
    monkeypatch.setattr(host._uia, "current_rect", lambda e: Rect(20, 20, 60, 60), raising=False)
    monkeypatch.setattr(host._uia, "clickable_point", lambda e: point, raising=False)
    monkeypatch.setattr(host._uia, "point_hits", lambda e, x, y: True, raising=False)
    monkeypatch.setattr(win32, "cursor_pos", lambda: point)
    monkeypatch.setattr(win32, "virtual_screen", lambda: Rect(0, 0, 400, 300))
    monkeypatch.setattr(win32, "mouse_move_input", lambda *args: "move")
    monkeypatch.setattr(win32, "mouse_button_inputs", lambda button, double=False: ["down", "up"] * (2 if double else 1))
    covered = [False]
    monkeypatch.setattr(win32, "window_from_point", lambda *args: 20 if covered[0] else 10)
    clock = [0.0]
    monkeypatch.setattr(host_mod.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    presses = []
    def send(inputs):
        presses.extend(clock[0] for item in inputs if item == "down")
        if "down" in inputs:
            if interrupt == "stop": host.stop_flag.set()
            if interrupt == "input":
                host.guard.watching = True
                host.guard.input_since_arm = True
                monkeypatch.setattr(host.guard, "fault", lambda: None)
            if interrupt == "target": fake.windows[10]["pid"] = 99
            if interrupt == "covered": covered[0] = True
        return len(inputs)
    monkeypatch.setattr(win32, "send_inputs", send)
    if interrupt:
        with pytest.raises(HandsError) as caught:
            host.op_click({"hwnd": 10, "expect_pid": 11, "ref": ref, "double": True})
        assert caught.value.attempted and len(presses) == 1
        assert caught.value.code == {"stop": "stopped", "input": "user_input",
                                     "target": "target_changed", "covered": "target_changed"}[interrupt]
    else:
        host.op_click({"hwnd": 10, "expect_pid": 11, "ref": ref, "double": True})
        assert len(presses) == 2 and presses[1] > presses[0]


def test_type_text_never_writes_into_a_password_ref(monkeypatch):
    fake = _FakeWin32(monkeypatch, {10: {"pid": 11}})
    fake.foreground = 10
    host = _bound_host()
    ref = host._uia.add(10, 11, password=True)
    with pytest.raises(HandsError) as caught:
        host.op_type_text({"hwnd": 10, "expect_pid": 11, "text": "clave", "ref": ref})
    assert caught.value.code == "policy_denied" and caught.value.attempted is False
    assert caught.value.detail == {"reason": "password_field"}
    assert fake.sent == [] and host._uia.effects == []


FOCUS_EDIT, FOCUS_OTHER, FOCUS_PASSWORD = ((42, 1), False), ((42, 2), False), ((42, 3), True)


def test_type_text_checks_the_focused_element_before_every_char(monkeypatch):
    fake = _FakeWin32(monkeypatch, {10: {"pid": 11}})
    fake.foreground = 10
    host = _bound_host()
    uia = host._uia
    args = {"hwnd": 10, "expect_pid": 11, "text": "ab\tcd", "caret": "keep", "per_char_delay_ms": 0}
    # Un Tab dentro del texto lleva el foco a una contraseña: lo siguiente no se escribe.
    uia.focus = [FOCUS_EDIT] * 4 + [FOCUS_PASSWORD]
    with pytest.raises(HandsError) as caught:
        host.op_type_text(dict(args))
    assert caught.value.code == "policy_denied" and caught.value.attempted is True
    assert caught.value.detail == {"sent": 3, "total": 5, "reason": "password_field"}
    assert len(fake.sent) == 3
    # El foco pasa a otro elemento (no contraseña): también se detiene.
    fake.sent.clear()
    uia.focus = [FOCUS_EDIT, FOCUS_EDIT, FOCUS_OTHER]
    with pytest.raises(HandsError) as caught:
        host.op_type_text(dict(args))
    assert caught.value.code == "target_changed" and caught.value.attempted is True
    assert caught.value.detail == {"sent": 1, "total": 5, "reason": "focus_changed"}
    assert len(fake.sent) == 1
    # Si UI Automation no sabe qué tiene el foco, no se escribe nada.
    fake.sent.clear()
    uia.focus = [HandsError("policy_denied", "x", detail={"reason": "focus_unknown"})]
    with pytest.raises(HandsError) as caught:
        host.op_type_text(dict(args))
    assert caught.value.code == "policy_denied" and caught.value.attempted is False
    assert caught.value.detail["reason"] == "focus_unknown" and fake.sent == []
    # Con el foco estable escribe todo.
    uia.focus = [FOCUS_EDIT]
    assert host.op_type_text(dict(args)) == {"sent": 5, "total": 5}


def test_keys_fail_closed_on_password_or_unknown_focus(monkeypatch):
    fake = _FakeWin32(monkeypatch, {10: {"pid": 11}})
    fake.foreground = 10
    host = _bound_host()
    uia = host._uia
    args = {"hwnd": 10, "expect_pid": 11, "keys": ["tab", "x"]}
    for focus, reason in ((FOCUS_PASSWORD, "password_field"),
                          (HandsError("policy_denied", "x", detail={"reason": "focus_unknown"}), "focus_unknown")):
        uia.focus = [focus]
        with pytest.raises(HandsError) as caught:
            host.op_keys(dict(args))
        assert caught.value.code == "policy_denied" and caught.value.attempted is False
        assert caught.value.detail["reason"] == reason
    assert fake.sent == []
    # El Tab lleva el foco a una contraseña: la «x» ya no se envía.
    uia.focus = [FOCUS_EDIT, FOCUS_PASSWORD]
    with pytest.raises(HandsError) as caught:
        host.op_keys(dict(args))
    assert caught.value.code == "policy_denied" and caught.value.attempted is True
    assert caught.value.detail == {"sent": 1, "total": 2, "reason": "password_field"}
    assert len(fake.sent) == 1 and [i[1] for i in fake.sent[0]] == [0x09, 0x09]
    uia.focus = [FOCUS_EDIT]
    assert host.op_keys(dict(args)) == {}


def test_hung_windows_are_refused_before_any_effect(monkeypatch):
    # Una app colgada: la entrada, el cierre o SetWindowPos se encolarían y
    # ocurrirían más tarde sin que nadie lo observe (o bloquearían al trabajador).
    fake = _FakeWin32(monkeypatch, {10: {"pid": 11, "hung": True},
                                    30: {"pid": 31, "class": "ApplicationFrameWindow",
                                         "children": {"Windows.UI.Core.CoreWindow": 33}},
                                    33: {"pid": 32, "hung": True, "root": 30}})
    fake.foreground = 10
    host = _bound_host()
    ref = host._uia.add(10, 11)
    calls = [lambda: host.op_focus({"hwnd": 10, "expect_pid": 11}),
             lambda: host.op_place({"hwnd": 10, "expect_pid": 11, "state": "normal"}),
             lambda: host.op_close({"hwnd": 10, "expect_pid": 11}),
             lambda: host.op_invoke({"ref": ref}),
             lambda: host.op_set_value({"ref": ref, "text": "x"}),
             lambda: host.op_element({"ref": ref}),  # leer por UIA también bloquearía
             lambda: host.op_read_text({"ref": ref}),
             lambda: host.op_type_text({"hwnd": 10, "expect_pid": 11, "text": "x"}),
             lambda: host.op_keys({"hwnd": 10, "expect_pid": 11, "keys": ["enter"]}),
             lambda: host.op_close({"hwnd": 30, "expect_pid": 31})]  # marco sano, contenido colgado
    for call in calls:
        with pytest.raises(HandsError) as caught:
            call()
        assert caught.value.code == "timeout" and caught.value.attempted is False
        assert caught.value.detail == {"reason": "hung"}
    assert fake.sent == [] and host._uia.effects == []


class _ForegroundApi:
    """API Win32 simulada para bring_to_front: el primer plano lo retiene una
    ventana ajena de más integridad (SetForegroundWindow y AttachThreadInput
    no sirven); restaurar la propia ventana minimizada sí la activa."""

    def __init__(self, state: dict, restore_activates: bool) -> None:
        self.state, self.restore_activates = state, restore_activates
        self.calls: list[str] = []

    def SetForegroundWindow(self, hwnd):
        self.calls.append("set_foreground")
        return 0

    def BringWindowToTop(self, hwnd):
        self.calls.append("bring_to_top")
        return 1

    def GetCurrentThreadId(self):
        return 1

    def AttachThreadInput(self, a, b, attach):
        self.calls.append("attach")
        return 0

    def ShowWindow(self, hwnd, cmd):
        self.calls.append(f"show_{cmd}")
        if cmd == win32.SW_MINIMIZE:
            self.state["minimized"] = True
        elif cmd == win32.SW_RESTORE:
            self.state["minimized"] = False
            if self.restore_activates:
                self.state["foreground"] = hwnd
        return 1


@pytest.mark.parametrize("restore_activates", [True, False])
def test_bring_to_front_cycles_its_own_window_before_injecting_alt(monkeypatch, restore_activates):
    state = {"minimized": False, "foreground": 999}
    api = _ForegroundApi(state, restore_activates)
    alt: list[bool] = []
    monkeypatch.setattr(win32, "api", lambda: api)
    monkeypatch.setattr(win32, "is_window", lambda h: True)
    monkeypatch.setattr(win32, "is_visible", lambda h: True)
    monkeypatch.setattr(win32, "is_minimized", lambda h: state["minimized"])
    monkeypatch.setattr(win32, "is_foreground_loose", lambda h: state["foreground"] == h)
    monkeypatch.setattr(win32, "foreground_window", lambda: state["foreground"])
    monkeypatch.setattr(win32, "window_thread", lambda h: 7)
    monkeypatch.setattr(win32, "modifiers_held", lambda: False)
    monkeypatch.setattr(win32, "alt_double_tap", lambda: alt.append(True))
    host = host_mod.Host(0, io.BytesIO())
    if restore_activates:
        host.bring_to_front(10, attempted=False)
        # Se activó restaurando la PROPIA ventana: nada se inyectó en la del usuario.
        assert alt == [] and state == {"minimized": False, "foreground": 10}
        assert api.calls.index(f"show_{win32.SW_MINIMIZE}") < api.calls.index(f"show_{win32.SW_RESTORE}")
    else:
        with pytest.raises(HandsError) as caught:
            host.bring_to_front(10, attempted=False)
        assert caught.value.code == "not_foreground" and caught.value.attempted is False
        assert caught.value.detail == {"attached": False, "alt_sent": True, "cycled": True,
                                       "no_foreground": False}
        assert state["minimized"] is False  # nunca se queda minimizada


def test_input_revalidates_window_identity_before_each_injection(monkeypatch):
    fake = _FakeWin32(monkeypatch, {10: {"pid": 11}})
    fake.foreground = 10
    host = _bound_host()
    real_send = fake._send

    def reuse_after_first(inputs):  # tras el primer carácter, el HWND pasa a otro proceso
        fake.windows[10]["pid"] = 99
        return real_send(inputs)

    monkeypatch.setattr(win32, "send_inputs", reuse_after_first)
    with pytest.raises(HandsError) as caught:
        host.op_type_text({"hwnd": 10, "expect_pid": 11, "text": "abc", "caret": "keep", "per_char_delay_ms": 0})
    assert caught.value.code == "target_changed" and caught.value.attempted is True
    assert caught.value.detail == {"sent": 1, "total": 3} and len(fake.sent) == 1


def test_typing_stops_when_the_app_hangs_midway(monkeypatch):
    fake = _FakeWin32(monkeypatch, {10: {"pid": 11}})
    fake.foreground = 10
    host = _bound_host()
    real_send = fake._send

    def hang_after_first(inputs):
        fake.windows[10]["hung"] = True
        return real_send(inputs)

    monkeypatch.setattr(win32, "send_inputs", hang_after_first)
    with pytest.raises(HandsError) as caught:
        host.op_type_text({"hwnd": 10, "expect_pid": 11, "text": "abc", "caret": "keep", "per_char_delay_ms": 0})
    assert caught.value.code == "timeout" and caught.value.attempted is True
    assert caught.value.detail == {"sent": 1, "total": 3, "reason": "hung"} and len(fake.sent) == 1


def test_input_fails_closed_when_the_requested_guard_is_down():
    host = host_mod.Host(0, io.BytesIO())
    host.check_user()  # sin guardián pedido: nada que comprobar
    host.guard.watching = True  # pedido, pero su hilo no vive (murió sin que nadie lo parara)
    with pytest.raises(HandsError) as caught:
        host.check_user(True, {"sent": 2})
    assert caught.value.code == "unsupported" and caught.value.attempted is True
    assert caught.value.detail == {"sent": 2, "reason": "guard_down"}
    host.guard.watching = False
    host.guard.failed = True
    with pytest.raises(HandsError) as caught:
        host.check_user()
    assert caught.value.detail == {"reason": "guard_down"}
    host.guard.stop()  # detenerlo a propósito limpia el fallo
    host.check_user()


def test_canary_marks_the_guard_blind_when_its_hooks_miss_tagged_input(monkeypatch):
    from asuna.hands.windows.guard import Guard

    host = host_mod.Host(0, io.BytesIO())
    monkeypatch.setattr(host_mod, "CANARY_TIMEOUT_S", 0.05)
    monkeypatch.setattr(Guard, "running", property(lambda self: True))
    assert host._canary_mark("keyboard") is None  # sin vigilar la entrada no hay comprobación
    host.guard.watching = True
    before = host._canary_mark("keyboard")
    host.guard.tagged_keyboard += 1  # el gancho vio la entrada etiquetada
    host._canary_check("keyboard", before, True, {"sent": 1, "total": 3})
    before = host._canary_mark("mouse")
    host.guard.tagged_keyboard += 1  # la de teclado no cuenta para el ratón
    with pytest.raises(HandsError) as caught:
        host._canary_check("mouse", before, False, {})
    assert caught.value.code == "unsupported" and caught.value.attempted is False
    assert caught.value.detail == {"reason": "guard_blind"}
    assert host.guard.failed is True
    assert host._events.get_nowait() == ("guard_error", {"code": "input_hooks_blind", "kind": "mouse"})
    with pytest.raises(HandsError) as caught:
        host.check_user()
    assert caught.value.detail == {"reason": "guard_down"}


def test_cancel_by_id_skips_queued_requests_and_interrupts_the_running_one():
    out = io.BytesIO()
    host = host_mod.Host(0, out)
    started = threading.Event()
    launched: list = []

    def slow(_args):
        started.set()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            host.check_cancel()
            time.sleep(0.01)
        return {"window": None}

    host._handlers["wait_window"] = slow
    host._handlers["launch"] = lambda args: launched.append(args) or {"pid": 1}
    host._handlers["monitors"] = lambda _args: {"monitors": []}
    worker = threading.Thread(target=host._work, daemon=True)
    worker.start()
    try:
        host.handle_line(b'{"id": 1, "op": "wait_window", "args": {}}')
        assert started.wait(3)
        host.handle_line(b'{"id": 2, "op": "launch", "args": {}}')
        host.handle_line(b'{"id": 3, "op": "cancel", "args": {"id": 2}}')  # en cola: nunca empieza
        host.handle_line(b'{"id": 4, "op": "cancel", "args": {"id": 1}}')  # en curso: se interrumpe
        host.handle_line(b'{"id": 5, "op": "monitors", "args": {}}')
        host.handle_line(b'{"id": 6, "op": "cancel", "args": {"id": "x"}}')
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and 5 not in {r["id"] for r in _lines(out)}:
            time.sleep(0.02)
    finally:
        host._queue.put(None)
        worker.join(5)
    replies = {r["id"]: r for r in _lines(out)}
    assert replies[1]["error"]["code"] == "stopped"
    assert replies[2]["error"] == {"code": "stopped", "message": "petición cancelada antes de empezar",
                                   "attempted": False, "detail": {}}
    assert replies[3]["ok"] and replies[4]["ok"] and replies[5]["ok"]
    assert replies[6]["error"]["code"] == "invalid_args"
    assert launched == []
    assert host._current_rid is None and not host._cancel.is_set()


@pytest.mark.parametrize("path", [r"C:\x\run.bat", r"C:\x\RUN.CMD", r"C:\x\tool.py", r"C:\x\a.exe.bat",
                                  r"C:\x\sin_extension"])
def test_launch_only_runs_exe(path):
    host = host_mod.Host(0, io.BytesIO())
    with pytest.raises(HandsError) as caught:
        host.op_launch({"path": path, "args": ["&", "calc"]})
    assert caught.value.code == "policy_denied" and caught.value.attempted is False
    assert caught.value.detail == {"reason": "not_executable"}


def test_focus_state_fails_closed(monkeypatch):
    from asuna.hands.windows import uia as uia_mod

    u = object.__new__(uia_mod.Uia)
    u.ptr = 1
    monkeypatch.setattr(uia_mod, "release", lambda _ptr: None)
    answers: dict = {"ptr": 5, "password": False, "rid": (42, 7)}

    def get_ptr(_obj, _index, *args):
        if isinstance(answers["ptr"], Exception):
            raise answers["ptr"]
        return answers["ptr"]

    def get_bool(_obj, _index):
        if isinstance(answers["password"], Exception):
            raise answers["password"]
        return answers["password"]

    monkeypatch.setattr(uia_mod, "get_ptr", get_ptr)
    monkeypatch.setattr(uia_mod, "get_bool", get_bool)
    monkeypatch.setattr(uia_mod.Uia, "runtime_id", lambda self, el: answers["rid"])
    assert u.focus_state() == ((42, 7), False) and u.focused_is_password() is False
    answers["password"] = True
    assert u.focus_state() == ((42, 7), True) and u.focused_is_password() is True
    for key, value in (("ptr", uia_mod.ComError(0x80131505)), ("ptr", 0),
                       ("password", uia_mod.ComError(0x80040201)), ("rid", ())):
        saved = answers[key]
        answers[key] = value
        with pytest.raises(HandsError) as caught:
            u.focus_state()
        assert caught.value.code == "policy_denied" and caught.value.detail == {"reason": "focus_unknown"}
        assert u.focused_is_password() is True  # desconocido = contraseña (falla cerrado)
        answers[key] = saved


def test_every_error_code_emitted_is_closed():
    out = io.BytesIO()
    host = host_mod.Host(0, out)
    host.respond_error(1, "inventado", "x")
    (reply,) = _lines(out)
    assert reply["error"]["code"] == "internal"
    assert "internal" in ERROR_CODES


# --- Entorno ---------------------------------------------------------------------------------------


def test_scrub_env():
    env = {"ASUNA_KEY": "1", "asuna_lower": "1", "OPENAI_API_KEY": "1", "GH_TOKEN": "1",
           "DB_PASSWORD": "1", "SHOKO_MASTER_KEY": "1", "MY_SECRET_THING": "1", "PATH": "p", "KEEP": "k"}
    out = scrub_env(env)
    assert out == {"PATH": "p", "KEEP": "k", "PYTHONIOENCODING": "utf-8"}


# --- Plataformas sin Windows ----------------------------------------------------------------------


@pytest.mark.skipif(os.name == "nt", reason="comprueba el fallo cerrado fuera de Windows")
async def test_fails_closed_off_windows():
    with pytest.raises(HandsError) as info:
        win32.api()
    assert info.value.code == "unavailable_platform"
    with pytest.raises(HandsError) as info:
        await WindowsHost().start()
    assert info.value.code == "unavailable_platform"
    assert host_mod.main(["--parent-pid", "1"]) == 2


# --- Cliente contra un anfitrión falso ---------------------------------------------------------------

# Como el anfitrión real: UN trabajador ejecuta las operaciones con cola de una
# en una; stop/reset_stop/cancel/shutdown se atienden al leerlas.
FAKE_HOST = textwrap.dedent(r'''
    import base64, json, os, queue, sys, threading, time
    log_path = sys.argv[1]
    env_path = sys.argv[2]
    with open(env_path, "w", encoding="utf-8") as fh:
        json.dump(sorted(os.environ), fh)
    lock = threading.Lock()
    out = sys.stdout.buffer
    stop = threading.Event()
    jobs = queue.Queue()
    state_lock = threading.Lock()
    current = {"rid": None, "cancel": threading.Event()}
    cancelled_early = set()

    log_lock = threading.Lock()

    def log(op, a=None):
        with log_lock, open(log_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"pid": os.getpid(), "op": op, "args": sorted(a or {})}) + "\n")

    def interrupted(timeout):
        # Espera hasta `timeout`; True si llegó la parada o la cancelación de esta petición.
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if stop.is_set() or current["cancel"].is_set():
                return True
            time.sleep(0.02)
        return False

    def send(obj):
        with lock:
            out.write((json.dumps(obj) + "\n").encode("utf-8"))
            out.flush()

    WINDOW = {"hwnd": 101, "pid": 202, "process": "notepad.exe", "title": "Nota secreta",
              "class_name": "Notepad", "rect": [0, 0, 300, 200], "monitor": 1, "visible": True,
              "minimized": False, "maximized": False, "foreground": False, "protected": False,
              "app_pid": 0, "app_process": ""}
    FRAME = {**WINDOW, "hwnd": 303, "pid": 404, "process": "applicationframehost.exe",
             "class_name": "ApplicationFrameWindow", "app_pid": 505, "app_process": "calculatorapp.exe"}
    ELEMENT = {"ref": "e77.1", "hwnd": 101, "role": "edit", "name": "Texto", "automation_id": "15",
               "class_name": "Edit", "rect": [1, 2, 3, 4], "enabled": True, "focusable": True,
               "focused": False, "offscreen": False, "patterns": ["value"], "value": "hola",
               "is_password": False, "depth": 1, "parent": None}

    def ok(rid, result):
        send({"id": rid, "ok": True, "result": result})

    def err(rid, code, attempted=False, detail=None):
        send({"id": rid, "ok": False, "error": {"code": code, "message": code, "attempted": attempted,
                                               "detail": detail or {}}})

    def work(rid, op, a):
        if op == "hello":
            ok(rid, {"pid": os.getpid(), "version": __VERSION__, "dpi_awareness": "per_monitor_v2",
                     "protected_pids": []})
        elif op == "monitors":
            send({"event": "display_changed", "data": {}})
            ok(rid, {"monitors": [{"index": 1, "device": "\\\\.\\DISPLAY1", "primary": True,
                                   "rect": [0, 0, 1920, 1080], "work": [0, 0, 1920, 1040], "dpi": 144,
                                   "scale": 1.5}]})
        elif op == "windows":
            ok(rid, {"windows": [WINDOW, FRAME]})
        elif op in ("focus", "guard_status"):
            pass  # nunca responde: el cliente debe vencer el plazo
        elif op == "wait_window":
            if interrupted(float(a.get("timeout_s", 10))):
                err(rid, "stopped")
            else:
                ok(rid, {"window": None})
        elif op in ("window_info", "close"):
            os._exit(3)  # EOF sin respuesta
        elif op == "protect":
            ok(rid, {"protected_pids": a.get("pids", [])})
        elif op == "snapshot":
            ok(rid, {"epoch": 77, "elements": [ELEMENT], "truncated": False})
        elif op == "element":
            ok(rid, {"element": ELEMENT})
        elif op == "type_text":
            err(rid, "user_input", True, {"sent": 2, "total": 5})
        elif op == "click":
            stopped = interrupted(5)
            log("click_done")  # antes de responder: el orden del registro es el real
            if stopped:
                err(rid, "stopped", True)
            else:
                ok(rid, {})
        elif op == "select":
            time.sleep(1.0)  # ignora la cancelación: termina sola
            log("select_done")
            ok(rid, {})
        elif op == "capture":
            ok(rid, {"capture_id": "cap-1", "rect": [0, 0, 2, 1], "width": 2, "height": 1,
                     "png_b64": "__PNG_B64__"})
        elif op == "guard_start":
            ok(rid, {"hotkey_registered": True})
            send({"event": "hotkey", "data": {"name": "stop"}})
        else:
            ok(rid, {})

    def worker():
        while True:
            rid, op, a = jobs.get()
            with state_lock:
                if rid in cancelled_early:
                    cancelled_early.discard(rid)
                    err(rid, "stopped")
                    log("skipped_" + op)
                    continue
                current["rid"], current["cancel"] = rid, threading.Event()
            work(rid, op, a)
            with state_lock:
                current["rid"] = None

    threading.Thread(target=worker, daemon=True).start()
    for raw in sys.stdin.buffer:
        msg = json.loads(raw)
        rid, op, a = msg["id"], msg["op"], msg.get("args", {})
        log(op, a)
        if op == "stop":
            stop.set(); ok(rid, {}); continue
        if op == "reset_stop":
            stop.clear(); ok(rid, {}); continue
        if op == "cancel":
            with state_lock:
                if current["rid"] == a["id"]:
                    current["cancel"].set()
                else:
                    cancelled_early.add(a["id"])
            ok(rid, {}); continue
        if op == "shutdown":
            ok(rid, {}); sys.exit(0)
        jobs.put((rid, op, a))
''')


class FakeWindowsHost(WindowsHost):
    def __init__(self, script: Path, log: Path, env: Path, **kwargs) -> None:
        super().__init__(**kwargs)
        self._script, self._log, self._env = script, log, env

    def _build_command(self) -> list[str]:
        return [sys.executable, "-X", "utf8", "-u", str(self._script), str(self._log), str(self._env)]

    def ops(self) -> list[dict]:
        if not self._log.exists():
            return []
        return [json.loads(line) for line in self._log.read_text(encoding="utf-8").splitlines()]


@pytest.fixture
def scratch():
    """Carpeta temporal propia que se BORRA al terminar (no se deja nada)."""
    holder = tempfile.TemporaryDirectory(prefix="shoko-hands-test-")
    try:
        yield Path(holder.name)
    finally:
        for _attempt in range(20):  # un proceso recién muerto puede tardar en soltar archivos
            try:
                holder.cleanup()
                break
            except OSError:
                time.sleep(0.1)


@pytest.fixture
def fake_factory(scratch):
    script = scratch / "fake_host.py"
    png = base64.b64encode(cap_mod.encode_png(2, 1, bytes([1, 2, 3, 4, 5, 6]))).decode("ascii")
    script.write_text(FAKE_HOST.replace("__PNG_B64__", png).replace("__VERSION__", str(P.PROTOCOL_VERSION)),
                      encoding="utf-8")
    made: list[FakeWindowsHost] = []

    def make(**kwargs) -> FakeWindowsHost:
        host = FakeWindowsHost(script, scratch / "ops.log", scratch / "env.json", **kwargs)
        made.append(host)
        return host

    yield make
    for host in made:
        proc = host._proc
        if proc is not None and proc.returncode is None:
            try:
                proc.kill()
            except (ProcessLookupError, OSError, RuntimeError):
                if os.name == "nt":
                    win32.terminate_process(proc.pid)


def _pid_alive(pid: int) -> bool:
    if os.name == "nt":
        return win32.process_alive(pid)
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


async def test_request_response_matching_and_events(fake_factory):
    host = fake_factory()
    events: list[tuple[str, dict]] = []
    host.on_event(lambda name, data: events.append((name, data)))
    await host.start()
    try:
        windows, monitors = await asyncio.gather(host.windows(), host.monitors())
        assert [w.hwnd for w in windows] == [101, 303]
        assert windows[0].rect == Rect(0, 0, 300, 200)
        assert "Nota secreta" not in repr(windows[0])
        plain, frame = windows
        assert (plain.app_pid, plain.app_process, plain.effective_process) == (0, "", "notepad.exe")
        assert (frame.process, frame.app_pid, frame.app_process) == ("applicationframehost.exe", 505,
                                                                     "calculatorapp.exe")
        assert (frame.effective_pid, frame.effective_process) == (505, "calculatorapp.exe")
        assert monitors[0].scale == 1.5 and monitors[0].work == Rect(0, 0, 1920, 1040)
        assert ("display_changed", {}) in events
        assert await host.guard_start(watch_input=True, hotkey="ctrl+alt+end") is True
        await asyncio.sleep(0.2)
        assert ("hotkey", {"name": "stop"}) in events
    finally:
        await host.close()


async def test_event_callback_errors_are_swallowed(fake_factory):
    host = fake_factory()

    def bad(_name, _data):
        raise RuntimeError("fallo del callback")

    host.on_event(bad)
    await host.start()
    try:
        assert len(await host.monitors()) == 1
        assert len(await host.windows()) == 2
    finally:
        await host.close()


async def test_timeout_kills_host_and_marks_mutating_as_attempted(fake_factory):
    host = fake_factory(timeouts={"focus": 0.4, "guard_status": 0.4})
    events: list[tuple[str, dict]] = []
    host.on_event(lambda name, data: events.append((name, data)))
    await host.start()
    try:
        first_pid = host.host_pid
        with pytest.raises(HandsError) as info:
            await host.focus(101, 202)
        assert info.value.code == "timeout" and info.value.attempted is True
        await asyncio.sleep(0.1)
        exits = [data for name, data in events if name == "host_exit"]
        assert len(exits) == 1 and exits[0]["reason"] == "timeout"
        assert not _pid_alive(first_pid)
        with pytest.raises(HandsError) as info:
            await host.guard_status()  # reinicia de forma perezosa y vuelve a vencer
        assert info.value.code == "timeout" and info.value.attempted is False
        assert host.host_pid != first_pid
    finally:
        await host.close()


async def test_eof_fails_pending_and_restarts_lazily_reapplying_state(fake_factory):
    host = fake_factory()
    events: list[str] = []
    host.on_event(lambda name, data: events.append(name))
    await host.start()
    try:
        await host.protect((4321, 0, 4321))
        snap = await host.snapshot(101, 202)
        assert snap.elements[0].ref == "e77.1"
        assert (await host.element("e77.1")).name == "Texto"
        first_pid = host.host_pid
        await host.stop()
        with pytest.raises(HandsError) as info:
            await host.window_info(101)  # el falso muere sin responder
        assert info.value.code == "host_unavailable" and info.value.attempted is False
        await asyncio.sleep(0.05)
        assert events.count("host_exit") == 1
        with pytest.raises(HandsError) as info:
            await host.element("e77.1")  # refs de antes: target_gone sin reiniciar
        assert info.value.code == "target_gone"
        assert len(await host.windows()) == 2  # reinicio perezoso
        second_pid = host.host_pid
        assert second_pid != first_pid
        after = [o["op"] for o in host.ops() if o["pid"] == second_pid]
        assert after[:3] == ["hello", "protect", "stop"]
        with pytest.raises(HandsError) as info:
            await host.close_window(101, 202)  # mutante: EOF ⇒ intentado
        assert info.value.code == "host_unavailable" and info.value.attempted is True
    finally:
        await host.close()


async def test_stop_is_sent_while_another_request_is_pending(fake_factory):
    host = fake_factory()
    await host.start()
    try:
        waiting = asyncio.create_task(host.wait_window(WindowMatch(pids=(1,)), 8))
        await asyncio.sleep(0.3)
        assert not waiting.done()
        started = time.monotonic()
        await host.stop()
        assert time.monotonic() - started < 1.0
        with pytest.raises(HandsError) as info:
            await asyncio.wait_for(waiting, 3)
        assert info.value.code == "stopped"
        await host.reset_stop()
        ops = [o["op"] for o in host.ops()]
        assert ops.index("stop") > ops.index("wait_window")
        assert ops[-1] == "reset_stop"
    finally:
        await host.close()


async def test_cancelling_a_mutating_request_sends_cancel_and_stop(fake_factory):
    host = fake_factory()
    await host.start()
    try:
        task = asyncio.create_task(host.click(101, 202, point=(1, 1), capture_id="cap-1"))
        await asyncio.sleep(0.3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.sleep(0.2)
        logged = host.ops()
        ops = [o["op"] for o in logged]
        assert "stop" in ops and "cancel" in ops
        assert next(o for o in logged if o["op"] == "cancel")["args"] == ["id"]
        assert host._stop_requested is True
        await host.reset_stop()
        assert host._stop_requested is False
        ops = [o["op"] for o in host.ops()]
        # El clic abandonado terminó ANTES de quitar la parada.
        assert ops.index("click_done") < ops.index("reset_stop")
    finally:
        await host.close()


async def test_a_queued_request_is_timed_from_its_own_start(fake_factory):
    # Regresión: el plazo de una petición contaba el tiempo que pasaba en la
    # cola del anfitrión detrás de otra; al vencer mataba al anfitrión y hacía
    # fallar también a la petición inocente que estaba en curso.
    host = fake_factory(timeouts={"monitors": 0.8})
    events: list[str] = []
    host.on_event(lambda name, _data: events.append(name))
    await host.start()
    try:
        first_pid = host.host_pid
        waiting = asyncio.create_task(host.wait_window(WindowMatch(pids=(1,)), 1.5))
        await asyncio.sleep(0.1)
        started = time.monotonic()
        assert len(await host.monitors()) == 1
        assert time.monotonic() - started >= 1.0  # esperó en el cliente, sin gastar su plazo
        assert await waiting is None
        assert host.host_pid == first_pid and "host_exit" not in events
    finally:
        await host.close()


async def test_a_cancelled_request_still_waiting_in_the_client_is_never_sent(fake_factory):
    host = fake_factory()
    await host.start()
    try:
        waiting = asyncio.create_task(host.wait_window(WindowMatch(pids=(1,)), 1.0))
        await asyncio.sleep(0.1)
        launch = asyncio.create_task(host.launch(r"C:\no\existe\nada.exe"))
        await asyncio.sleep(0.2)
        launch.cancel()
        with pytest.raises(asyncio.CancelledError):
            await launch
        assert await waiting is None
        await host.reset_stop()
        assert len(await host.windows()) == 2
        ops = [o["op"] for o in host.ops()]
        assert "launch" not in ops and "stop" not in ops
        assert host._stop_requested is False
    finally:
        await host.close()


async def test_a_cancelled_read_is_interrupted_and_does_not_stall_the_next_request(fake_factory):
    host = fake_factory()
    await host.start()
    try:
        waiting = asyncio.create_task(host.wait_window(WindowMatch(pids=(1,)), 8))
        await asyncio.sleep(0.3)
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
        started = time.monotonic()
        assert len(await host.windows()) == 2
        assert time.monotonic() - started < 2.0
        ops = [o["op"] for o in host.ops()]
        assert ops.index("cancel") < ops.index("windows")
        assert "stop" not in ops and host._stop_requested is False  # una lectura no deja parada
    finally:
        await host.close()


async def test_reset_stop_waits_for_the_abandoned_effect_and_a_later_stop_wins(fake_factory):
    host = fake_factory()
    await host.start()
    try:
        await host.snapshot(101, 202)
        selecting = asyncio.create_task(host.select("e77.1"))  # el falso tarda 1 s e ignora cancel
        await asyncio.sleep(0.2)
        selecting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await selecting
        resetting = asyncio.create_task(host.reset_stop())
        await asyncio.sleep(0.2)
        assert not resetting.done()  # espera a que el anfitrión termine lo abandonado
        await host.stop()  # el usuario vuelve a parar mientras tanto
        await asyncio.wait_for(resetting, 3)
        ops = [o["op"] for o in host.ops()]
        assert "select_done" in ops and "reset_stop" not in ops
        assert host._stop_requested is True
        await host.reset_stop()  # ahora sí
        assert host._stop_requested is False and [o["op"] for o in host.ops()][-1] == "reset_stop"
    finally:
        await host.close()


async def test_hotkey_stop_is_remembered_and_reapplied_after_a_restart(fake_factory):
    host = fake_factory()
    await host.start()
    try:
        await host.guard_start(watch_input=True, hotkey="ctrl+alt+end")  # el falso pulsa el atajo
        await asyncio.sleep(0.2)
        assert host._stop_requested is True
        first_pid = host.host_pid
        with pytest.raises(HandsError):
            await host.window_info(101)  # el anfitrión muere
        await host.windows()  # reinicio perezoso
        after = [o["op"] for o in host.ops() if o["pid"] == host.host_pid]
        assert host.host_pid != first_pid and after[:3] == ["hello", "stop", "guard_start"]
    finally:
        await host.close()


async def test_element_operations_forward_their_window_binding(fake_factory):
    host = fake_factory()
    await host.start()
    try:
        await host.snapshot(101, 202)
        await host.element("e77.1", hwnd=101, expect_pid=202)
        await host.element("e77.1")
        await host.set_value("e77.1", "x", hwnd=101, expect_pid=202)
        await host.invoke("e77.1", hwnd=101, expect_pid=202)
        await host.toggle("e77.1", hwnd=101, expect_pid=202)
        await host.select("e77.1", hwnd=101, expect_pid=202)
        await host.expand("e77.1", False, hwnd=101, expect_pid=202)
        await host.read_text("e77.1", 10, hwnd=101, expect_pid=202)
        sent = [(o["op"], o["args"]) for o in host.ops()
                if o["op"] in {"element", "set_value", "invoke", "toggle", "select", "expand", "read_text"}]
        assert sent == [
            ("element", ["expect_pid", "hwnd", "ref"]), ("element", ["ref"]),
            ("set_value", ["expect_pid", "hwnd", "ref", "text"]), ("invoke", ["expect_pid", "hwnd", "ref"]),
            ("toggle", ["expect_pid", "hwnd", "ref"]), ("select", ["expect_pid", "hwnd", "ref"]),
            ("expand", ["expand", "expect_pid", "hwnd", "ref"]),
            ("read_text", ["expect_pid", "hwnd", "max_chars", "ref"]),
        ]
    finally:
        await host.close()


def test_cached_info_reads_the_toggle_state_only_for_toggleable_elements(monkeypatch):
    from asuna.hands.windows import uia as uia_mod

    u = object.__new__(uia_mod.Uia)
    for name, value in (("get_int", 50002), ("get_bstr", ""), ("get_rect", None), ("get_bool", False),
                        ("get_ptr", 0)):
        monkeypatch.setattr(uia_mod, name, lambda *_args, _v=value: _v)
    cached: dict[int, object] = {uia_mod.PROP_RUNTIME_ID: (42, 1)}
    monkeypatch.setattr(uia_mod.Uia, "_cached_variant", lambda self, el, prop: cached.get(prop))
    toggle_available = dict(uia_mod.PATTERN_AVAILABLE_PROPS)
    toggle_prop = next(p for p, name in toggle_available.items() if name == "toggle")
    assert u._cached_info(7)["toggle_state"] is None  # sin TogglePattern
    cached[toggle_prop] = True
    assert u._cached_info(7)["toggle_state"] is None  # TogglePattern sin estado legible
    for raw, state in ((0, "off"), (1, "on"), (2, "indeterminate"), (9, None), (True, None)):
        cached[uia_mod.PROP_TOGGLE_STATE] = raw
        info = u._cached_info(7)
        assert info["toggle_state"] == state
        assert uia_mod.Uia._element_dict("e1.1", 5, info, 1, None)["toggle_state"] == state
    assert uia_mod.PROP_TOGGLE_STATE in uia_mod.CACHED_PROPS


@pytest.mark.parametrize("role,password,legacy,expected", [
    (50005, False, "https://xpui.app.spotify.com/track/" + "a" * 22,
     "https://xpui.app.spotify.com/track/" + "a" * 22),
    (50005, False, "file:///private.txt", None),
    (50005, False, "javascript:alert(1)", None),
    (50005, True, "https://example.com/private", None),
    (50004, False, "https://example.com/private", None),
])
def test_legacy_value_only_exposes_nonpassword_web_links(monkeypatch, role, password, legacy, expected):
    from asuna.hands.windows import uia as uia_mod
    u = object.__new__(uia_mod.Uia)
    for name, value in (("get_int", role), ("get_bstr", ""), ("get_rect", None), ("get_ptr", 0)):
        monkeypatch.setattr(uia_mod, name, lambda *_args, _v=value: _v)
    monkeypatch.setattr(uia_mod, "get_bool", lambda _el, prop: password if prop == uia_mod.EL_CACHED_IS_PASSWORD else False)
    requested = []
    def cached(self, el, prop):
        requested.append(prop)
        return {uia_mod.PROP_RUNTIME_ID: (42, 1), uia_mod.PROP_LEGACY_VALUE: legacy}.get(prop)
    monkeypatch.setattr(uia_mod.Uia, "_cached_variant", cached)
    assert u._cached_info(7)["value"] == expected
    assert (uia_mod.PROP_LEGACY_VALUE in requested) is (role == 50005 and not password)


@pytest.mark.parametrize("text", [None, "https://example.com/canción", "a" * 3000])
def test_cached_bstr_is_bounded_and_variant_is_released(monkeypatch, text):
    import ctypes
    from types import SimpleNamespace
    from asuna.hands.windows import uia as uia_mod
    value = ctypes.create_unicode_buffer(text) if text is not None else None
    cleared = []
    def read(_el, _method, _types, _prop, ptr):
        ptr._obj.vt = uia_mod.VT_BSTR
        ptr._obj.u.bstrVal = ctypes.addressof(value) if value is not None else 0
        return 0
    monkeypatch.setattr(uia_mod, "vcall", read)
    monkeypatch.setattr(uia_mod, "ole", lambda: SimpleNamespace(
        SysStringLen=lambda _ptr: len(text or ""), VariantClear=lambda ptr: cleared.append(ptr._obj.vt)))
    result = object.__new__(uia_mod.Uia)._cached_variant(7, uia_mod.PROP_LEGACY_VALUE)
    assert result == (text or "")[:uia_mod.MAX_SNAPSHOT_VALUE]
    assert cleared == [uia_mod.VT_BSTR]


def test_element_from_dict_reads_a_closed_toggle_state():
    from asuna.hands.windows.host_client import element_from_dict

    base = {"ref": "e1.1", "hwnd": 1, "role": "checkbox", "name": "Listo", "automation_id": "",
            "class_name": "Button", "rect": None, "enabled": True, "focusable": True, "focused": False,
            "offscreen": False, "patterns": ["toggle"], "value": None, "is_password": False}
    assert element_from_dict(base).toggle_state is None  # anfitrión sin el campo
    for state in ("on", "off", "indeterminate"):
        assert element_from_dict({**base, "toggle_state": state}).toggle_state == state
    for bad in ("ON", "sí", 1, True, None):
        assert element_from_dict({**base, "toggle_state": bad}).toggle_state is None


def test_window_from_dict_reads_the_effective_process():
    base = {"hwnd": 1, "pid": 2, "process": "applicationframehost.exe", "title": "t", "class_name": "c",
            "rect": [0, 0, 1, 1], "monitor": 1, "visible": True, "minimized": False, "maximized": False,
            "foreground": False, "protected": False}
    old = window_from_dict(base)
    assert (old.app_pid, old.app_process, old.effective_pid) == (0, "", 2)
    new = window_from_dict({**base, "app_pid": 9, "app_process": "calculatorapp.exe"})
    assert (new.effective_pid, new.effective_process) == (9, "calculatorapp.exe")
    with pytest.raises(HandsError):
        window_from_dict({**base, "app_pid": "nueve"})


async def test_errors_keep_code_attempted_and_detail(fake_factory):
    host = fake_factory()
    await host.start()
    try:
        await host.snapshot(101, 202)
        with pytest.raises(HandsError) as info:
            await host.type_text(101, 202, "hola!", ref="e77.1")
        assert info.value.code == "user_input"
        assert info.value.attempted is True
        assert info.value.detail == {"sent": 2, "total": 5}
        assert "hola" not in str(info.value)
    finally:
        await host.close()


async def test_capture_decodes_base64_png(fake_factory):
    host = fake_factory()
    await host.start()
    try:
        shot = await host.capture(hwnd=5, max_width=64)
        assert shot.capture_id == "cap-1" and (shot.width, shot.height) == (2, 1)
        assert shot.rect == Rect(0, 0, 2, 1) and shot.hwnd == 5
        chunks = dict(_png_chunks(shot.png))
        assert struct.unpack(">II", chunks[b"IHDR"][:8]) == (2, 1)
        assert zlib.decompress(chunks[b"IDAT"]) == b"\x00" + bytes([1, 2, 3, 4, 5, 6])
        assert "cap-1" in repr(shot) and "PNG" not in repr(shot)
    finally:
        await host.close()


async def test_close_is_idempotent_and_blocks_further_requests(fake_factory):
    host = fake_factory()
    await host.start()
    pid = host.host_pid
    await host.close()
    await host.close()
    assert not _pid_alive(pid)
    with pytest.raises(HandsError) as info:
        await host.windows()
    assert info.value.code == "host_unavailable"
    await host.start()  # reabrir explícitamente sí se permite
    try:
        assert len(await host.windows()) == 2
    finally:
        await host.close()


async def test_environment_is_scrubbed(fake_factory, scratch, monkeypatch):
    monkeypatch.setenv("ASUNA_MASTER", "x")
    monkeypatch.setenv("OPENAI_API_KEY", "x")
    monkeypatch.setenv("GITHUB_TOKEN", "x")
    monkeypatch.setenv("DB_PASSWORD", "x")
    monkeypatch.setenv("SHOKO_MASTER_KEY", "x")
    monkeypatch.setenv("SOME_SECRET", "x")
    monkeypatch.setenv("SHOKO_HANDS_KEEP", "x")
    host = fake_factory()
    await host.start()
    await host.close()
    names = {n.upper() for n in json.loads((scratch / "env.json").read_text(encoding="utf-8"))}
    assert "SHOKO_HANDS_KEEP" in names and "PYTHONIOENCODING" in names
    for banned in ("ASUNA_MASTER", "OPENAI_API_KEY", "GITHUB_TOKEN", "DB_PASSWORD", "SHOKO_MASTER_KEY",
                   "SOME_SECRET"):
        assert banned not in names


# --- Anfitrión real, solo protocolo (no toca ventanas) --------------------------------------------------


@only_windows
def test_real_host_protocol_edges(scratch):
    env = scrub_env(dict(os.environ))
    # Un «.exe» que NO es un ejecutable: si la parada fallara, el error sería
    # process_failed (nunca se abre nada).
    not_a_program = scratch / "no_es_programa.exe"
    not_a_program.write_bytes(b"no es un ejecutable")
    proc = subprocess.Popen(
        [sys.executable, "-X", "utf8", "-u", "-m", "asuna.hands.windows.host", "--parent-pid", str(os.getpid())],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
        creationflags=0x08000000)
    try:
        def send(raw: bytes) -> None:
            proc.stdin.write(raw + b"\n")
            proc.stdin.flush()

        def recv() -> dict:
            line = proc.stdout.readline()
            assert line, "el anfitrión cerró su salida"
            return json.loads(line)

        send(b'{"id":1,"op":"hello","args":{}}')
        hello = recv()
        assert hello["ok"] and hello["result"]["version"] == P.PROTOCOL_VERSION
        assert hello["result"]["dpi_awareness"] == "per_monitor_v2"
        assert {os.getpid(), hello["result"]["pid"]} <= set(hello["result"]["protected_pids"])
        send(b'{"id":2,"op":"stop","args":{}}')
        assert recv() == {"id": 2, "ok": True, "result": {}}
        # Con la parada activa, un lanzamiento válido no ocurre.
        harmless = json.dumps({"id": 3, "op": "launch", "args": {"path": str(not_a_program)}})
        send(harmless.encode("ascii"))
        stopped = recv()
        assert stopped["error"]["code"] == "stopped" and stopped["error"]["attempted"] is False
        send(b'{"id":4,"op":"reset_stop","args":{}}')
        assert recv()["ok"]
        # Sin parada, ese mismo archivo no arranca: prueba que la anterior no pasó por azar.
        send(json.dumps({"id": 30, "op": "launch", "args": {"path": str(not_a_program)}}).encode("ascii"))
        failed = recv()
        assert failed["error"]["code"] == "process_failed" and failed["error"]["attempted"] is False
        script = scratch / "script.bat"
        script.write_bytes(b"@echo off\r\n")
        send(json.dumps({"id": 31, "op": "launch", "args": {"path": str(script), "args": ["&", "calc"]}})
             .encode("ascii"))
        refused = recv()
        assert refused["error"]["code"] == "policy_denied" and refused["error"]["detail"] == {
            "reason": "not_executable"}
        cases = [
            (b'{"id":5,"op":"bogus","args":{}}', "invalid_args"),
            (b'{"id":6,"op":"windows", broken', "invalid_args"),
            (b'{"id":7,"op":"focus","args":{"hwnd":"x","expect_pid":1}}', "invalid_args"),
            (b'{"id":8,"op":"launch","args":{"path":"relativo.exe"}}', "invalid_args"),
            (b'{"id":9,"op":"launch","args":{"path":"C:\\\\no\\\\existe\\\\nada.exe"}}', "not_found"),
            (b'{"id":10,"op":"focus","args":{"hwnd":1,"expect_pid":1}}', "target_gone"),
            (b'{"id":11,"op":"element","args":{"ref":"e1.1"}}', "target_gone"),
            (b'{"id":12,"op":"keys","args":{"hwnd":1,"expect_pid":1,"keys":["ctrl+alt+delete"]}}',
             "policy_denied"),
            (b'{"id":13,"op":"windows","args":{"sorpresa":1}}', "invalid_args"),
            (b'{"id":14,"op":"protect","args":{"pids":[' + str(os.getpid()).encode() + b']}}', None),
            (b'{"id":15,"op":"cancel","args":{"id":999}}', None),
            (b'{"id":16,"op":"cancel","args":{"id":"x"}}', "invalid_args"),
            (b'{"id":17,"op":"invoke","args":{"ref":"e1.1","hwnd":5}}', "invalid_args"),
            (b'{"id":18,"op":"keys","args":{"hwnd":1,"expect_pid":1,"keys":["win+r"]}}', "policy_denied"),
        ]
        for raw, code in cases:
            send(raw)
            reply = recv()
            if code is None:
                assert reply["ok"]
            else:
                assert reply["ok"] is False and reply["error"]["code"] == code, reply
                assert reply["error"]["attempted"] is False
        send(b'{"id":20,"op":"shutdown","args":{}}')
        assert recv() == {"id": 20, "ok": True, "result": {}}
        assert proc.wait(5) == 0
        assert proc.stderr.read() == b""
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(5)
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            stream.close()


@only_windows
def test_real_host_exits_on_stdin_eof():
    proc = subprocess.Popen(
        [sys.executable, "-X", "utf8", "-u", "-m", "asuna.hands.windows.host", "--parent-pid", str(os.getpid())],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        env=scrub_env(dict(os.environ)), creationflags=0x08000000)
    try:
        proc.stdin.close()
        assert proc.wait(8) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.stdout.close()


@only_windows
def test_real_host_exits_when_parent_dies():
    # Un padre efímero que duerme; el anfitrión debe salir cuando ese pid muere.
    parent = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(1.2)"],
                              creationflags=0x08000000)
    proc = subprocess.Popen(
        [sys.executable, "-X", "utf8", "-u", "-m", "asuna.hands.windows.host", "--parent-pid", str(parent.pid)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        env=scrub_env(dict(os.environ)), creationflags=0x08000000)
    try:
        parent.wait(5)
        assert proc.wait(8) == 0
    finally:
        for p in (proc, parent):
            if p.poll() is None:
                p.kill()
        proc.stdin.close()
        proc.stdout.close()


@only_windows
def test_guard_thread_that_dies_unasked_fails_closed():
    import queue as queue_mod

    from asuna.hands.windows.guard import Guard

    events: queue_mod.SimpleQueue = queue_mod.SimpleQueue()
    guard = Guard(threading.Event(), events)
    # Sin ganchos ni atajo: solo su ventana oculta propia (no toca la entrada del usuario).
    guard.start(watch_input=False, hotkey=None)
    try:
        assert guard.running and guard.fault() is None
        # El hilo termina sin que nadie lo pida (como si fallara por dentro).
        assert win32.api().PostThreadMessageW(guard._thread_id, win32.WM_QUIT, 0, 0)
        guard._thread.join(3)
        assert not guard.running and guard.failed and guard.fault() == "guard_down"
        seen = []
        while not events.empty():
            seen.append(events.get_nowait())
        assert ("guard_error", {"code": "guard_exited"}) in seen
        host = host_mod.Host(0, io.BytesIO())
        host.guard = guard
        with pytest.raises(HandsError) as caught:
            host.check_user()
        assert caught.value.code == "unsupported" and caught.value.detail == {"reason": "guard_down"}
    finally:
        guard.stop()
    assert guard.fault() is None and not guard.running


@only_windows
def test_struct_sizes_match_x64_abi():
    import ctypes

    from asuna.hands.windows import uia

    assert ctypes.sizeof(win32.INPUT) == 40
    assert ctypes.sizeof(win32.MONITORINFOEXW) == 104
    assert ctypes.sizeof(win32.PROCESSENTRY32W) == 568
    assert ctypes.sizeof(win32.MSG) == 48
    assert ctypes.sizeof(win32.KBDLLHOOKSTRUCT) == 24
    assert ctypes.sizeof(win32.MSLLHOOKSTRUCT) == 32
    assert ctypes.sizeof(win32.WNDCLASSEXW) == 80
    assert ctypes.sizeof(uia.VARIANT) == 24
    assert ctypes.sizeof(uia.GUID) == 16
    assert uia.GUID.parse(uia.IID_IUIAUTOMATION).Data1 == 0x30CBE57D


@only_windows
def test_unicode_inputs_are_tagged_and_split_surrogates():
    items = win32.unicode_inputs("🎉")
    assert len(items) == 4
    assert all(i.u.ki.dwExtraInfo == P.INJECT_TAG for i in items)
    assert [i.u.ki.wScan for i in items] == [0xD83C, 0xD83C, 0xDF89, 0xDF89]
    assert [i.u.ki.dwFlags for i in items] == [4, 6, 4, 6]
    move = win32.mouse_move_input(10, 10, Rect(0, 0, 100, 100))
    assert move.u.mi.dwExtraInfo == P.INJECT_TAG
    assert move.u.mi.dwFlags == 0x8000 | 0x4000 | 0x0001
    double = win32.mouse_button_inputs("left", double=True)
    assert len(double) == 4 and all(i.u.mi.dwExtraInfo == P.INJECT_TAG for i in double)
    assert len({i.u.mi.dwFlags for i in double}) == 2
    assert len(win32.mouse_button_inputs("right")) == 2
    ctrl_end = win32.chord_inputs(win32.parse_chord("ctrl+end"))
    assert [(i.u.ki.wVk, i.u.ki.dwFlags) for i in ctrl_end] == [(0x11, 0), (0x23, 1), (0x23, 3), (0x11, 2)]
    assert all(i.u.ki.dwExtraInfo == P.INJECT_TAG for i in ctrl_end)
