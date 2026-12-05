"""Manos de escritorio REALES: anfitrión + app de prueba oficial de Shoko.

Doble candado: ``-m hands_live`` y ``SHOKO_HANDS_LIVE=1``. Solo se actúa sobre
ventanas y procesos que estas pruebas crean (la app de prueba lanzada por el
propio anfitrión); nunca se leen ni se imprimen títulos de otras ventanas.
Los movimientos de ratón inyectados se deshacen y todo lo abierto se cierra,
incluso si la prueba falla.
"""

from __future__ import annotations

import asyncio
import os
import struct
import subprocess
import sys
import tempfile
import textwrap
import time
import uuid
import zlib
from pathlib import Path
from types import SimpleNamespace

import pytest

from asuna.hands.models import HandsError, Rect
from asuna.hands.ports import WindowMatch
from asuna.hands.windows import sample_app, win32
from asuna.hands.windows.host_client import WindowsHost, scrub_env
from asuna.hands.windows.protocol import INJECT_TAG

pytestmark = [
    pytest.mark.hands_live,
    pytest.mark.skipif(os.name != "nt", reason="solo Windows"),
    pytest.mark.skipif(os.environ.get("SHOKO_HANDS_LIVE") != "1",
                       reason="doble candado: -m hands_live + SHOKO_HANDS_LIVE=1"),
]

PYTHONW = Path(sys.executable).with_name("pythonw.exe")
STOP_CHORD = "ctrl+alt+shift+f12"


# --- Utilidades ---------------------------------------------------------------------------


@pytest.fixture
def scratch():
    """Carpeta temporal propia que se BORRA al terminar (no se deja nada)."""
    holder = tempfile.TemporaryDirectory(prefix="shoko-hands-live-")
    try:
        yield Path(holder.name)
    finally:
        for _attempt in range(20):
            try:
                holder.cleanup()
                break
            except OSError:
                time.sleep(0.1)


@pytest.fixture
async def host():
    events: list[tuple[str, dict]] = []
    desktop = WindowsHost(parent_pid=os.getpid())
    desktop.on_event(lambda name, data: events.append((name, data)))
    desktop.events = events  # type: ignore[attr-defined]
    await desktop.start()
    try:
        yield desktop
    finally:
        await desktop.close()


async def _launch_sample(desktop: WindowsHost, owned: set[int], extra: tuple[str, ...] = ()) -> SimpleNamespace:
    title = f"Shoko prueba {uuid.uuid4().hex[:10]}"
    launcher = await desktop.launch(str(PYTHONW), ("-X", "utf8", "-m", "asuna.hands.windows.sample_app",
                                                   "--title", title, *extra))
    owned.add(launcher)
    win = await desktop.wait_window(WindowMatch(pids=(launcher,), class_names=(sample_app.CLASS_NAME,),
                                                title_contains=title), 25)
    assert win is not None, "la app de prueba no abrió su ventana"
    owned.add(win.pid)
    return SimpleNamespace(win=win, hwnd=win.hwnd, pid=win.pid, launcher=launcher, title=title)


async def _cleanup(desktop: WindowsHost, owned: set[int], hwnds: list[tuple[int, int]]) -> None:
    with _suppress():
        await desktop.protect(())
    with _suppress():
        await desktop.reset_stop()
    for hwnd, pid in hwnds:
        if win32.is_window(hwnd) and win32.window_pid(hwnd) == pid:
            with _suppress():
                await desktop.close_window(hwnd, pid)
    for pid in owned:
        if not win32.wait_process_exit(pid, 3000):
            win32.terminate_process(pid)


class _suppress:
    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return exc_type is not None and issubclass(exc_type, (HandsError, OSError))


@pytest.fixture
async def sample(host):
    owned: set[int] = set()
    app = None
    try:
        app = await _launch_sample(host, owned)
        yield app
    finally:
        await _cleanup(host, owned, [(app.hwnd, app.pid)] if app else [])


def _find(snapshot, role: str, name: str):
    matches = [e for e in snapshot.elements if e.role == role and e.name == name]
    assert len(matches) == 1, f"se esperaba un {role} llamado {name!r}"
    return matches[0]


def _count_label(snapshot):
    (label,) = [e for e in snapshot.elements if e.role == "text" and e.name.startswith(sample_app.COUNT_PREFIX)]
    return label


async def _contract(desktop: WindowsHost, app) -> SimpleNamespace:
    snap = await desktop.snapshot(app.hwnd, app.pid)
    return SimpleNamespace(snap=snap, edit=_find(snap, "edit", sample_app.EDIT_NAME),
                           button=_find(snap, "button", sample_app.BUTTON_NAME),
                           check=_find(snap, "checkbox", sample_app.CHECK_NAME), label=_count_label(snap))


async def _read_until(desktop: WindowsHost, ref: str, expected: str, timeout_s: float = 2.0) -> str:
    """Lee hasta ver `expected` (la app procesa la entrada de forma asíncrona).
    Compara con los saltos de línea normalizados."""
    deadline = time.monotonic() + timeout_s
    text = ""
    while time.monotonic() < deadline:
        text, _truncated = await desktop.read_text(ref)
        text = text.replace("\r\n", "\n")
        if text == expected:
            return text
        await asyncio.sleep(0.05)
    return text


def _png_chunks(data: bytes) -> dict[bytes, bytes]:
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    pos, out = 8, {}
    while pos < len(data):
        (length,) = struct.unpack(">I", data[pos:pos + 4])
        kind, body = data[pos + 4:pos + 8], data[pos + 8:pos + 8 + length]
        assert struct.unpack(">I", data[pos + 8 + length:pos + 12 + length])[0] == zlib.crc32(kind + body)
        out[kind] = out.get(kind, b"") + body
        pos += 12 + length
    return out


INJECTOR = textwrap.dedent(r'''
    import sys, time
    from asuna.hands.windows import win32
    win32.set_dpi_awareness()
    mode, tag = sys.argv[1], int(sys.argv[2])
    if mode == "mouse":
        x, y = win32.cursor_pos()
        virtual = win32.virtual_screen()
        target = x + 40 if x + 40 < virtual.right else x - 40
        def move(px, py):
            item = win32.mouse_move_input(px, py, virtual)
            item.u.mi.dwExtraInfo = tag
            win32.send_inputs([item])
        delivered = False
        try:
            move(target, y)
            time.sleep(0.15)
            delivered = win32.cursor_pos()[0] == target
        finally:
            move(x, y)
        print("delivered" if delivered else "blocked")
    elif mode == "keys":
        chord = win32.parse_chord(sys.argv[3])
        items = win32.chord_inputs(chord)
        for item in items:
            item.u.ki.dwExtraInfo = tag
        win32.send_inputs(items)
''')


def _inject(scratch: Path, mode: str, tag: int, *extra: str) -> str:
    script = scratch / "injector.py"
    script.write_text(INJECTOR, encoding="utf-8")
    done = subprocess.run([sys.executable, "-X", "utf8", str(script), mode, str(tag), *extra],
                          env=scrub_env(dict(os.environ)), creationflags=0x08000000, timeout=20, check=True,
                          capture_output=True, text=True)
    return done.stdout.strip()


# --- Pruebas ---------------------------------------------------------------------------------


async def test_hello_reports_per_monitor_v2_and_protects_parent(host):
    assert host.host_pid and host.host_pid != os.getpid()
    monitors = await host.monitors()
    assert monitors and monitors[0].index == 1 and monitors[0].primary
    assert [m.index for m in monitors] == list(range(1, len(monitors) + 1))
    for mon in monitors:
        assert mon.scale == pytest.approx(mon.dpi / 96.0, abs=1e-3)
        assert mon.work.width > 0 and win32.rect_within(mon.work, mon.rect)


async def test_windows_lists_sample_and_marks_protected(host, sample):
    listed = await host.windows()
    mine = [w for w in listed if w.hwnd == sample.hwnd]
    assert len(mine) == 1
    assert mine[0].pid == sample.pid and mine[0].class_name == sample_app.CLASS_NAME
    assert mine[0].title == sample.title and not mine[0].protected
    assert all(not w.protected for w in listed)
    await host.protect((sample.pid,))
    assert sample.hwnd not in {w.hwnd for w in await host.windows()}
    (marked,) = [w for w in await host.windows(include_protected=True) if w.hwnd == sample.hwnd]
    assert marked.protected
    for make in (lambda: host.focus(sample.hwnd, sample.pid), lambda: host.snapshot(sample.hwnd, sample.pid),
                 lambda: host.capture(hwnd=sample.hwnd), lambda: host.close_window(sample.hwnd, sample.pid)):
        with pytest.raises(HandsError) as info:
            await make()
        assert info.value.code == "protected_target" and info.value.attempted is False
    await host.protect(())
    assert (await host.window_info(sample.hwnd)).protected is False


async def test_wait_window_by_pid_follows_the_launcher_child(host, sample):
    assert sample.win.process == "pythonw.exe"
    assert sample.win.visible and not sample.win.minimized
    assert await host.wait_window(WindowMatch(pids=(sample.launcher,), class_names=(sample_app.CLASS_NAME,)),
                                  3) is not None
    started = time.monotonic()
    assert await host.wait_window(WindowMatch(pids=(sample.launcher,), class_names=("NoExiste",)), 0.5) is None
    assert time.monotonic() - started < 3
    with pytest.raises(HandsError) as info:
        await host.focus(sample.hwnd, sample.pid + 1)
    assert info.value.code == "target_changed"


async def test_snapshot_exposes_the_contract(host, sample):
    started = time.monotonic()
    ui = await _contract(host, sample)
    assert time.monotonic() - started < 3
    assert ui.snap.elements[0].role == "window" and ui.snap.elements[0].parent is None
    assert "value" in ui.edit.patterns and ui.edit.value == "" and not ui.edit.is_password
    assert "invoke" in ui.button.patterns and ui.button.enabled
    assert "toggle" in ui.check.patterns
    assert ui.label.name == f"{sample_app.COUNT_PREFIX}0"
    assert all(e.ref.startswith(f"e{ui.snap.epoch}.") for e in ui.snap.elements)
    assert ui.edit.parent == ui.snap.elements[0].ref
    fresh = await host.element(ui.edit.ref)
    assert fresh.ref == ui.edit.ref and fresh.name == sample_app.EDIT_NAME
    small = await host.snapshot(sample.hwnd, sample.pid, max_nodes=3)
    assert len(small.elements) == 3 and small.truncated


async def test_set_value_and_read_text(host, sample):
    ui = await _contract(host, sample)
    assert await host.set_value(ui.edit.ref, "Hola desde Shoko") == "Hola desde Shoko"
    assert await host.read_text(ui.edit.ref) == ("Hola desde Shoko", False)
    assert await host.read_text(ui.edit.ref, max_chars=4) == ("Hola", True)
    assert (await host.read_text(ui.button.ref))[0] == sample_app.BUTTON_NAME


async def _human_guarded(host, make):
    """Ejecuta una acción de entrada con el guardián armado. Si el usuario usa el
    teclado o el ratón a la vez, la prueba se omite (no se da por buena). Lo
    mismo si Windows no cede el primer plano porque el usuario está usando otra
    ventana: el anfitrión se niega ANTES de inyectar nada (por diseño)."""
    try:
        return await make()
    except HandsError as exc:
        _skip_if_human(exc)
        raise


def _skip_if_human(exc: HandsError, *, focus: bool = False) -> None:
    """Omite la prueba cuando el anfitrión se detuvo por el usuario (por diseño)."""
    if exc.code == "user_input":
        pytest.skip("el usuario usó el teclado o el ratón durante la prueba (acción detenida)")
    if exc.code == "not_foreground" and (focus or not exc.attempted):
        pytest.skip("Windows no cedió el primer plano (el usuario usa otra ventana); no se inyectó nada")


async def _focus_or_skip(host, app):
    try:
        return await host.focus(app.hwnd, app.pid)
    except HandsError as exc:
        _skip_if_human(exc, focus=True)
        raise


async def _expect_refusal(host, make) -> HandsError:
    """La acción DEBE negarse; si la detuvo el usuario (entrada o primer plano), se omite."""
    try:
        await make()
    except HandsError as exc:
        _skip_if_human(exc, focus=exc.code == "not_foreground")
        return exc
    pytest.fail("la acción no se negó")


async def test_type_text_with_accents_and_emoji(host, sample):
    ui = await _contract(host, sample)
    await host.set_value(ui.edit.ref, "")
    text = "Hola, ñandú: café ☕ y 🎉\nlínea 2"
    await host.guard_start(watch_input=True, hotkey=None)
    try:
        await host.guard_arm()
        sent = await _human_guarded(host, lambda: host.type_text(sample.hwnd, sample.pid, text, ref=ui.edit.ref,
                                                                 per_char_delay_ms=4))
        assert sent == len(text)
        assert await _read_until(host, ui.edit.ref, text) == text
        await _human_guarded(host, lambda: host.keys(sample.hwnd, sample.pid, ("ctrl+end", "backspace",
                                                                               "backspace")))
        final = await _read_until(host, ui.edit.ref, text[:-2])
        if final != text[:-2] and (await host.guard_status())["input_since_arm"]:
            pytest.skip("el usuario intervino durante las teclas; el resultado no es atribuible")
        assert final == text[:-2]
    finally:
        await host.guard_stop()


async def test_invoke_contar_updates_the_label(host, sample):
    ui = await _contract(host, sample)
    await host.set_value(ui.edit.ref, "abc😀é")
    value, _ = await host.read_text(ui.edit.ref)
    await host.invoke(ui.button.ref)
    expected = f"{sample_app.COUNT_PREFIX}{len(value)}"
    assert await _read_until(host, ui.label.ref, expected) == expected


async def test_toggle_listo(host, sample):
    ui = await _contract(host, sample)
    mine = {"hwnd": sample.hwnd, "expect_pid": sample.pid}
    # El estado se observa antes y después: la comprobación del núcleo compara ambos.
    assert ui.check.toggle_state == "off"
    assert (await host.element(ui.check.ref, **mine)).toggle_state == "off"
    assert await host.toggle(ui.check.ref, **mine) == "on"
    assert (await host.element(ui.check.ref, **mine)).toggle_state == "on"
    assert await host.toggle(ui.check.ref) == "off"
    assert (await host.element(ui.check.ref)).toggle_state == "off"
    # Los controles sin TogglePattern no inventan un estado.
    assert ui.button.toggle_state is None and ui.edit.toggle_state is None


async def test_click_via_ref_restores_cursor(host, sample):
    ui = await _contract(host, sample)
    await host.set_value(ui.edit.ref, "12345")
    # El guardián distingue si el usuario movió el ratón durante la prueba: en ese caso
    # el clic se niega (correcto) o la posición final no es comparable.
    await host.guard_start(watch_input=True, hotkey=None)
    try:
        await host.guard_arm()
        before = win32.cursor_pos()
        await _human_guarded(host, lambda: host.click(sample.hwnd, sample.pid, ref=ui.button.ref))
        after = win32.cursor_pos()
        quiet = not (await host.guard_status())["input_since_arm"]
        expected = f"{sample_app.COUNT_PREFIX}5"
        assert await _read_until(host, ui.label.ref, expected) == expected
        assert (await host.window_info(sample.hwnd)).foreground
        if quiet:
            assert after == before
    finally:
        await host.guard_stop()


async def test_click_by_point_needs_a_fresh_matching_capture(host, sample):
    ui = await _contract(host, sample)
    await host.set_value(ui.edit.ref, "123")
    shot = await host.capture(hwnd=sample.hwnd)
    point = ui.button.rect.center
    with pytest.raises(HandsError) as info:
        await host.click(sample.hwnd, sample.pid, point=point, capture_id="cap-inventada")
    assert info.value.code == "target_changed"
    await _human_guarded(host, lambda: host.click(sample.hwnd, sample.pid, point=point,
                                                  capture_id=shot.capture_id))
    expected = f"{sample_app.COUNT_PREFIX}3"
    assert await _read_until(host, ui.label.ref, expected) == expected
    frame = (await host.window_info(sample.hwnd)).rect
    moved = Rect(frame.left + 40, frame.top + 30, frame.right + 40, frame.bottom + 30)
    await host.place(sample.hwnd, sample.pid, rect=moved)
    with pytest.raises(HandsError) as info:
        await host.click(sample.hwnd, sample.pid, point=point, capture_id=shot.capture_id)
    assert info.value.code == "target_changed"


async def test_keys_policy(host, sample):
    registered = await host.guard_start(watch_input=False, hotkey=STOP_CHORD)
    try:
        for chord, reason in (("ctrl+alt+delete", "secure_attention"), ("win+l", "lock_workstation"),
                              (STOP_CHORD, "stop_hotkey"), ("win+r", "global_shortcut"),
                              ("alt+tab", "global_shortcut"), ("ctrl+shift+esc", "global_shortcut")):
            with pytest.raises(HandsError) as info:
                await host.keys(sample.hwnd, sample.pid, ("enter", chord))
            assert info.value.code == "policy_denied" and info.value.detail["reason"] == reason
            assert info.value.attempted is False
        assert isinstance(registered, bool)
    finally:
        await host.guard_stop()


async def _check_placement(host, sample, mon) -> None:
    placed = await host.place(sample.hwnd, sample.pid, monitor=mon.index)
    assert placed.monitor == mon.index and not placed.maximized
    assert win32.rect_within(placed.rect, mon.work, 8)
    maxed = await host.place(sample.hwnd, sample.pid, state="maximized", monitor=mon.index)
    assert maxed.maximized and maxed.monitor == mon.index
    restored = await host.place(sample.hwnd, sample.pid, state="normal")
    assert not restored.maximized and not restored.minimized and restored.monitor == mon.index
    target = Rect(mon.work.left + 60, mon.work.top + 50, mon.work.left + 60 + 640, mon.work.top + 50 + 460)
    exact = await host.place(sample.hwnd, sample.pid, rect=target)
    assert exact.monitor == mon.index
    assert win32.rect_close(exact.rect, target, 8)
    assert win32.rect_close(win32.frame_rect(sample.hwnd), target, 8)


async def test_place_on_each_monitor_then_maximize_and_restore(host, sample):
    monitors = await host.monitors()
    for mon in monitors[:2]:
        await _check_placement(host, sample, mon)
    minimized = await host.place(sample.hwnd, sample.pid, state="minimized")
    assert minimized.minimized
    focused = await _focus_or_skip(host, sample)
    assert not focused.minimized and focused.foreground
    with pytest.raises(HandsError) as info:
        await host.place(sample.hwnd, sample.pid, monitor=len(monitors) + 1)
    assert info.value.code == "invalid_args"
    with pytest.raises(HandsError) as info:
        await host.place(sample.hwnd, sample.pid, rect=Rect(-50000, -50000, -49000, -49000))
    assert info.value.code == "invalid_args"


async def test_focus_switches_between_two_own_windows(host, sample):
    owned: set[int] = set()
    other = None
    try:
        other = await _launch_sample(host, owned)
        first = await _focus_or_skip(host, sample)
        assert first.foreground
        second = await _focus_or_skip(host, other)
        assert second.foreground
        assert not (await host.window_info(sample.hwnd)).foreground
    finally:
        await _cleanup(host, owned, [(other.hwnd, other.pid)] if other else [])


async def test_capture_decodes(host, sample):
    shot = await host.capture(hwnd=sample.hwnd)
    frame = (await host.window_info(sample.hwnd)).rect
    assert shot.rect == frame and shot.hwnd == sample.hwnd
    assert (shot.width, shot.height) == (frame.width, frame.height)
    chunks = _png_chunks(shot.png)
    width, height = struct.unpack(">II", chunks[b"IHDR"][:8])
    assert (width, height) == (shot.width, shot.height)
    raw = zlib.decompress(chunks[b"IDAT"])
    assert len(raw) == (width * 3 + 1) * height
    assert len(set(raw[1:width * 3 * 20:3])) > 1  # la imagen no es un color plano
    small = await host.capture(hwnd=sample.hwnd, max_width=120)
    assert small.width == 120 and small.height == round(frame.height * 120 / frame.width)


async def test_target_gone_after_close(host, sample):
    ui = await _contract(host, sample)
    assert await host.close_window(sample.hwnd, sample.pid) is True
    assert not win32.is_window(sample.hwnd) or win32.window_pid(sample.hwnd) != sample.pid
    for make in (lambda: host.focus(sample.hwnd, sample.pid), lambda: host.snapshot(sample.hwnd, sample.pid),
                 lambda: host.element(ui.edit.ref), lambda: host.set_value(ui.edit.ref, "x"),
                 lambda: host.type_text(sample.hwnd, sample.pid, "x")):
        with pytest.raises(HandsError) as info:
            await make()
        assert info.value.code == "target_gone" and info.value.attempted is False
    assert win32.wait_process_exit(sample.pid, 5000)


async def _max_was_quiet(host) -> None:
    """Si el guardián vio entrada del usuario, lo escrito en la app no es atribuible."""
    if (await host.guard_status())["input_since_arm"]:
        pytest.skip("el usuario usó el teclado o el ratón durante la prueba; el contenido no es atribuible")


async def test_stop_aborts_typing_and_blocks_until_reset(host, sample):
    ui = await _contract(host, sample)
    await host.set_value(ui.edit.ref, "")
    text = "abcdefghij" * 20
    # El guardián distingue las teclas del usuario (que irían a la app al frente).
    await host.guard_start(watch_input=True, hotkey=None)
    try:
        await host.guard_arm()
        task = asyncio.create_task(host.type_text(sample.hwnd, sample.pid, text, ref=ui.edit.ref,
                                                  per_char_delay_ms=25))
        await asyncio.sleep(0.6)
        started = time.monotonic()
        await host.stop()
        assert time.monotonic() - started < 1.0
        with pytest.raises(HandsError) as info:
            await task
        if info.value.code != "stopped":
            _skip_if_human(info.value, focus=True)  # el usuario intervino antes de la parada
        assert info.value.code == "stopped" and info.value.attempted is True
        sent = info.value.detail["sent"]
        assert 0 < sent < info.value.detail["total"] == len(text)
        await _max_was_quiet(host)
        assert await _read_until(host, ui.edit.ref, text[:sent]) == text[:sent]
        with pytest.raises(HandsError) as info:
            await host.type_text(sample.hwnd, sample.pid, "x", ref=ui.edit.ref)
        assert info.value.code == "stopped" and info.value.attempted is False
        await host.reset_stop()
        assert await _human_guarded(host, lambda: host.type_text(sample.hwnd, sample.pid, "z",
                                                                 ref=ui.edit.ref)) == 1
    finally:
        await host.guard_stop()


def _user_events(host, start: int) -> list[dict]:
    return [data for name, data in host.events[start:] if name == "user_input"]


async def test_guard_counts_untagged_input_and_ignores_tagged(host, sample, scratch):
    # Con una ventana de MÁS integridad al frente (en esta máquina, a veces la
    # invisible GameInputServiceWindow), UIPI descarta en silencio la entrada
    # que inyecta el ayudante y los ganchos no la ven. La app propia al frente
    # evita ese caso; si aun así no llega, la prueba no es concluyente.
    await _focus_or_skip(host, sample)
    await host.guard_start(watch_input=True, hotkey=None)
    try:
        # Fase 1: movimiento inyectado CON la etiqueta del anfitrión → no cuenta.
        # (Si el usuario mueve el ratón a la vez, su entrada física sí cuenta y llega
        # con injected=False; lo que nunca debe aparecer es injected=True.)
        await host.guard_arm()
        start = len(host.events)
        if _inject(scratch, "mouse", INJECT_TAG) != "delivered":
            pytest.skip("Windows descartó la entrada inyectada por el ayudante (UIPI); no concluyente")
        await asyncio.sleep(0.8)
        tagged = _user_events(host, start)
        assert not [d for d in tagged if d["injected"]]
        if not tagged:
            assert await host.guard_status() == {"input_since_arm": False, "last_input_kind": None,
                                                 "running": True, "failed": False}
        # Fase 2: el mismo movimiento SIN etiqueta (otro programa) → intervención.
        seen: list[dict] = []
        for _attempt in range(3):
            await host.guard_arm()
            start = len(host.events)
            if _inject(scratch, "mouse", 0) != "delivered":
                pytest.skip("Windows descartó la entrada inyectada por el ayudante (UIPI); no concluyente")
            deadline = time.monotonic() + 1.5
            while time.monotonic() < deadline:
                seen = [d for d in _user_events(host, start) if d["injected"]]
                if seen:
                    break
                await asyncio.sleep(0.05)
            if seen:
                break
        status = await host.guard_status()
        all_user = [d for n, d in host.events if n == "user_input"]
        assert seen and seen[0] == {"kind": "mouse", "injected": True}, (status, all_user)
        assert status["input_since_arm"] is True and status["last_input_kind"] in ("mouse", "keyboard")
        ui = await _contract(host, sample)
        with pytest.raises(HandsError) as info:
            await host.type_text(sample.hwnd, sample.pid, "no", ref=ui.edit.ref)
        assert info.value.code == "user_input" and info.value.attempted is False
        assert (await host.read_text(ui.edit.ref))[0] == ""
    finally:
        await host.guard_stop()


async def test_stop_hotkey_sets_the_stop_flag(host, sample, scratch):
    ui = await _contract(host, sample)
    try:
        focused = await host.focus(sample.hwnd, sample.pid)
    except HandsError as exc:
        if exc.code == "not_foreground":
            pytest.skip("Windows no cedió el primer plano; no se inyectan teclas fuera de la app propia")
        raise
    registered = await host.guard_start(watch_input=False, hotkey=STOP_CHORD)
    try:
        if not registered:
            pytest.skip("otro programa ya usa el atajo de prueba")
        if not (await host.window_info(sample.hwnd)).foreground or not focused.foreground:
            pytest.skip("la app de prueba no quedó al frente; no se inyectan teclas")
        _inject(scratch, "keys", 0, STOP_CHORD)
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and ("hotkey", {"name": "stop"}) not in host.events:
            await asyncio.sleep(0.05)
        assert ("hotkey", {"name": "stop"}) in host.events
        with pytest.raises(HandsError) as info:
            await host.type_text(sample.hwnd, sample.pid, "no", ref=ui.edit.ref)
        assert info.value.code == "stopped" and info.value.attempted is False
        # Observar sigue permitido con la parada activa (árbol completo).
        again = await _contract(host, sample)
        assert len(again.snap.elements) == len(ui.snap.elements) and not again.snap.truncated
        await host.reset_stop()
        # Para escribir, el guardián vigila también la entrada del usuario.
        await host.guard_start(watch_input=True, hotkey=None)
        await host.guard_arm()
        assert await _human_guarded(host, lambda: host.type_text(sample.hwnd, sample.pid, "ok",
                                                                 ref=ui.edit.ref)) == 2
        await _max_was_quiet(host)
        assert await _read_until(host, ui.edit.ref, "ok") == "ok"
    finally:
        await host.guard_stop()


async def test_display_change_event_reaches_the_client(host):
    await host.guard_start(watch_input=False, hotkey=None)
    hidden = 0
    try:
        # Se habla solo con la ventana oculta del propio anfitrión.
        hidden = int(win32.api().FindWindowExW(None, None, f"ShokoHandsGuard{host.host_pid}", None) or 0)
        assert hidden and win32.window_pid(hidden) == host.host_pid
        assert not win32.is_visible(hidden)
        assert hidden not in {w.hwnd for w in await host.windows(include_protected=True)}
        assert win32.api().PostMessageW(hidden, win32.WM_DISPLAYCHANGE, 32, 0)
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and ("display_changed", {}) not in host.events:
            await asyncio.sleep(0.05)
        assert ("display_changed", {}) in host.events
    finally:
        await host.guard_stop()
    assert not win32.is_window(hidden)


async def test_snapshot_of_a_large_tree_is_bounded_and_fast(host):
    owned: set[int] = set()
    app = None
    try:
        app = await _launch_sample(host, owned, ("--extra-buttons", "450"))
        started = time.monotonic()
        snap = await host.snapshot(app.hwnd, app.pid, max_nodes=400)
        elapsed = time.monotonic() - started
        assert len(snap.elements) == 400 and snap.truncated
        assert elapsed < 3.0, elapsed
        full = await host.snapshot(app.hwnd, app.pid, max_nodes=2000)
        assert not full.truncated and len(full.elements) > 450
        extras = [e for e in full.elements if e.role == "button" and e.name.startswith("Extra ")]
        assert len(extras) == 450
        # Las partes sin HWND (barra de desplazamiento del EDIT) siguen apareciendo.
        edit = next(e for e in full.elements if e.role == "edit")
        assert any(e.parent == edit.ref and e.role == "scrollbar" for e in full.elements)
    finally:
        await _cleanup(host, owned, [(app.hwnd, app.pid)] if app else [])


CALC = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "calc.exe"


async def test_store_app_is_found_by_process_name(host):
    if not CALC.exists():
        pytest.skip("no hay calc.exe")
    if any(exe == "calculatorapp.exe" for _ppid, exe in win32.process_table().values()):
        pytest.skip("ya hay una Calculadora abierta: no se toca la del usuario")
    launcher = await host.launch(str(CALC))
    win = None
    try:
        win = await host.wait_window(WindowMatch(process_names=("calculatorapp.exe",)), 25)
        assert win is not None
        assert win.class_name == "ApplicationFrameWindow" and win.process == "applicationframehost.exe"
        # El proceso efectivo es el que pinta el contenido, no el marco compartido.
        assert win.app_process == "calculatorapp.exe" and win.app_pid > 0 and win.app_pid != win.pid
        assert (win.effective_process, win.effective_pid) == ("calculatorapp.exe", win.app_pid)
        (listed,) = [w for w in await host.windows() if w.hwnd == win.hwnd]
        assert (listed.app_pid, listed.app_process) == (win.app_pid, "calculatorapp.exe")
        # Proteger el pid del contenido protege el marco.
        await host.protect((win.app_pid,))
        assert win.hwnd not in {w.hwnd for w in await host.windows()}
        with pytest.raises(HandsError) as info:
            await host.focus(win.hwnd, win.pid)
        assert info.value.code == "protected_target" and info.value.attempted is False
        await host.protect(())
        assert await host.close_window(win.hwnd, win.pid) is True
    finally:
        with _suppress():
            await host.protect(())
        mine = [pid for pid, (_ppid, exe) in win32.process_table().items() if exe == "calculatorapp.exe"]
        if win is not None and win32.is_window(win.hwnd) and win32.window_pid(win.hwnd) == win.pid:
            with _suppress():
                await host.close_window(win.hwnd, win.pid)
        # No existía ninguna antes de la prueba: toda Calculadora viva es la nuestra.
        for pid in [launcher, *mine]:
            if not win32.wait_process_exit(pid, 5000):
                win32.terminate_process(pid)


async def test_guard_restarts_repeatedly(host):
    for _ in range(5):
        await host.guard_start(watch_input=True, hotkey=STOP_CHORD)
        await host.guard_arm()
        await host.guard_stop()
    assert await host.guard_start(watch_input=False, hotkey=None) is False
    await host.guard_stop()


async def test_host_restarts_after_kill_and_old_refs_are_gone(host, sample):
    ui = await _contract(host, sample)
    old_pid = host.host_pid
    assert win32.terminate_process(old_pid)
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline and not [n for n, _ in host.events if n == "host_exit"]:
        await asyncio.sleep(0.05)
    assert [n for n, _ in host.events if n == "host_exit"] == ["host_exit"]
    with pytest.raises(HandsError) as info:
        await host.read_text(ui.edit.ref)
    assert info.value.code == "target_gone"
    again = await _contract(host, sample)
    assert host.host_pid != old_pid
    assert again.snap.epoch != ui.snap.epoch
    assert (await host.read_text(again.edit.ref))[0] == ""


# --- Regresiones de la revisión ----------------------------------------------------------------


async def test_a_ref_from_one_window_is_refused_on_another(host, sample):
    owned: set[int] = set()
    other = None
    try:
        other = await _launch_sample(host, owned)
        ui_a = await _contract(host, sample)
        ui_b = await _contract(host, other)
        wrong = {"hwnd": other.hwnd, "expect_pid": other.pid}
        for make in (lambda: host.set_value(ui_a.edit.ref, "intruso", **wrong),
                     lambda: host.invoke(ui_a.button.ref, **wrong),
                     lambda: host.toggle(ui_a.check.ref, **wrong),
                     lambda: host.read_text(ui_a.edit.ref, **wrong),
                     lambda: host.element(ui_a.edit.ref, hwnd=sample.hwnd, expect_pid=other.pid),
                     lambda: host.type_text(other.hwnd, other.pid, "intruso", ref=ui_a.edit.ref),
                     lambda: host.click(other.hwnd, other.pid, ref=ui_a.button.ref)):
            with pytest.raises(HandsError) as info:
                await make()
            assert info.value.code == "target_changed" and info.value.attempted is False
        # Nada se escribió ni se pulsó en ninguna de las dos ventanas.
        for ui in (ui_a, ui_b):
            assert (await host.read_text(ui.edit.ref))[0] == ""
            assert (await host.read_text(ui.label.ref))[0] == f"{sample_app.COUNT_PREFIX}0"
        # Ligada a SU ventana, la misma ref sí actúa.
        mine = {"hwnd": sample.hwnd, "expect_pid": sample.pid}
        assert await host.set_value(ui_a.edit.ref, "de A", **mine) == "de A"
        assert await host.read_text(ui_a.edit.ref, **mine) == ("de A", False)
        assert (await host.element(ui_a.edit.ref, **mine)).name == sample_app.EDIT_NAME
        assert (await host.read_text(ui_b.edit.ref))[0] == ""
    finally:
        await _cleanup(host, owned, [(other.hwnd, other.pid)] if other else [])


async def test_children_of_the_parent_are_not_protected_but_protected_pids_cover_their_tree(host):
    # Este proceso de pruebas hace de «Shoko» (pid padre del anfitrión). Su hijo
    # directo es el lanzador pythonw del venv, que abre la app de prueba.
    title = f"Shoko hijo {uuid.uuid4().hex[:10]}"
    launcher = subprocess.Popen([str(PYTHONW), "-X", "utf8", "-m", "asuna.hands.windows.sample_app",
                                 "--title", title], env=scrub_env(dict(os.environ)))
    win = None
    try:
        win = await host.wait_window(WindowMatch(pids=(launcher.pid,), class_names=(sample_app.CLASS_NAME,),
                                                 title_contains=title), 25)
        assert win is not None, "la app de prueba no abrió su ventana"
        parents = {pid: ppid for pid, (ppid, _exe) in win32.process_table().items()}
        assert win.pid == launcher.pid or parents.get(win.pid) == launcher.pid
        # Hijo (o nieto) de «Shoko»: ya NO está protegido por serlo.
        assert not win.protected and win.hwnd in {w.hwnd for w in await host.windows()}
        assert (await host.snapshot(win.hwnd, win.pid)).elements
        # Protegido explícitamente el lanzador: su árbol entero queda protegido.
        await host.protect((launcher.pid,))
        (marked,) = [w for w in await host.windows(include_protected=True) if w.hwnd == win.hwnd]
        assert marked.protected
        with pytest.raises(HandsError) as info:
            await host.snapshot(win.hwnd, win.pid)
        assert info.value.code == "protected_target" and info.value.attempted is False
        await host.protect(())
        assert not (await host.window_info(win.hwnd)).protected
    finally:
        parents = {pid: ppid for pid, (ppid, _exe) in win32.process_table().items()}
        family = [launcher.pid, *win32.descendants([launcher.pid], parents,
                                                   created=win32.process_creation_time, unknown_ok=False)]
        with _suppress():
            await host.protect(())
        if win is not None and win32.is_window(win.hwnd) and win32.window_pid(win.hwnd) == win.pid:
            with _suppress():
                await host.close_window(win.hwnd, win.pid)
        for pid in reversed(family):
            if not win32.wait_process_exit(pid, 3000):
                win32.terminate_process(pid)
        launcher.wait(5)


def _password_length(snapshot) -> str:
    (label,) = [e for e in snapshot.elements
                if e.role == "text" and e.name.startswith(sample_app.PASSWORD_LENGTH_PREFIX)]
    return label.ref


async def test_password_field_never_receives_typed_text_or_keys(host):
    owned: set[int] = set()
    app = None
    try:
        app = await _launch_sample(host, owned, ("--password",))
        snap = await host.snapshot(app.hwnd, app.pid)
        user = _find(snap, "edit", sample_app.USER_NAME)
        password = _find(snap, "edit", sample_app.PASSWORD_NAME)
        length_ref = _password_length(snap)
        assert password.is_password and password.value is None and not user.is_password
        zero = f"{sample_app.PASSWORD_LENGTH_PREFIX}0"

        async def nothing_reached_the_password() -> None:
            assert (await host.read_text(length_ref))[0] == zero

        # 1) Directo al campo: se niega antes de tocar nada.
        with pytest.raises(HandsError) as info:
            await host.type_text(app.hwnd, app.pid, "secreto", ref=password.ref)
        assert info.value.code == "policy_denied" and info.value.attempted is False
        with pytest.raises(HandsError) as info:
            await host.set_value(password.ref, "secreto")
        assert info.value.code == "policy_denied"
        await nothing_reached_the_password()
        await host.guard_start(watch_input=True, hotkey=None)
        await host.guard_arm()
        # 2) Un Tab dentro del texto lleva el foco a la contraseña: lo que sigue no se escribe.
        refusal = await _expect_refusal(host, lambda: host.type_text(app.hwnd, app.pid, "ab\tcd", ref=user.ref,
                                                                     per_char_delay_ms=4))
        assert refusal.code == "policy_denied" and refusal.attempted is True
        assert refusal.detail["sent"] == 3 and refusal.detail["reason"] == "password_field"
        await _max_was_quiet(host)
        assert await _read_until(host, user.ref, "ab") == "ab"
        await nothing_reached_the_password()
        # 3) `keys` con el foco ya en la contraseña: nada.
        refusal = await _expect_refusal(host, lambda: host.keys(app.hwnd, app.pid, ("x",)))
        assert refusal.code == "policy_denied" and refusal.attempted is False
        # 4) `keys` desdel usuario: el Tab sale, la tecla siguiente no.
        assert await _human_guarded(host, lambda: host.type_text(app.hwnd, app.pid, "z", ref=user.ref)) == 1
        refusal = await _expect_refusal(host, lambda: host.keys(app.hwnd, app.pid, ("tab", "y")))
        assert refusal.code == "policy_denied" and refusal.attempted is True
        assert refusal.detail["sent"] == 1
        await _max_was_quiet(host)
        assert await _read_until(host, user.ref, "abz") == "abz"
        await nothing_reached_the_password()
    finally:
        with _suppress():
            await host.guard_stop()
        await _cleanup(host, owned, [(app.hwnd, app.pid)] if app else [])


def _decode_rgb(png: bytes) -> tuple[int, int, bytes]:
    chunks = _png_chunks(png)
    width, height = struct.unpack(">II", chunks[b"IHDR"][:8])
    raw = zlib.decompress(chunks[b"IDAT"])
    stride = width * 3 + 1
    return width, height, b"".join(raw[r * stride + 1:(r + 1) * stride] for r in range(height))


async def test_capture_of_a_dpi_virtualized_window_fills_its_frame(host):
    scaled = [m for m in await host.monitors() if m.dpi != 96]
    if not scaled:
        pytest.skip("no hay un monitor con escala distinta del 100 %")
    owned: set[int] = set()
    app = None
    try:
        app = await _launch_sample(host, owned, ("--dpi-unaware",))
        placed = await host.place(app.hwnd, app.pid, monitor=scaled[0].index)
        assert placed.monitor == scaled[0].index
        shot = await host.capture(hwnd=app.hwnd)
        frame = (await host.window_info(app.hwnd)).rect
        assert shot.rect == frame and (shot.width, shot.height) == (frame.width, frame.height)
        width, height, rgb = _decode_rgb(shot.png)
        # Antes, la ventana salía dibujada a tamaño lógico en la esquina y el
        # resto (un tercio a la derecha y abajo, a 150 %) quedaba negro.
        start = int(width * 0.75)
        dark = total = 0
        for row in range(int(height * 0.2), height, 3):
            for col in range(start, width, 3):
                i = (row * width + col) * 3
                total += 1
                dark += max(rgb[i], rgb[i + 1], rgb[i + 2]) < 24
        assert total and dark / total < 0.25, dark / total
    finally:
        await _cleanup(host, owned, [(app.hwnd, app.pid)] if app else [])
