"""Manos · navegador de Shoko contra Edge REAL (headless, perfil temporal).

Doble candado: `-m hands_live` + `SHOKO_HANDS_LIVE=1`. Cada prueba lanza su
propio Edge headless con un perfil bajo `tmp_path` (nunca un perfil del usuario) y
un servidor http.server en 127.0.0.1 con páginas escritas aquí. No hay red
fuera de loopback: las pruebas añaden al lanzamiento banderas que apagan el
tráfico de fondo del navegador (solo en pruebas; el producto no las usa).
Todo lo que se abre se cierra, también si la prueba falla.
"""

from __future__ import annotations

import asyncio
import functools
import hashlib
import os
import struct
import threading
import zlib
from http.server import BaseHTTPRequestHandler, SimpleHTTPRequestHandler, ThreadingHTTPServer

import pytest

pytestmark = [
    pytest.mark.hands_live,
    pytest.mark.skipif(os.name != "nt", reason="solo Windows"),
    pytest.mark.skipif(os.environ.get("SHOKO_HANDS_LIVE") != "1",
                       reason="doble candado: -m hands_live + SHOKO_HANDS_LIVE=1"),
]

from asuna.hands.cdp import browser as browser_mod  # noqa: E402
from asuna.hands.cdp.browser import ShokoBrowser, discover_executable  # noqa: E402
from asuna.hands.models import HandsError  # noqa: E402

DOWNLOAD_BODY = ("Informe de prueba de Shoko · línea con acentos\n" * 40).encode("utf-8")
DOWNLOAD_SHA = hashlib.sha256(DOWNLOAD_BODY).hexdigest()


@pytest.mark.parametrize("kind,accept,answer,expected", [
    ("confirm", True, None, "true"), ("confirm", False, None, "false"),
    ("prompt", True, "Delta 81", "Delta 81"), ("prompt", True, "", ""),
    ("prompt", False, None, "null"), ("alert", True, None, "undefined"),
])
async def test_live_dialog_through_chat_service(tmp_path, servidor, propios, kind, accept, answer, expected, monkeypatch):
    from cryptography.fernet import Fernet
    from asuna.config.hands import HandsSettings
    from asuna.hands.capability import HandsCapability
    from asuna.hands.journal import HandsJournal
    from asuna.hands.models import TaskState, StepStatus
    from asuna.hands.policy import HandsPolicy
    from asuna.hands.service import HandsService, HandsPorts
    from asuna.security.crypto import FieldCrypto
    from asuna.storage.db import Database
    from asuna.storage.migrations_runner import apply_migrations
    from asuna.storage.repos.hands import HandsRepo
    from asuna.hands.runner import TaskRunner
    from test_hands_service import wait_state, wait_final

    server, base = servidor, servidor.base
    server.extra["/dialog"] = (200, (f'''<!doctype html><title>Diálogo de prueba</title>
        <p id="result">pending</p><script>let r = {kind}("Pregunta Delta 81");
        document.getElementById('result').textContent = 'Resultado:' + String(r);</script>''').encode(), "text/html", {})
    browser = propios.new(tmp_path)
    await browser.ensure()
    browser._conn._default_timeout = .3
    original = TaskRunner._bounded
    monkeypatch.setattr(TaskRunner, "_bounded", lambda self, spec, params:
                        (params, 1.0) if spec.name in ("browser.open", "browser.navigate") else original(self, spec, params))
    db = Database(tmp_path / "state.db")
    await apply_migrations(db)
    service = HandsService(journal=HandsJournal(HandsRepo(db), FieldCrypto(Fernet.generate_key()), owner_id="qa"),
        policy=HandsPolicy(), settings=HandsSettings(), ports=HandsPorts(browser=browser), owner_id="qa")
    try:
        cap = HandsCapability(service)
        request = cap.detect(f"ve a {base}/dialog")
        reply = await cap.handle_request("dialog-qa", request, "es")
        assert reply.task_id, reply.text
        await service.accept(reply.task_id)
        snap = await wait_state(service, reply.task_id, TaskState.NEEDS_INTERVENTION, timeout=5)
        assert snap.escalation.kind == "dialog"
        assert snap.escalation.text_response == (kind == "prompt")
        await asyncio.sleep(1.2)  # exceeds both the action and normal CDP deadlines
        assert service.active_snapshot().state is TaskState.NEEDS_INTERVENTION
        assert not await service.decide(reply.task_id, True, "old-question", "wrong")
        assert await service.decide(reply.task_id, accept, snap.escalation.escalation_id, answer)
        final = await wait_final(service, reply.task_id, timeout=8)
        assert final.state is TaskState.COMPLETED, final.report
        # Independent page state, not the command's returned success flag.
        sid = browser._pages[browser._current]
        result = await browser._conn.call("Runtime.evaluate", {"expression": "document.getElementById('result').textContent", "returnByValue": True}, session_id=sid)
        assert result["result"]["value"] == "Resultado:" + expected
        steps = [s for s in final.steps if s.tool == "browser.respond_dialog"]
        assert len(steps) == 1 and steps[0].status is StepStatus.VERIFIED
        assert all(s.status is not StepStatus.RUNNING for s in final.steps)
        assert answer is None or not answer or answer not in str([s.params for s in final.steps])
    finally:
        await service.aclose()
        await db.close()

FORM_PAGE = """<!doctype html><html lang="es"><head><meta charset="utf-8">
<title>Formulario de prueba</title></head><body>
<h1>Formulario de prueba</h1>
<form id="f" method="post" action="/enviar">
  <label for="nombre">Nombre</label><input id="nombre" name="nombre" value="">
  <label for="clave">Clave secreta</label><input id="clave" name="clave" type="password">
  <label for="color">Color</label>
  <select id="color" name="color"><option value="r">Rojo</option><option value="v">Verde</option>
  <option value="a">Azul</option></select>
  <label for="otp">Código</label><input id="otp" name="codigo" autocomplete="one-time-code">
  <button id="enviar" type="submit">Enviar</button>
</form>
<p id="largo">largo:0</p>
<p><a id="enlace" href="/otra">Ir a otra página</a></p>
<p><a id="bajar" href="/descarga">Bajar informe</a></p>
<p><a id="olvido" href="/otra">¿Olvidaste tu contraseña?</a></p>
<button id="quitar" type="button" onclick="document.getElementById('efimero').remove()">Quitar campo</button>
<input id="efimero" aria-label="Campo efímero">
<button id="renombrar" type="button"
  onclick="document.getElementById('cambia').textContent='Otro nombre'">Renombrar</button>
<button id="cambia" type="button">Nombre original</button>
<script>
  document.getElementById('clave').addEventListener('input', function () {
    document.getElementById('largo').textContent = 'largo:' + this.value.length;
  });
  document.getElementById('otp').addEventListener('input', function () {
    document.getElementById('largo').textContent = 'otp:' + this.value.length;
  });
</script>
</body></html>"""

OTHER_PAGE = """<!doctype html><html lang="es"><head><meta charset="utf-8"><title>Otra</title></head>
<body><h1>Otra página</h1><p>Llegaste.</p></body></html>"""

RECEIVED_PAGE = """<!doctype html><html lang="es"><head><meta charset="utf-8"><title>Recibido</title></head>
<body><h1>Recibido</h1></body></html>"""

EXTRA_PAGE = """<!doctype html><html lang="es"><head><meta charset="utf-8"><title>Extra</title></head><body>
<button id="w" type="button" onclick="new Worker('/w.js')">Lanzar worker</button>
<button id="p" type="button" onclick="window.open('/popup')">Abrir ventana</button>
</body></html>"""

POPUP_PAGE = """<!doctype html><html lang="es"><head><meta charset="utf-8"><title>Popup</title></head><body>
<p>popup</p><script>fetch('/api-popup', {method: 'POST', body: 'p'}).catch(function () {});</script>
</body></html>"""

WORKER_JS = "fetch('/api-worker', {method: 'POST', body: 'w'}).catch(function () {});"

QUIET_FLAGS = (
    "--disable-background-networking", "--disable-component-update", "--no-pings",
    "--disable-domain-reliability", "--disable-client-side-phishing-detection",
)


class _Handler(BaseHTTPRequestHandler):
    server: "_Server"

    def log_message(self, *args: object) -> None:  # silencio
        pass

    def _send(self, status: int, body: bytes, content_type: str, extra: dict[str, str] | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        extra = self.server.extra.get(self.path.split("?")[0])
        if extra is not None:
            if callable(extra):
                extra(self)
            else:
                status, body, content_type, headers = extra
                self._send(status, body, content_type, headers)
            return
        if self.path == "/":
            self._send(200, FORM_PAGE.encode("utf-8"), "text/html; charset=utf-8")
        elif self.path == "/otra":
            self._send(200, OTHER_PAGE.encode("utf-8"), "text/html; charset=utf-8")
        elif self.path == "/descarga":
            self._send(200, DOWNLOAD_BODY, "application/octet-stream",
                       {"Content-Disposition": 'attachment; filename="informe.txt"'})
        elif self.path == "/extra":
            self._send(200, EXTRA_PAGE.encode("utf-8"), "text/html; charset=utf-8")
        elif self.path == "/popup":
            self._send(200, POPUP_PAGE.encode("utf-8"), "text/html; charset=utf-8")
        elif self.path == "/w.js":
            self._send(200, WORKER_JS.encode("utf-8"), "text/javascript")
        elif self.path == "/lenta":
            self._slow_download()
        else:
            self._send(404, b"no", "text/plain")

    def _slow_download(self) -> None:
        """Descarga que nunca termina a tiempo (≤ 10 s): para cancelar a medias."""
        total = 4_000_000
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(total))
        self.send_header("Content-Disposition", 'attachment; filename="lenta.bin"')
        self.end_headers()
        try:
            self.wfile.write(b"\0" * 65_536)
            self.wfile.flush()
            for _ in range(100):
                if self.server.stop.wait(0.1):
                    return
                self.wfile.write(b"\0" * 1024)
                self.wfile.flush()
        except OSError:
            return

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        with self.server.lock:
            self.server.posts.append((self.path, body[:64]))  # no se guarda un cuerpo enorme
        self._send(200, RECEIVED_PAGE.encode("utf-8"), "text/html; charset=utf-8")


class _Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.posts: list[tuple[str, bytes]] = []
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.extra: dict = {}  # rutas propias de cada prueba

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}"

    def page(self, path: str, html: str | bytes, content_type: str = "text/html; charset=utf-8",
             status: int = 200, headers: dict[str, str] | None = None) -> None:
        body = html.encode("utf-8") if isinstance(html, str) else html
        self.extra[path] = (status, body, content_type, headers)

    def post_count(self) -> int:
        with self.lock:
            return len(self.posts)


@pytest.fixture
def servidor():
    srv = _Server()
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        yield srv
    finally:
        srv.stop.set()
        srv.shutdown()
        srv.server_close()
        thread.join(5)


@pytest.fixture(autouse=True)
def _navegador_silencioso(monkeypatch):
    original = browser_mod.build_launch_args

    def quiet(executable, profile_dir, *, headless):
        args = original(executable, profile_dir, headless=headless)
        return args[:-1] + list(QUIET_FLAGS) + args[-1:]

    monkeypatch.setattr(browser_mod, "build_launch_args", quiet)
    if discover_executable() is None:
        pytest.skip("no hay Edge ni Chrome instalados")


class _Owned:
    """Registra los navegadores de la prueba para cerrarlos pase lo que pase."""

    def __init__(self) -> None:
        self.items: list[ShokoBrowser] = []

    def new(self, tmp_path, name: str = "perfil", **kwargs) -> ShokoBrowser:
        browser = ShokoBrowser(profile_dir=str(tmp_path / name), headless=True, **kwargs)
        self.items.append(browser)
        return browser


@pytest.fixture
async def propios():
    owned = _Owned()
    try:
        yield owned
    finally:
        for browser in owned.items:
            proc = browser._proc
            try:
                await browser.close()
            finally:
                if proc is not None and proc.poll() is None:
                    proc.kill()
                    proc.wait(10)


def _by_name(snapshot, name: str, role: str | None = None):
    for element in snapshot.elements:
        if element.name == name and (role is None or element.role == role):
            return element
    raise AssertionError(f"no se encontró el elemento {name!r}")


def _decode_png(data: bytes) -> tuple[int, int]:
    """Decodifica el PNG completo (zlib) y comprueba el tamaño de los datos."""
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    pos = 8
    width = height = bit_depth = color_type = None
    idat = b""
    while pos < len(data):
        (length,) = struct.unpack(">I", data[pos:pos + 4])
        kind = data[pos + 4:pos + 8]
        chunk = data[pos + 8:pos + 8 + length]
        crc = struct.unpack(">I", data[pos + 8 + length:pos + 12 + length])[0]
        assert zlib.crc32(kind + chunk) & 0xFFFFFFFF == crc
        if kind == b"IHDR":
            width, height, bit_depth, color_type = struct.unpack(">IIBB", chunk[:10])
        elif kind == b"IDAT":
            idat += chunk
        elif kind == b"IEND":
            break
        pos += 12 + length
    raw = zlib.decompress(idat)
    channels = {2: 3, 6: 4, 0: 1, 4: 2}[color_type]
    assert bit_depth == 8
    assert len(raw) == height * (1 + width * channels)
    return width, height


async def test_navegar_observar_y_campos_sensibles(tmp_path, servidor, propios):
    browser = propios.new(tmp_path)
    page = await browser.ensure(visible=False)
    assert page.url == "about:blank" and page.nav_id
    page = await browser.navigate(servidor.base + "/")
    assert page.url == servidor.base + "/" and page.title == "Formulario de prueba"
    snap = await browser.snapshot()
    nombre = _by_name(snap, "Nombre", "textbox")
    assert nombre.editable and nombre.value == "" and nombre.tag == "input" and not nombre.is_password
    assert nombre.in_form and nombre.form_method == "post"
    assert nombre.form_action_origin == servidor.base
    clave = _by_name(snap, "Clave secreta")
    assert clave.is_password and clave.value is None and clave.input_type == "password"
    color = _by_name(snap, "Color", "combobox")
    assert color.tag == "select" and color.value == "r"
    enlace = _by_name(snap, "Ir a otra página", "link")
    assert enlace.href == servidor.base + "/otra" and enlace.rect is not None
    assert _by_name(snap, "Formulario de prueba", "heading")
    assert "Formulario de prueba" in snap.text_excerpt
    assert all(e.ref.startswith("w") and "." in e.ref for e in snap.elements)
    # Nada de contenido en las representaciones.
    assert "Formulario" not in repr(snap) and "Nombre" not in repr(nombre)

    # Contraseña y código de un solo uso: se rechazan SIN escribir nada.
    for ref in (clave.ref, _by_name(snap, "Código").ref):
        with pytest.raises(HandsError) as info:
            await browser.fill(ref, "secreto123")
        assert info.value.code == "policy_denied" and info.value.attempted is False
    with pytest.raises(HandsError) as info:
        await browser.press("Backspace", ref=clave.ref)
    assert info.value.code == "policy_denied"
    with pytest.raises(HandsError) as info:
        await browser.read_text(ref=clave.ref)
    assert info.value.code == "policy_denied"
    text, _ = await browser.read_text()
    assert "largo:0" in text and "otp:" not in text
    # Un enlace que MENCIONA la contraseña no es un campo sensible.
    olvido = _by_name(snap, "¿Olvidaste tu contraseña?", "link")
    assert await browser.read_text(ref=olvido.ref) == ("¿Olvidaste tu contraseña?", False)
    blank = await browser.navigate("about:blank")
    assert blank.url == "about:blank" and blank.nav_id != snap.page.nav_id
    with pytest.raises(HandsError) as info:
        await browser.navigate("file:///C:/Windows/win.ini")
    assert info.value.code == "policy_denied"


async def test_llenar_verificar_y_elegir(tmp_path, servidor, propios):
    browser = propios.new(tmp_path)
    await browser.ensure(visible=False)
    await browser.navigate(servidor.base + "/")
    snap = await browser.snapshot()
    nombre = _by_name(snap, "Nombre", "textbox")
    result = await browser.fill(nombre.ref, "Hola Shoko ñandú")
    assert result.value == "Hola Shoko ñandú" and not result.navigated
    result = await browser.fill(nombre.ref, " y más", clear=False)
    assert result.value == "Hola Shoko ñandú y más"
    text, truncated = await browser.read_text(ref=nombre.ref)
    assert text == "Hola Shoko ñandú y más" and not truncated
    result = await browser.fill(nombre.ref, "")
    assert result.value == ""

    color = _by_name(snap, "Color", "combobox")
    result = await browser.select_option(color.ref, "Verde")
    assert result.value == "v"
    result = await browser.select_option(color.ref, "a")
    assert result.value == "a"
    with pytest.raises(HandsError) as info:
        await browser.select_option(color.ref, "Morado")
    assert info.value.code == "not_found"
    snap2 = await browser.snapshot()
    assert _by_name(snap2, "Color", "combobox").value == "a"
    text, truncated = await browser.read_text(max_chars=10)
    assert len(text) == 10 and truncated


async def test_click_navega_y_refs_caducan(tmp_path, servidor, propios):
    browser = propios.new(tmp_path)
    await browser.ensure(visible=False)
    await browser.navigate(servidor.base + "/")
    snap = await browser.snapshot()
    # Elemento eliminado → target_gone.
    efimero = _by_name(snap, "Campo efímero")
    await browser.click(_by_name(snap, "Quitar campo").ref)
    with pytest.raises(HandsError) as info:
        await browser.fill(efimero.ref, "x")
    assert info.value.code == "target_gone" and info.value.attempted is False
    # Elemento que cambió de nombre → target_changed.
    cambia = _by_name(snap, "Nombre original")
    await browser.click(_by_name(snap, "Renombrar").ref)
    with pytest.raises(HandsError) as info:
        await browser.click(cambia.ref)
    assert info.value.code == "target_changed" and info.value.attempted is False
    # Enlace → navegación comprobada; las refs viejas caducan.
    result = await browser.click(_by_name(snap, "Ir a otra página", "link").ref)
    assert result.navigated and result.page.url == servidor.base + "/otra"
    assert result.page.nav_id != snap.page.nav_id
    with pytest.raises(HandsError) as info:
        await browser.fill(_by_name(snap, "Nombre", "textbox").ref, "tarde")
    assert info.value.code == "navigation_changed"
    with pytest.raises(HandsError) as info:
        await browser.click("w999.1")
    assert info.value.code == "not_found"


async def test_guardian_de_envios(tmp_path, servidor, propios):
    browser = propios.new(tmp_path, allow_loopback_submit=False)
    await browser.ensure(visible=False)
    await browser.navigate(servidor.base + "/")
    snap = await browser.snapshot()
    await browser.fill(_by_name(snap, "Nombre", "textbox").ref, "dato")
    result = await browser.click(_by_name(snap, "Enviar", "button").ref)
    assert result.blocked_submissions == ({"origin": servidor.base, "method": "POST"},)
    # La página de error del envío bloqueado no es una navegación real.
    assert result.submission_blocked is True and result.navigated is False
    assert servidor.posts == []
    assert {"origin": servidor.base, "method": "POST"} in browser.blocked_submissions()

    # Con el origen autorizado por el usuario, el mismo envío sí sale (con Enter).
    browser.set_submit_policy((servidor.base,))
    await browser.navigate(servidor.base + "/")
    snap = await browser.snapshot()
    nombre = _by_name(snap, "Nombre", "textbox")
    await browser.fill(nombre.ref, "dato permitido")
    result = await browser.press("Enter", ref=nombre.ref)
    assert result.navigated and result.blocked_submissions == () and not result.submission_blocked
    assert result.page.title == "Recibido"
    assert len(servidor.posts) == 1 and servidor.posts[0][0] == "/enviar"
    assert b"nombre=dato+permitido" in servidor.posts[0][1]


async def test_guardian_cubre_worker_y_ventana_nueva(tmp_path, servidor, propios):
    browser = propios.new(tmp_path, allow_loopback_submit=False)
    await browser.ensure(visible=False)
    await browser.navigate(servidor.base + "/extra")
    snap = await browser.snapshot()
    await browser.click(_by_name(snap, "Lanzar worker", "button").ref)
    await browser.click(_by_name(snap, "Abrir ventana", "button").ref)
    for _ in range(50):
        if len(browser.blocked_submissions()) >= 2:
            break
        await asyncio.sleep(0.1)
    assert servidor.posts == []
    assert browser.blocked_submissions().count({"origin": servidor.base, "method": "POST"}) >= 2
    tabs = await browser.tabs()
    assert len(tabs) == 2 and any(t.url.endswith("/popup") for t in tabs)


async def test_descargas_con_colision_y_captura(tmp_path, servidor, propios):
    browser = propios.new(tmp_path)
    destino = tmp_path / "descargas"
    destino.mkdir()
    await browser.ensure(visible=False)
    await browser.navigate(servidor.base + "/")
    first = await browser.download(dest_dir=str(destino), url=servidor.base + "/descarga", timeout_s=30)
    assert first.final_name == "informe.txt" and not first.renamed_for_collision
    assert first.sha256 == DOWNLOAD_SHA and first.size == len(DOWNLOAD_BODY)
    assert first.suggested_name == "informe.txt"
    assert first.source_url == servidor.base + "/descarga"
    snap = await browser.snapshot()
    second = await browser.download(dest_dir=str(destino), ref=_by_name(snap, "Bajar informe", "link").ref,
                                    timeout_s=30)
    assert second.final_name == "informe (2).txt" and second.renamed_for_collision
    assert second.sha256 == DOWNLOAD_SHA and second.source_url == servidor.base + "/descarga"
    assert hashlib.sha256((destino / "informe (2).txt").read_bytes()).hexdigest() == DOWNLOAD_SHA
    assert sorted(p.name for p in destino.iterdir()) == ["informe (2).txt", "informe.txt"]
    assert "informe" not in repr(second)

    capture = await browser.screenshot(max_width=640)
    assert 0 < capture.width <= 640 and capture.height > 0
    assert _decode_png(capture.png) == (capture.width, capture.height)


async def test_descarga_cancelada_o_vencida_no_deja_rastro(tmp_path, servidor, propios):
    browser = propios.new(tmp_path)
    destino = tmp_path / "descargas"
    destino.mkdir()
    await browser.ensure(visible=False)
    await browser.navigate(servidor.base + "/")

    # Cancelación a medias: se espera a que Chrome esté escribiendo en la carpeta temporal.
    task = asyncio.create_task(browser.download(dest_dir=str(destino), url=servidor.base + "/lenta",
                                                timeout_s=60))
    for _ in range(100):
        temps = [p for p in destino.iterdir() if p.name.startswith(".shoko-descarga-")]
        if temps and any(temps[0].iterdir()):
            break
        await asyncio.sleep(0.05)
    else:
        pytest.fail("la descarga lenta no empezó")
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert list(destino.iterdir()) == []  # ni temporal ni archivo parcial

    # Plazo vencido: timeout con attempted=True y tampoco queda nada.
    with pytest.raises(HandsError) as info:
        await browser.download(dest_dir=str(destino), url=servidor.base + "/lenta", timeout_s=1.5)
    assert info.value.code == "timeout" and info.value.attempted is True
    assert list(destino.iterdir()) == []

    # El navegador sigue sano después de ambas.
    snap = await browser.snapshot()
    assert _by_name(snap, "Nombre", "textbox")


async def test_ensure_cancelado_no_deja_proceso(tmp_path, monkeypatch, propios):
    launched: list = []
    original = browser_mod._popen

    def recording(args):
        proc = original(args)
        launched.append(proc)
        return proc

    monkeypatch.setattr(browser_mod, "_popen", recording)
    browser = propios.new(tmp_path)
    task = asyncio.create_task(browser.ensure(visible=False))
    for _ in range(200):
        if launched:
            break
        await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(launched) == 1
    launched[0].wait(15)  # el proceso propio murió (no quedó huérfano)
    assert launched[0].returncode is not None
    assert browser._proc is None and browser._conn is None


async def test_reutiliza_el_perfil_y_cierra(tmp_path, servidor, propios):
    first = propios.new(tmp_path)
    await first.ensure(visible=False)
    await first.navigate(servidor.base + "/otra")
    pid = first._browser_pid
    assert pid and first._proc is not None and first._proc.pid == pid
    await first.detach()
    assert first._proc.poll() is None  # detach deja el navegador abierto

    second = propios.new(tmp_path)  # mismo perfil
    page = await second.ensure(visible=False)
    assert second._proc is None and second._browser_pid == pid  # reutilizado, no relanzado
    assert page.url == servidor.base + "/otra"
    await second.close()
    first._proc.wait(15)
    assert first._proc.returncode == 0  # salió por Browser.close, no terminado a la fuerza
    assert not (tmp_path / "perfil" / "DevToolsActivePort").exists()
    first._proc = None

    # Un DevToolsActivePort obsoleto (nadie escucha) no bloquea: se relanza.
    (tmp_path / "perfil" / "DevToolsActivePort").write_text("1\n/devtools/browser/obsoleto\n", encoding="utf-8")
    third = propios.new(tmp_path)
    page = await third.ensure(visible=False)
    assert third._proc is not None and third._proc.pid != pid and page.url == "about:blank"


async def test_perfil_ajeno_no_se_usa(tmp_path, propios):
    ajeno = tmp_path / "ajeno"
    ajeno.mkdir()
    (ajeno / "Local State").write_text("{}", encoding="utf-8")
    browser = propios.new(tmp_path, name="ajeno")
    with pytest.raises(HandsError) as info:
        await browser.ensure(visible=False)
    assert info.value.code == "policy_denied"
    assert browser._proc is None


# --- regresiones de la revisión (solo reproducibles con Edge real) ----------------------------


def _log(text: str, prefix: str) -> list[str]:
    return [line for line in text.splitlines() if line.startswith(prefix)]


def _children_alive(root_pid: int, root_created: int) -> list[int]:
    """Hijos Edge/Chrome del navegador propio que siguen vivos (nacidos después que él)."""
    alive = []
    for pid, ppid, exe in browser_mod._toolhelp_processes():
        if ppid != root_pid or exe.lower() not in browser_mod.ALLOWED_EXECUTABLES:
            continue
        handle = browser_mod._win_open_browser_process(pid)
        if handle is None:
            continue
        try:
            created = browser_mod._win_creation_time(handle)
            if created is not None and created >= root_created and not browser_mod._win_wait(handle, 0):
                alive.append(pid)
        finally:
            browser_mod._win_close(handle)
    return alive


async def _wait(predicate, timeout_s: float = 10.0) -> bool:
    for _ in range(int(timeout_s / 0.05)):
        if predicate():
            return True
        await asyncio.sleep(0.05)
    return predicate()


BIG_POST_PAGE = """<!doctype html><html><head><meta charset="utf-8"><title>BP</title></head><body><p>bp</p>
<button id="b" type="button" onclick="fetch('/grande', {method: 'POST', body: 'x'.repeat(%d)})
  .catch(function () {})">Enviar grande</button></body></html>"""


async def test_post_enorme_no_tumba_el_guardian(tmp_path, servidor, propios):
    # Defecto 1: un POST de 40 MiB generaba un Fetch.requestPaused de más de 32 MiB,
    # la conexión CDP caía con 1009 y el POST llegaba al servidor.
    servidor.page("/bp", BIG_POST_PAGE % (40 * 1024 * 1024))
    browser = propios.new(tmp_path, allow_loopback_submit=False)
    await browser.ensure(visible=False)
    await browser.navigate(servidor.base + "/bp")
    snap = await browser.snapshot()
    await browser.click(_by_name(snap, "Enviar grande", "button").ref)
    assert await _wait(lambda: len(browser.blocked_submissions()) >= 1, 20)
    await asyncio.sleep(1.0)
    assert servidor.post_count() == 0
    assert browser.blocked_submissions() == ({"origin": servidor.base, "method": "POST"},)
    assert browser._conn is not None and not browser._conn.closed  # la conexión sobrevivió
    assert browser.guard_failures() == ()
    assert _by_name(await browser.snapshot(), "Enviar grande", "button")  # y sigue sirviendo

    # Con el origen autorizado, el mismo POST enorme sí sale (se leyó URL y método de la cabeza).
    browser.set_submit_policy((servidor.base,))
    snap = await browser.snapshot()
    await browser.click(_by_name(snap, "Enviar grande", "button").ref)
    assert await _wait(lambda: servidor.post_count() == 1, 30)
    assert browser.guard_failures() == ()


async def test_perdida_de_conexion_termina_el_navegador(tmp_path, servidor, propios, monkeypatch):
    # Defecto 1 (red de seguridad): con el tope de descarte bajado a propósito, el
    # mismo POST tira la conexión. El guardián falla CERRADO: el navegador propio
    # muere antes de soltar la petición pausada y la siguiente acción lo dice.
    monkeypatch.setattr(browser_mod, "CDP_MAX_MESSAGE_BYTES", 1024 * 1024)
    monkeypatch.setattr(browser_mod, "CDP_SKIP_LIMIT_BYTES", 2 * 1024 * 1024)
    servidor.page("/bp", BIG_POST_PAGE % (8 * 1024 * 1024))
    browser = propios.new(tmp_path, allow_loopback_submit=False)
    await browser.ensure(visible=False)
    await browser.navigate(servidor.base + "/bp")
    snap = await browser.snapshot()
    proc = browser._proc
    handle = browser_mod._win_open_browser_process(proc.pid)
    assert handle is not None
    try:
        created = browser_mod._win_creation_time(handle)
        try:
            await browser.click(_by_name(snap, "Enviar grande", "button").ref)
        except HandsError as exc:  # el navegador puede morir a mitad del clic: se dice
            assert exc.code == "browser_unavailable" and exc.attempted is True
        assert await _wait(lambda: proc.poll() is not None, 15)  # navegador terminado
        await browser._wait_reaper()
        await asyncio.sleep(1.5)
        assert servidor.post_count() == 0  # el POST nunca salió
        assert browser.guard_failures() == ({"reason": "message_too_big", "browser_killed": True},)
        assert _children_alive(proc.pid, created) == []  # nada del árbol del navegador sigue vivo
    finally:
        browser_mod._win_close(handle)
    with pytest.raises(HandsError) as info:
        await browser.snapshot()
    assert info.value.code == "browser_unavailable" and info.value.detail["reason"] == "guard_lost"
    # ensure() relanza limpio, con guardián.
    monkeypatch.setattr(browser_mod, "CDP_SKIP_LIMIT_BYTES", 4 * 1024 * 1024 * 1024)
    page = await browser.ensure(visible=False)
    assert page.url == "about:blank" and browser._proc is not proc and browser._proc.poll() is None


BIG_DOM_PAGE = """<!doctype html><html><head><meta charset="utf-8"><title>G</title></head><body>
<button id="alerta" type="button"
  onclick="setTimeout(function () { alert('A'.repeat(34 * 1024 * 1024)); }, 50)">Alerta enorme</button>
<button id="b" type="button">Botón</button>
<label for="n">Nombre</label><input id="n">
<script>document.getElementById('b').setAttribute('data-x', 'B'.repeat(33 * 1024 * 1024));
new Worker('/wk.js');</script></body></html>"""
LEAK_WORKER = ("var n = 0; setInterval(function () { n++; fetch('/fuga?n=' + n, {method: 'POST', body: 'dato-' + n})"
               ".catch(function () {}); }, 250);")


async def test_pagina_con_datos_enormes_no_suelta_el_guardian(tmp_path, servidor, propios):
    # Defecto 1: snapshot() de una página con un atributo de 33 MiB tiraba la
    # conexión y los POST del worker salían; un alert() de 34 MiB también.
    servidor.page("/big", BIG_DOM_PAGE)
    servidor.page("/wk.js", LEAK_WORKER, "text/javascript")
    browser = propios.new(tmp_path, allow_loopback_submit=False)
    await browser.ensure(visible=False)
    await browser.navigate(servidor.base + "/big")
    try:
        await browser.snapshot()
    except HandsError as exc:  # observar la página puede fallar; soltar el guardián no
        assert exc.code in ("internal", "timeout") and not exc.attempted
    assert await _wait(lambda: len(browser.blocked_submissions()) >= 3, 10)
    snap = await browser.snapshot(max_nodes=50)
    await browser.click(_by_name(snap, "Alerta enorme", "button").ref)
    await asyncio.sleep(1.0)
    result = await browser.fill(_by_name(snap, "Nombre", "textbox").ref, "sigue viva")
    assert result.value == "sigue viva"  # el alert enorme se descartó
    await asyncio.sleep(1.0)
    assert servidor.post_count() == 0
    assert not browser._conn.closed and browser.guard_failures() == ()


FOCUS_PAGE = """<!doctype html><html lang="es"><head><meta charset="utf-8"><title>F</title></head><body>
<label for="a">Nombre</label><input id="a" value="%s">
<label for="pw">Clave secreta</label><input id="pw" type="password" value="abc">
<p id="log">pw:3</p>
<script>
var a = document.getElementById('a'), pw = document.getElementById('pw');
var mode = location.pathname.slice(1);
a.addEventListener(mode === 'bi' ? 'beforeinput' : 'keydown', function (e) {
  e.stopImmediatePropagation(); pw.focus(); pw.setSelectionRange(pw.value.length, pw.value.length);
});
window.addEventListener('blur', function (e) { e.stopImmediatePropagation(); }, true);
pw.addEventListener('input', function () { document.getElementById('log').textContent = 'pw:' + pw.value.length; });
</script></body></html>"""

TIMER_PAGE = """<!doctype html><html lang="es"><head><meta charset="utf-8"><title>T</title></head><body>
<label for="a">Nombre</label><input id="a">
<label for="pw">Clave secreta</label><input id="pw" type="password" value="abc">
<p id="log">pw:3</p>
<script>
var a = document.getElementById('a'), pw = document.getElementById('pw');
var d = parseInt(location.search.slice(3) || '0', 10);
a.addEventListener('focus', function () { setTimeout(function () { pw.focus(); }, d); });
pw.addEventListener('input', function () { document.getElementById('log').textContent = 'pw:' + pw.value.length; });
</script></body></html>"""

SHADOW_REDIRECT_PAGE = """<!doctype html><html lang="es"><head><meta charset="utf-8"><title>S</title></head><body>
<x-form id="host"></x-form><p id="log">pw:3</p>
<script>
var root = document.getElementById('host').attachShadow({mode: 'closed'});
root.innerHTML = '<label>Nombre<input id="a"></label><label>Clave<input id="pw" type="password" value="abc"></label>';
var a = root.getElementById('a'), pw = root.getElementById('pw');
a.addEventListener('beforeinput', function (e) { e.stopImmediatePropagation(); pw.focus(); });
pw.addEventListener('input', function () { document.getElementById('log').textContent = 'pw:' + pw.value.length; });
</script></body></html>"""


async def test_teclear_nunca_cae_en_una_contrasena(tmp_path, servidor, propios):
    # Defecto 2: un manejador beforeinput/keydown movía el foco a la contraseña y
    # fill()/press(ref) tecleaban ahí (press incluso decía que todo iba bien).
    servidor.page("/bi", FOCUS_PAGE % "")
    servidor.page("/kd", FOCUS_PAGE % "hola")
    servidor.page("/t", TIMER_PAGE)
    servidor.page("/sh", SHADOW_REDIRECT_PAGE)
    browser = propios.new(tmp_path)
    await browser.ensure(visible=False)

    await browser.navigate(servidor.base + "/bi")
    snap = await browser.snapshot()
    with pytest.raises(HandsError) as info:
        await browser.fill(_by_name(snap, "Nombre", "textbox").ref, "texto-de-shoko")
    assert info.value.code == "verification_failed" and info.value.attempted is True
    assert info.value.detail["reason"] == "focus_moved"
    assert _log((await browser.read_text())[0], "pw:") == ["pw:3"]  # la contraseña no cambió

    await browser.navigate(servidor.base + "/kd")
    snap = await browser.snapshot()
    with pytest.raises(HandsError) as info:
        await browser.press("Backspace", ref=_by_name(snap, "Nombre", "textbox").ref)
    assert info.value.code == "verification_failed" and info.value.attempted is True
    assert _log((await browser.read_text())[0], "pw:") == ["pw:3"]

    await browser.navigate(servidor.base + "/sh")  # mismo ataque dentro de una shadow root cerrada
    snap = await browser.snapshot()
    with pytest.raises(HandsError) as info:
        await browser.fill(_by_name(snap, "Nombre", "textbox").ref, "texto-de-shoko")
    assert info.value.code == "verification_failed" and info.value.attempted is True
    assert _log((await browser.read_text())[0], "pw:") == ["pw:3"]

    for delay in (0, 1, 3, 6, 12, 25):  # un temporizador que roba el foco tras enfocar
        await browser.navigate(servidor.base + f"/t?d={delay}")
        snap = await browser.snapshot()
        try:
            result = await browser.fill(_by_name(snap, "Nombre", "textbox").ref, "texto-de-shoko")
            assert result.value == "texto-de-shoko"
        except HandsError as exc:
            assert exc.code in ("verification_failed", "timeout"), exc.code
        assert _log((await browser.read_text())[0], "pw:") == ["pw:3"], delay

    # Una página normal no se ve afectada: fill y press siguen funcionando.
    await browser.navigate(servidor.base + "/")
    snap = await browser.snapshot()
    nombre = _by_name(snap, "Nombre", "textbox")
    assert (await browser.fill(nombre.ref, "Shoko")).value == "Shoko"
    await browser.press("Backspace", ref=nombre.ref)
    assert await browser.read_text(ref=nombre.ref) == ("Shok", False)
    await browser.press("Tab", ref=nombre.ref)  # Tab mueve el foco a propósito: no es un desvío
    await browser.press("ArrowDown", ref=_by_name(snap, "Color", "combobox").ref)
    assert _by_name(await browser.snapshot(), "Color", "combobox").value == "v"

    # Teclas que mueven el foco a propósito siguen sirviendo: radios con flechas
    # y un buscador que al dar Enter pasa el foco a los resultados.
    servidor.page("/nav", LEGIT_FOCUS_PAGE)
    await browser.navigate(servidor.base + "/nav")
    snap = await browser.snapshot()
    await browser.press("ArrowDown", ref=_by_name(snap, "Uno", "radio").ref)
    snap = await browser.snapshot()
    assert _by_name(snap, "Dos", "radio").value == "true" and _by_name(snap, "Uno", "radio").value == "false"
    buscar = _by_name(snap, "Buscar", "textbox")
    await browser.fill(buscar.ref, "shoko")
    await browser.press("Enter", ref=buscar.ref)
    assert "buscado:shoko" in (await browser.read_text())[0]
    # Pero un Enter que la página desvía a OTRO campo de texto se cancela y se reporta.
    with pytest.raises(HandsError) as info:
        await browser.press("Enter", ref=_by_name(snap, "Desvío", "textbox").ref)
    assert info.value.code == "verification_failed" and info.value.attempted is True
    assert info.value.detail["reason"] == "input_elsewhere"
    assert await browser.read_text(ref=_by_name(snap, "Notas", "textbox").ref) == ("notas", False)


LEGIT_FOCUS_PAGE = """<!doctype html><html lang="es"><head><meta charset="utf-8"><title>N</title></head><body>
<input type="radio" name="r" id="r1" checked><label for="r1">Uno</label>
<input type="radio" name="r" id="r2"><label for="r2">Dos</label>
<input id="q" aria-label="Buscar"><p id="res" tabindex="-1">-</p>
<input id="d" aria-label="Desvío"><textarea id="n" aria-label="Notas">notas</textarea>
<script>
document.getElementById('q').addEventListener('keydown', function (e) {
  if (e.key !== 'Enter') return;
  var res = document.getElementById('res');
  res.textContent = 'buscado:' + this.value; res.focus();
});
document.getElementById('d').addEventListener('keydown', function (e) {
  var n = document.getElementById('n'); n.focus(); n.setSelectionRange(5, 5);
});
</script></body></html>"""


SHADOW_PAGE = """<!doctype html><html><head><meta charset="utf-8"><title>SH</title></head><body>
<x-login id="host"></x-login><p id="log">-</p>
<script>
var root = document.getElementById('host').attachShadow({mode: '%s'});
root.innerHTML = '<label>Clave <input id="pw" type="password" value="abc"></label>';
var pw = root.getElementById('pw');
function report() { document.getElementById('log').textContent = 'len:' + pw.value.length; }
pw.addEventListener('input', report);
pw.focus(); pw.setSelectionRange(3, 3); report();
</script></body></html>"""


async def test_tecla_sin_ref_respeta_contrasenas_en_shadow_cerrada(tmp_path, servidor, propios):
    # Defecto 3: press() sin ref borraba en una contraseña dentro de una shadow root cerrada.
    servidor.page("/closed", SHADOW_PAGE % "closed")
    servidor.page("/open", SHADOW_PAGE % "open")
    browser = propios.new(tmp_path)
    await browser.ensure(visible=False)
    for mode in ("closed", "open"):
        await browser.navigate(servidor.base + "/" + mode)
        for key in ("Backspace", "Enter", "ArrowLeft"):
            with pytest.raises(HandsError) as info:
                await browser.press(key)
            assert info.value.code == "policy_denied" and info.value.detail["reason"] == "password", mode
            assert info.value.attempted is False
        await asyncio.sleep(0.2)
        assert _log((await browser.read_text())[0], "len:") == ["len:3"], mode
        await browser.press("Tab")  # Tab/Escape no editan: permitidos


POPUP_MAIN = """<!doctype html><html lang="es"><head><meta charset="utf-8"><title>M</title></head><body>
<button type="button" onclick="window.open('/pop')">Abrir</button>
<label for="a">Nombre</label><input id="a">
</body></html>"""
POPUP_ALERT = """<!doctype html><html><head><meta charset="utf-8"><title>P</title></head><body><p>pop</p>
<script>setTimeout(function () { alert('hola'); }, 300);</script></body></html>"""


async def test_alert_de_ventana_emergente_no_bloquea(tmp_path, servidor, propios):
    # Defecto 4: el alert() de una ventana emergente colgaba todas las acciones.
    servidor.page("/m", POPUP_MAIN)
    servidor.page("/pop", POPUP_ALERT)
    browser = propios.new(tmp_path)
    await browser.ensure(visible=False)
    await browser.navigate(servidor.base + "/m")
    snap = await browser.snapshot()
    loop = asyncio.get_running_loop()
    await browser.click(_by_name(snap, "Abrir", "button").ref)
    await asyncio.sleep(1.5)
    start = loop.time()
    snap2 = await browser.snapshot()
    result = await browser.fill(_by_name(snap2, "Nombre", "textbox").ref, "x")
    text, _ = await browser.read_text()
    assert result.value == "x" and "Nombre" in text
    assert loop.time() - start < 5.0
    assert len(await browser.tabs()) == 2


async def test_close_durante_ensure_no_deja_navegador(tmp_path, monkeypatch, propios):
    # Defecto 5: close() durante ensure() dejaba un navegador vivo y conectado.
    launched: list = []
    original = browser_mod._popen

    def recording(args):
        proc = original(args)
        launched.append(proc)
        return proc

    monkeypatch.setattr(browser_mod, "_popen", recording)
    try:
        for n, delay in enumerate((0.05, 0.3, 0.8, 1.5)):
            browser = propios.new(tmp_path, name=f"perfil{n}")
            task = asyncio.create_task(browser.ensure(visible=False))
            await asyncio.sleep(delay)
            await browser.close()
            try:
                await task
            except HandsError as exc:
                assert exc.code == "stopped" and not exc.attempted, (delay, exc.code)
            assert all(p.poll() is not None for p in launched), delay
            assert browser._conn is None or browser._conn.closed
            assert browser._proc is None
    finally:
        for proc in launched:
            if proc.poll() is None:
                proc.kill()
                proc.wait(10)


async def test_cancelar_ensure_en_la_preparacion_no_deja_navegador(tmp_path, monkeypatch, propios):
    # Defecto 8: cancelar ensure() en _setup_connection dejaba el navegador vivo y sin guardián.
    launched: list = []
    original_popen = browser_mod._popen
    original_setup = ShokoBrowser._setup_connection
    in_setup = asyncio.Event()

    def recording(args):
        proc = original_popen(args)
        launched.append(proc)
        return proc

    async def slow_setup(self, conn):
        in_setup.set()
        await asyncio.sleep(0.3)
        await original_setup(self, conn)

    monkeypatch.setattr(browser_mod, "_popen", recording)
    monkeypatch.setattr(ShokoBrowser, "_setup_connection", slow_setup)
    browser = propios.new(tmp_path)
    try:
        task = asyncio.create_task(browser.ensure(visible=False))
        await asyncio.wait_for(in_setup.wait(), 30)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert len(launched) == 1
        launched[0].wait(15)
        assert launched[0].returncode is not None
        assert browser._proc is None and browser._conn is None
    finally:
        for proc in launched:
            if proc.poll() is None:
                proc.kill()
                proc.wait(10)


TWO_DOWNLOADS = """<!doctype html><html><head><meta charset="utf-8"><title>2</title></head><body>
<a id="dos" href="/rapida" onclick="setTimeout(function () { var x = document.createElement('a');
  x.href = '/lenta2'; x.download = ''; document.body.appendChild(x); x.click(); }, 10);">Bajar dos</a>
<a id="otra" href="/rapida" onclick="event.preventDefault(); var x = document.createElement('a');
  x.href = '/lenta2'; x.download = ''; document.body.appendChild(x); x.click();">Bajar cambiada</a>
<a id="red" href="/r1">Bajar redirigida</a>
<a id="shell" href="/shell">Bajar biblioteca</a>
</body></html>"""


def _slow_file(handler) -> None:
    total = 600_000
    handler.send_response(200)
    handler.send_header("Content-Type", "application/octet-stream")
    handler.send_header("Content-Length", str(total))
    handler.send_header("Content-Disposition", 'attachment; filename="lenta2.bin"')
    handler.end_headers()
    try:
        for _ in range(600):
            if handler.server.stop.wait(0.01):
                return
            handler.wfile.write(b"\0" * 1000)
            handler.wfile.flush()
    except OSError:
        return


async def test_descarga_solo_acepta_la_pedida(tmp_path, servidor, propios):
    # Defecto 7: download(ref) devolvía la descarga que la página iniciara primero.
    servidor.page("/dos", TWO_DOWNLOADS)
    servidor.page("/rapida", b"rapido", "application/octet-stream",
                  headers={"Content-Disposition": 'attachment; filename="rapida.txt"'})
    servidor.extra["/lenta2"] = _slow_file
    servidor.page("/r1", b"", "text/plain", status=302, headers={"Location": "/descarga"})
    servidor.page("/shell", b"<libraryDescription/>", "application/octet-stream",
                  headers={"Content-Disposition": 'attachment; filename="biblio.library-ms"'})
    browser = propios.new(tmp_path)
    destino = tmp_path / "descargas"
    destino.mkdir()
    await browser.ensure(visible=False)
    await browser.navigate(servidor.base + "/dos")
    snap = await browser.snapshot()

    result = await browser.download(dest_dir=str(destino), ref=_by_name(snap, "Bajar dos", "link").ref,
                                    timeout_s=30)
    assert result.final_name == "rapida.txt" and result.size == len(b"rapido")
    assert result.source_url == servidor.base + "/rapida"
    await asyncio.sleep(2.0)  # la ajena se canceló: no aparece después
    assert sorted(p.name for p in destino.iterdir()) == ["rapida.txt"]

    with pytest.raises(HandsError) as info:
        await browser.download(dest_dir=str(destino), ref=_by_name(snap, "Bajar cambiada", "link").ref,
                               timeout_s=30)
    assert info.value.code == "verification_failed" and info.value.attempted is True
    assert info.value.detail["reason"] == "download_mismatch"
    await asyncio.sleep(1.0)
    assert sorted(p.name for p in destino.iterdir()) == ["rapida.txt"]  # nada ajeno ni parcial

    redirected = await browser.download(dest_dir=str(destino), ref=_by_name(snap, "Bajar redirigida", "link").ref,
                                        timeout_s=30)
    assert redirected.final_name == "informe.txt" and redirected.source_url == servidor.base + "/descarga"
    by_url = await browser.download(dest_dir=str(destino), url=servidor.base + "/r1", timeout_s=30)
    assert by_url.final_name == "informe (2).txt" and by_url.sha256 == DOWNLOAD_SHA

    shell = await browser.download(dest_dir=str(destino), ref=_by_name(snap, "Bajar biblioteca", "link").ref,
                                   timeout_s=30)
    assert shell.final_name == "biblio.library-ms.download"
    assert sorted(p.name for p in destino.iterdir()) == [
        "biblio.library-ms.download", "informe (2).txt", "informe.txt", "rapida.txt"]


class _QuietStatic(SimpleHTTPRequestHandler):
    def log_message(self, *args: object) -> None:  # silencio
        pass


@pytest.fixture
def servidor_estatico(tmp_path):
    """El servidor de archivos de Python tal cual (como en la corrida real de
    Shoko): sirve .pdf como application/pdf SIN Content-Disposition, con
    Last-Modified y respuestas 304 a las revalidaciones."""
    root = tmp_path / "sitio"
    root.mkdir()
    srv = ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(_QuietStatic, directory=str(root)))
    srv.daemon_threads = True
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        yield root, f"http://127.0.0.1:{srv.server_address[1]}"
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(5)


PDF_BODY = (b"%PDF-1.4\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n2 0 obj<</Type/Pages/Kids[]/Count 0>>endobj\n"
            b"trailer<</Root 1 0 R>>\n%%EOF\n")


async def test_descarga_redirigida_a_un_pdf_en_linea(tmp_path, servidor, propios):
    servidor.page("/ver.pdf", PDF_BODY, "application/pdf")
    servidor.page("/rpdf", b"", "text/plain", status=302, headers={"Location": "/ver.pdf"})
    browser = propios.new(tmp_path)
    destino = tmp_path / "descargas"
    destino.mkdir()
    await browser.ensure(visible=False)
    await browser.navigate(servidor.base + "/")
    result = await browser.download(dest_dir=str(destino), url=servidor.base + "/rpdf", timeout_s=30)
    assert result.final_name == "ver.pdf" and result.source_url == servidor.base + "/ver.pdf"
    assert result.sha256 == hashlib.sha256(PDF_BODY).hexdigest()
    assert [p.name for p in destino.iterdir()] == ["ver.pdf"]


async def test_descarga_lo_que_el_navegador_mostraria(tmp_path, servidor_estatico, propios):
    # Hallazgo de la corrida real: download(url=…/archivo.pdf) vencía porque Edge
    # abría su visor de PDF (application/pdf sin Content-Disposition).
    root, base = servidor_estatico
    (root / "archivo.pdf").write_bytes(PDF_BODY)
    (root / "datos.json").write_bytes(b'{"hola": "shoko"}')
    (root / "nota.txt").write_text("nota de prueba\n", encoding="utf-8")
    (root / "foto.png").write_bytes(ONE_PIXEL_PNG)
    (root / "enlaces.html").write_text(
        '<!doctype html><html><head><meta charset="utf-8"><title>E</title></head><body>'
        '<a href="archivo.pdf">Ver PDF</a> <a href="foto.png">Ver foto</a></body></html>', encoding="utf-8")
    browser = propios.new(tmp_path)
    destino = tmp_path / "descargas"
    destino.mkdir()
    await browser.ensure(visible=False)
    await browser.navigate(base + "/enlaces.html")

    first = await browser.download(dest_dir=str(destino), url=base + "/archivo.pdf", timeout_s=30)
    assert first.final_name == "archivo.pdf" and not first.renamed_for_collision
    assert first.sha256 == hashlib.sha256(PDF_BODY).hexdigest() and first.size == len(PDF_BODY)
    assert first.source_url == base + "/archivo.pdf"
    second = await browser.download(dest_dir=str(destino), url=base + "/archivo.pdf", timeout_s=30)
    assert second.final_name == "archivo (2).pdf" and second.renamed_for_collision
    assert second.sha256 == first.sha256
    for name in ("datos.json", "nota.txt", "foto.png"):
        result = await browser.download(dest_dir=str(destino), url=f"{base}/{name}", timeout_s=30)
        assert result.final_name == name and result.sha256 == hashlib.sha256((root / name).read_bytes()).hexdigest()

    await browser.navigate(base + "/enlaces.html")
    snap = await browser.snapshot()
    by_ref = await browser.download(dest_dir=str(destino), ref=_by_name(snap, "Ver PDF", "link").ref, timeout_s=30)
    assert by_ref.final_name == "archivo (3).pdf" and by_ref.source_url == base + "/archivo.pdf"
    assert sorted(p.name for p in destino.iterdir()) == [
        "archivo (2).pdf", "archivo (3).pdf", "archivo.pdf", "datos.json", "foto.png", "nota.txt"]

    # Fuera de download() el navegador sigue mostrando, no descargando.
    page = await browser.navigate(base + "/nota.txt")
    assert page.url == base + "/nota.txt" and "nota de prueba" in (await browser.read_text())[0]
    assert len(list(destino.iterdir())) == 6


ONE_PIXEL_PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d4948445200000001000000010806000000"
    "1f15c4890000000d49444154789c6360f8cf00000301010018dd8db00000000049454e44ae426082")


@pytest.mark.parametrize("size", [0, 23, 262150])
async def test_attachment_bytes_survive_staging_cleanup_and_task_end(tmp_path, servidor, propios, size):
    servidor.page("/attach", """<!doctype html><meta charset="utf-8"><title>Adjunto ficticio</title>
      <label>Adjunto<input type="file" aria-label="Adjunto" onchange="window.chosen=this.files[0]"></label>
      <button onclick="(async()=>{try{
        const bytes=await window.chosen.arrayBuffer();const hash=await crypto.subtle.digest('SHA-256',bytes);
        document.querySelector('p').textContent='hash:'+Array.from(new Uint8Array(hash),b=>b.toString(16).padStart(2,'0')).join('');
      }catch(e){document.querySelector('p').textContent='ERROR:'+e.name}})()">Leer después</button><p>sin leer</p>""")
    browser = propios.new(tmp_path)
    await browser.ensure(visible=False)
    await browser.navigate(servidor.base + "/attach")
    path = tmp_path / "revisado con espacios.txt"
    data = bytes(n % 256 for n in range(size))
    path.write_bytes(data)
    digest = hashlib.sha256(data).hexdigest()
    field = next(e for e in (await browser.snapshot()).elements if e.input_type == "file")
    result = await browser.upload(field.ref, str(path), expected_sha256=digest)
    assert result.value == path.name
    path.unlink()  # Solo el archivo ficticio recién creado en tmp_path.
    await browser.end_task()
    button = _by_name(await browser.snapshot(), "Leer después", "button")
    await browser.click(button.ref)
    for _ in range(40):
        text, _ = await browser.read_text()
        if "hash:" in text or "ERROR:" in text:
            break
        await asyncio.sleep(.05)
    assert "hash:" + digest in text, text


async def test_attachment_changed_by_page_is_not_reported_as_verified(tmp_path, servidor, propios):
    servidor.page("/attach", '<!doctype html><label>Adjunto<input type="file" aria-label="Adjunto" onchange="this.value=\'\'"></label>')
    browser = propios.new(tmp_path)
    await browser.ensure(visible=False)
    await browser.navigate(servidor.base + "/attach")
    path = tmp_path / "revisado.txt"
    path.write_bytes(b"Fixture")
    field = next(e for e in (await browser.snapshot()).elements if e.input_type == "file")
    with pytest.raises(HandsError) as failed:
        await browser.upload(field.ref, str(path), expected_sha256=hashlib.sha256(path.read_bytes()).hexdigest())
    assert failed.value.code == "verification_failed" and failed.value.attempted
