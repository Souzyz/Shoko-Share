"""Gestor de procesos de Manos (`asuna.hands.terminal`) y Job Objects.

Tres niveles:
- Puras (cualquier plataforma): validaciones, decodificación, redacción,
  búferes y expresiones de disponibilidad.
- Con procesos falsos (cualquier plataforma): el flujo de control del gestor
  (plazos, cancelación, stop_owned, servidores, cierre) con `_spawn`
  sustituido; no se crea ningún proceso ni Job real.
- Reales (doble candado, solo Windows): Job Objects y procesos de verdad.
  Solo lanzan hijos de Python propios (y servidores en 127.0.0.1/::1) dentro
  de `tmp_path`; todo lo que lanzan se termina en la propia prueba o en el
  fixture.

    $env:SHOKO_HANDS_LIVE='1'
    python -m pytest -m hands_live tests/test_hands_terminal.py
"""

from __future__ import annotations

import asyncio
import contextlib
import ctypes
import gzip
import io
import itertools
import json
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from asuna.hands import terminal
from asuna.hands.models import HandsError
from asuna.hands.ports import CommandResult, ReadySpec, TerminalPort
from asuna.hands.terminal import (
    ProcessManager,
    _html_title,
    _RegexWatcher,
    _ServiceLog,
    _TailBuffer,
    child_environment,
    compile_log_regex,
    decode_output,
    redact_known,
    secret_env_values,
    validate_loopback_url,
)
from asuna.hands.windows import jobs
from asuna.security.redaction import REDACTED

windows_only = pytest.mark.skipif(os.name != "nt", reason="solo Windows; otras plataformas fallan cerrado")


def live(test):
    """Doble candado de las pruebas con procesos y Job Objects reales."""
    for mark in (
        pytest.mark.skipif(os.environ.get("SHOKO_HANDS_LIVE") != "1",
                           reason="doble candado: -m hands_live + SHOKO_HANDS_LIVE=1"),
        pytest.mark.skipif(os.name != "nt", reason="solo Windows"),
        pytest.mark.hands_live,
    ):
        test = mark(test)
    return test


PY = sys.executable
# El python.exe de un venv es un lanzador que arranca al intérprete real como
# hijo. Las pruebas de árboles usan el intérprete base para que el árbol sea
# exactamente padre + nieto y las comprobaciones por pid sean exactas; otra
# prueba repite el caso con el lanzador (más procesos en el Job).
BASE_PY = getattr(sys, "_base_executable", None) or sys.executable
if not os.path.isfile(BASE_PY):
    BASE_PY = sys.executable
SYNC_QUERY = jobs.SYNCHRONIZE | jobs.PROCESS_QUERY_LIMITED_INFORMATION
CREATE_NO_WINDOW = 0x08000000
CREATE_BREAKAWAY_FROM_JOB = 0x01000000


def argv(*parts: str) -> str:
    return subprocess.list2cmdline(list(parts))


def free_port(family: int = socket.AF_INET, host: str = "127.0.0.1") -> int:
    with socket.socket(family, socket.SOCK_STREAM) as sock:
        sock.bind((host, 0))
        return sock.getsockname()[1]


def write_script(folder: Path, name: str, body: str) -> Path:
    path = folder / name
    path.write_text(body, encoding="utf-8")
    return path


# Árbol: el script padre lanza un hijo que duerme; ambos escriben su pid.
TREE_SCRIPT = """
import os, subprocess, sys, time, pathlib
out = pathlib.Path(sys.argv[1])
child = subprocess.Popen([sys.executable, "-c",
    "import os, sys, time, pathlib; pathlib.Path(sys.argv[1]).write_text(str(os.getpid())); time.sleep(60)",
    str(out) + ".hijo"]{inherit})
out.write_text(str(os.getpid()))
print("padre listo", flush=True)
{tail}
"""


async def wait_for_files(paths: list[Path], timeout: float = 15.0) -> list[int]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if all(p.exists() and p.read_text().strip() for p in paths):
            return [int(p.read_text().strip()) for p in paths]
        await asyncio.sleep(0.05)
    raise AssertionError("los procesos de prueba no escribieron su pid a tiempo")


def open_handles(pids: list[int]) -> list[int]:
    return [jobs.open_process(pid, SYNC_QUERY) for pid in pids]


def assert_all_exited(handles: list[int], timeout_ms: int = 0) -> None:
    """Por defecto sin espera: el gestor solo devuelve tras VERIFICAR la salida."""
    try:
        for handle in handles:
            assert jobs.wait_process(handle, timeout_ms), "un proceso del árbol sigue vivo"
    finally:
        for handle in handles:
            jobs.close_handle(handle)


@pytest.fixture
async def manager():
    pm = ProcessManager()
    try:
        yield pm
    finally:
        if os.name == "nt":
            await pm.close()


# --- Puras (cualquier plataforma) ------------------------------------------------


def test_process_manager_satisfies_the_port():
    assert isinstance(ProcessManager(), TerminalPort)


async def test_other_platforms_fail_closed(monkeypatch):
    monkeypatch.setattr(terminal, "_PLATFORM", "posix")
    pm = ProcessManager()
    calls = [
        pm.run("dir", cwd="C:\\", timeout_s=1),
        pm.start_service("x", cwd="C:\\", ready=ReadySpec(), timeout_s=1),
        pm.service("svc-x"),
        pm.services(),
        pm.stop_service("svc-x"),
        pm.stop_owned("t"),
        pm.http_check("http://127.0.0.1:1/"),
    ]
    for call in calls:
        with pytest.raises(HandsError) as error:
            await call
        assert error.value.code == "unavailable_platform"
    await pm.close()  # nada que cerrar: no falla


def test_jobs_fail_closed_on_other_platforms(monkeypatch):
    monkeypatch.setattr(jobs, "_PLATFORM", "posix")
    assert not jobs.available()
    with pytest.raises(HandsError) as error:
        jobs.Job()
    assert error.value.code == "unavailable_platform"
    with pytest.raises(HandsError):
        jobs.open_process(4)


def test_child_environment_scrubs_secrets():
    env = child_environment({
        "PATH": "C:\\x", "ASUNA_MASTER": "1", "asuna_other": "2", "OPENAI_API_KEY": "k",
        "GITHUB_TOKEN": "t", "db_password": "p", "AWS_SECRET_ACCESS_KEY": "s", "MASTER_KEY_FILE": "m",
        "SHOKO_OK": "ok", "HOME": "h",
    })
    assert env == {"PATH": "C:\\x", "SHOKO_OK": "ok", "HOME": "h"}


def test_secret_env_values_takes_only_secret_shaped_names():
    values = secret_env_values({
        "OPENAI_API_KEY": "sk-abcdef123456", "ASUNA_LLM__API_KEY": "clave-proveedor-xyz",
        "GITHUB_TOKEN": "  ghp_1234567890  ", "DB_PASSWORD": "corta",  # < 8 caracteres
        "ASUNA_LOG_LEVEL": "INFO", "ASUNA_DATA_DIR": "C:\\ASUNA\\data",  # configuración, no secreto
        "SERVICE_TOKEN_ENABLED": "true", "PATH": "C:\\Windows",
    })
    assert set(values) == {"sk-abcdef123456", "clave-proveedor-xyz", "ghp_1234567890"}
    assert [len(v) for v in values] == sorted((len(v) for v in values), reverse=True)


def test_redact_known_replaces_every_occurrence():
    text = "token=clave-proveedor-xyz y otra vez clave-proveedor-xyz; resto intacto"
    out = redact_known(text, ("clave-proveedor-xyz",))
    assert "clave-proveedor-xyz" not in out and out.count(REDACTED) == 2 and out.endswith("resto intacto")
    assert redact_known("nada", ()) == "nada"


# Bytes reales capturados en este Windows (OEM 850 / ANSI 1252).
PS_ERROR_CP850 = ("Get-Item : No se encuentra la ruta de acceso 'C:\\x' porque no existe.\r\n"
                  "En línea: 1 Carácter: 1\r\n").encode("cp850")


@pytest.mark.parametrize("data,expected", [
    ("señal ñandú ✓\n".encode("utf-8"), "señal ñandú ✓\n"),
    (PS_ERROR_CP850, PS_ERROR_CP850.decode("cp850")),
    ("señal ñandú\r\n".encode("cp850"), "señal ñandú\r\n"),
    ("señal ñandú\r\n".encode("cp1252"), "señal ñandú\r\n"),
    ("Ejecución completada – 3 pruebas\r\n".encode("cp1252"), "Ejecución completada – 3 pruebas\r\n"),
    ("C:.\r\n├───src\r\n└───tests\r\n".encode("cp850"), "C:.\r\n├───src\r\n└───tests\r\n"),  # `tree` de cmd
])
def test_decode_output_reads_utf8_and_legacy_codepages(data, expected):
    assert decode_output(data, ("cp850", "cp1252")) == expected


def test_decode_output_mixes_utf8_and_legacy_lines():
    data = "pytest dice: ✓ año\n".encode("utf-8") + "Carácter inválido\r\n".encode("cp850")
    assert decode_output(data, ("cp850", "cp1252")) == "pytest dice: ✓ año\nCarácter inválido\r\n"


def test_decode_output_keeps_utf8_when_only_the_end_was_cut():
    # El proceso murió a mitad de escribir la «ó»: el resto sigue siendo UTF-8.
    data = "línea uno\n".encode("utf-8") + "canció".encode("utf-8")[:-1]
    text = decode_output(data, ("cp850", "cp1252"))
    assert text.startswith("línea uno\ncanci") and text.endswith("\ufffd")


def test_tail_buffer_keeps_the_end_and_respects_utf8():
    buf = _TailBuffer(10)
    buf.feed("ñ".encode() * 20)  # 40 bytes; el corte cae a mitad de carácter
    assert buf.truncated
    text = buf.text()
    assert set(text) == {"ñ"} and len(text) == 5
    small = _TailBuffer(100)
    small.feed(b"hola")
    assert small.text() == "hola" and not small.truncated and small.size == 4


def test_tail_buffer_handles_a_huge_stream_in_bounded_memory():
    buf = _TailBuffer(131_072)
    chunk = b"x" * 65_536
    started = time.perf_counter()
    for _ in range(4_000):  # 250 MiB
        buf.feed(chunk)
    buf.feed(b"FIN\n")
    assert time.perf_counter() - started < 10
    assert buf.size == 131_072 and buf.truncated and buf.text().endswith("FIN\n")


@pytest.mark.parametrize("pattern", [
    r"LISTO \d+", r"Serving HTTP on .* port \d+", r"ready in \d+ ?ms", r"(?i)listening", r"^Local:\s+http",
    r"(abc)?x", r"a{2,10}b",
    r"https?://(?:localhost|127\.0\.0\.1|\[::1\]):\d{2,5}[^\s\"'<>]*",  # la que usa la receta start_app
])
def test_log_regex_accepts_simple_patterns(pattern):
    assert compile_log_regex(pattern).pattern == pattern


@pytest.mark.parametrize("pattern", [
    r"(a+)+$", r"(\w+\s?)*$", r"(a|aa)*b", r"(ab){2,}", r"(x)\1", r"(?=x)y", r"(?<!x)y", r".*.*.*x",
    r"a{1,}b{3,}c*", "", "x" * 201, "[", None, 5,
])
def test_log_regex_rejects_catastrophic_or_invalid(pattern):
    with pytest.raises(HandsError) as error:
        compile_log_regex(pattern)
    assert error.value.code == "invalid_args"


@pytest.mark.parametrize("url", [
    "http://127.0.0.1:8000/", "https://localhost/", "http://[::1]:9/x?y=1", "HTTP://LOCALHOST:5173",
])
def test_loopback_urls_are_accepted(url):
    assert validate_loopback_url(url) == url


@pytest.mark.parametrize("url,code", [
    ("http://example.com/", "policy_denied"),
    ("http://10.0.0.1/", "policy_denied"),
    ("http://127.0.0.1.nip.io/", "policy_denied"),
    ("http://127.0.0.1@example.com/", "policy_denied"),
    ("http://user:pw@127.0.0.1/", "policy_denied"),
    ("ftp://127.0.0.1/", "policy_denied"),
    ("file:///C:/Windows/win.ini", "policy_denied"),
    ("http://0x7f.1/", "policy_denied"),
    ("not a url", "invalid_args"),
    ("http://127.0.0.1:99999/", "invalid_args"),
    ("", "invalid_args"),
])
def test_non_loopback_urls_are_rejected(url, code):
    with pytest.raises(HandsError) as error:
        validate_loopback_url(url)
    assert error.value.code == code


def test_service_log_regex_watcher_sees_lines_once_and_partials():
    log = _ServiceLog(4096)
    watcher = _RegexWatcher(compile_log_regex(r"LISTO \d+"))
    log.feed(0, b"arrancando\n")
    log.feed(1, b"aviso: algo\nLIS")
    assert not watcher.check(log)
    log.feed(1, b"TO 42 sin salto")
    assert watcher.check(log)  # la línea parcial también cuenta
    assert "arrancando" in log.tail_text()
    # Un anillo que se sobreescribe sigue funcionando.
    small = _ServiceLog(64)
    w2 = _RegexWatcher(compile_log_regex("FIN"))
    for _ in range(50):
        small.feed(0, b"x" * 30 + b"\n")
    small.feed(0, b"FIN\n")
    assert w2.check(small)


def test_html_title_extraction():
    assert _html_title(b"<html><head><title> Hola &amp;\n Shoko </title>", "text/html; charset=utf-8") == "Hola & Shoko"
    assert _html_title(b'{"a": 1}', "application/json") == ""
    assert _html_title(b"<title>x</title>", "") == "x"


def test_a_bare_port_means_ipv4_or_ipv6_loopback():
    # Node 17+ escucha solo en ::1 cuando el servidor pide «localhost».
    assert ProcessManager._ports_of(5173, None) == [(5173, "localhost")]
    v4, v6 = terminal._families_for("localhost")
    assert "127.0.0.1" in v4 and "::1" in v6


# --- Con procesos falsos (cualquier plataforma) -------------------------------------


class FakePopen:
    """Proceso falso: corre hasta que el Job lo termina o hasta `exit_code`."""

    def __init__(self, pid: int, *, stdout: bytes = b"", stderr: bytes = b"", exit_code: int | None = None,
                 delay: float = 0.05) -> None:
        self.pid = pid
        self.stdout = io.BytesIO(stdout)
        self.stderr = io.BytesIO(stderr)
        self.returncode: int | None = None
        self._done = threading.Event()
        if exit_code is not None:
            timer = threading.Timer(delay, self.finish, (exit_code,))
            timer.daemon = True
            timer.start()

    def finish(self, code: int) -> None:
        if not self._done.is_set():
            self.returncode = code
            self._done.set()

    def wait(self, timeout: float | None = None) -> int | None:
        self._done.wait(timeout)
        return self.returncode

    def poll(self) -> int | None:
        return self.returncode if self._done.is_set() else None

    def kill(self) -> None:
        self.finish(1)


class FakeJob:
    def __init__(self, popen: FakePopen) -> None:
        self.popen = popen
        self.closed = False
        self.terminated = 0

    def active_processes(self) -> int:
        return 0 if self.closed or self.popen.poll() is not None else 1

    def pids(self) -> tuple[int, ...]:
        return () if self.active_processes() == 0 else (self.popen.pid,)

    def member_handles(self) -> list[int]:
        return []  # nada que esperar: `jobs.wait_handles([])` no toca Windows

    def terminate(self, exit_code: int = 1) -> bool:
        self.terminated += 1
        self.popen.finish(exit_code)
        return True

    def close(self) -> None:
        self.closed = True
        self.popen.finish(1)  # kill-on-close


class FakeProcesses:
    def __init__(self) -> None:
        self.plans: list[dict] = []
        self.launched: list[dict] = []
        self._pids = itertools.count(40_001)
        self._lock = threading.Lock()

    def add(self, **plan) -> None:
        self.plans.append(plan)

    def spawn(self, command: str, shell: str, cwd: str, env: dict) -> terminal._Spawned:
        with self._lock:  # corre en los hilos del gestor
            plan = self.plans.pop(0) if self.plans else {}
            pid = next(self._pids)
        popen = FakePopen(pid, **plan)
        job = FakeJob(popen)
        with self._lock:
            self.launched.append({"command": command, "shell": shell, "cwd": cwd, "env": env, "popen": popen,
                                  "job": job})
        return terminal._Spawned(popen, job, popen.pid)


@pytest.fixture
async def fake(monkeypatch):
    monkeypatch.setattr(terminal, "_PLATFORM", "nt")
    monkeypatch.setattr(terminal, "ALIVE_READY_S", 0.2)
    procs = FakeProcesses()
    monkeypatch.setattr(terminal, "_spawn", procs.spawn)
    # Tabla de TCP falsa: (familia, dirección, puerto, pid); None = ilegible.
    procs.listeners = []
    monkeypatch.setattr(terminal, "_listener_table", lambda: None if procs.listeners is None
                        else list(procs.listeners))
    procs.pm = ProcessManager()
    try:
        yield procs
    finally:
        await procs.pm.close()
        for item in procs.launched:
            item["popen"].finish(0)


CWD = "C:\\Proyectos\\demo"


async def test_fake_run_passes_cwd_and_a_scrubbed_environment(fake, monkeypatch):
    monkeypatch.setenv("ASUNA_FAKE_X", "valor-asuna")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-prueba-shoko-123")
    monkeypatch.setenv("SHOKO_SAFE_VAR", "ok")
    fake.add(stdout=b"hola\n", stderr="línea\r\n".encode("cp850"), exit_code=3)
    result = await fake.pm.run("python -V", cwd=CWD, timeout_s=10, owner="t1")
    launched = fake.launched[0]
    assert launched["cwd"] == CWD and launched["shell"] == "powershell"
    env = {key.upper() for key in launched["env"]}
    assert "SHOKO_SAFE_VAR" in env and not env & {"ASUNA_FAKE_X", "OPENAI_API_KEY"}
    assert result.exit_code == 3 and not result.timed_out and not result.cancelled
    assert result.stdout_tail == "hola\n" and "línea" in result.stderr_tail
    assert launched["job"].closed and fake.pm._commands == {}


async def test_fake_run_redacts_shoko_secrets_from_the_output(fake, monkeypatch):
    monkeypatch.setenv("SHOKO_TEST_API_KEY", "sk-secreto-de-shoko-42")
    fake.add(stdout=b"leido: sk-secreto-de-shoko-42\n", stderr=b"clave-maestra-abcdef en stderr", exit_code=0)
    pm = ProcessManager(known_secrets=("clave-maestra-abcdef", "corta"))
    try:
        result = await pm.run("type .env", cwd=CWD, timeout_s=10)
    finally:
        await pm.close()
    assert result.stdout_tail == f"leido: {REDACTED}\n"
    assert result.stderr_tail == f"{REDACTED} en stderr"


async def test_fake_timeout_terminates_the_job_and_reports_timed_out(fake):
    fake.add()  # nunca termina solo
    started = time.monotonic()
    result = await fake.pm.run("python servidor.py", cwd=CWD, timeout_s=0.3)
    job = fake.launched[0]["job"]
    assert result.timed_out and result.exit_code is None and not result.cancelled
    assert job.terminated >= 1 and job.closed
    assert time.monotonic() - started < 5


async def test_fake_cancellation_terminates_the_job_and_reraises(fake):
    fake.add()
    task = asyncio.create_task(fake.pm.run("python servidor.py", cwd=CWD, timeout_s=60, owner="t"))
    while not fake.launched:
        await asyncio.sleep(0.01)
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    job = fake.launched[0]["job"]
    assert job.terminated >= 1 and job.closed and fake.pm._commands == {}


async def test_fake_stop_owned_touches_only_that_owners_jobs(fake):
    fake.add()
    fake.add()
    fake.add(stdout=b"LISTO\n")
    mine = asyncio.create_task(fake.pm.run("a", cwd=CWD, timeout_s=60, owner="tarea-a"))
    theirs = asyncio.create_task(fake.pm.run("b", cwd=CWD, timeout_s=60, owner="tarea-b"))
    while len(fake.launched) < 2:
        await asyncio.sleep(0.01)
    service = await fake.pm.start_service("c", cwd=CWD, ready=ReadySpec(log_regex="LISTO"), timeout_s=5,
                                          owner="tarea-a")
    assert service.ready and service.running
    assert await fake.pm.stop_owned("tarea-a") == 2
    result = await asyncio.wait_for(mine, 5)
    assert result.cancelled and result.exit_code is None
    by_command = {item["command"]: item["job"] for item in fake.launched}
    assert by_command["a"].terminated and by_command["c"].terminated
    assert by_command["b"].terminated == 0 and not theirs.done()
    assert not (await fake.pm.service(service.service_id)).running
    theirs.cancel()
    with pytest.raises(asyncio.CancelledError):
        await theirs


async def test_fake_stop_owned_kills_before_its_first_await(fake):
    # Si a quien llama lo cancelan en cuanto empieza (p. ej. al cerrar Shoko),
    # los Jobs ya se terminaron: nada queda vivo esperando a una verificación
    # que no llegó a correr. Regresión: los servidores se terminaban dentro de
    # corrutinas de `gather` que una cancelación temprana nunca arrancaba.
    fake.add(stdout=b"LISTO\n")
    service = await fake.pm.start_service("c", cwd=CWD, ready=ReadySpec(log_regex="LISTO"), timeout_s=5,
                                          owner="t")
    task = asyncio.create_task(fake.pm.stop_owned("t"))
    await asyncio.sleep(0)  # un paso: llega hasta su primer `await`
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert fake.launched[0]["job"].terminated == 1
    assert fake.launched[0]["popen"].poll() is not None
    assert service.service_id


async def test_fake_service_that_exits_before_ready_is_a_finite_process(fake):
    fake.add(stdout=b"adios temprano\n", exit_code=7)
    info = await fake.pm.start_service("python build.py", cwd=CWD, ready=ReadySpec(log_regex="LISTO"),
                                       timeout_s=5, owner="t")
    assert not info.running and not info.ready
    assert info.exit_code == 7 and "adios temprano" in info.log_tail
    assert "adios" not in repr(info)


async def test_fake_service_without_checks_is_ready_after_staying_alive(fake):
    fake.add()
    info = await fake.pm.start_service("python servidor.py", cwd=CWD, ready=ReadySpec(), timeout_s=5,
                                       owner="t", label="servidor")
    assert info.running and info.ready and info.label == "servidor"
    assert [s.service_id for s in await fake.pm.services("t")] == [info.service_id]
    assert await fake.pm.services("otra") == ()
    assert await fake.pm.stop_service(info.service_id) is True
    after = await fake.pm.service(info.service_id)
    assert not after.running and not after.ready and after.exit_code is None


async def test_fake_close_stops_everything_and_is_final(fake):
    fake.add()
    fake.add(stdout=b"LISTO\n")
    task = asyncio.create_task(fake.pm.run("a", cwd=CWD, timeout_s=60, owner="x"))
    while not fake.launched:
        await asyncio.sleep(0.01)
    await fake.pm.start_service("b", cwd=CWD, ready=ReadySpec(log_regex="LISTO"), timeout_s=5, owner="y")
    await fake.pm.close()
    await fake.pm.close()
    result = await asyncio.wait_for(task, 5)
    assert result.cancelled
    assert all(item["job"].terminated and item["job"].closed for item in fake.launched)
    with pytest.raises(HandsError) as error:
        await fake.pm.run("a", cwd=CWD, timeout_s=5)
    assert error.value.code == "stopped"


RECIPE_LOG_REGEX = r"https?://(?:localhost|127\.0\.0\.1|\[::1\]):\d{2,5}[^\s\"'<>]*"  # la de start_app


async def test_fake_listening_ports_are_only_those_of_the_services_own_job(fake):
    fake.add(stdout=b"LISTO\n")
    info = await fake.pm.start_service("python servidor.py", cwd=CWD, ready=ReadySpec(log_regex="LISTO"),
                                       timeout_s=5, owner="t")
    fake.listeners.extend([(2, "127.0.0.1", 8000, info.pid), (23, "::", 8001, info.pid),
                           (2, "127.0.0.1", 9000, 4)])  # 9000: de otro proceso
    current = await fake.pm.service(info.service_id)
    assert current.listening_ports == (8000, 8001) and current.ports_observed
    (listed,) = await fake.pm.services("t")
    assert listed.listening_ports == (8000, 8001) and listed.ports_observed
    assert await fake.pm.stop_service(info.service_id)
    after = await fake.pm.service(info.service_id)
    assert after.listening_ports == () and after.ports_observed  # sin procesos no hay puertos


async def test_fake_unreadable_tcp_table_is_reported_as_not_observed(fake):
    fake.listeners = None
    fake.add(stdout=b"LISTO\n")
    info = await fake.pm.start_service("python servidor.py", cwd=CWD, ready=ReadySpec(log_regex="LISTO"),
                                       timeout_s=5)
    assert info.running and info.listening_ports == () and not info.ports_observed


async def test_fake_announced_url_is_ready_only_once_the_job_listens_there(fake):
    # Django anuncia la URL antes de abrir el puerto: la coincidencia del
    # registro no basta; hace falta que el Job escuche en ESE puerto.
    announce = b"Starting development server at http://127.0.0.1:8000/\n"
    fake.add(stdout=announce)
    info = await fake.pm.start_service("python manage.py runserver", cwd=CWD,
                                       ready=ReadySpec(log_regex=RECIPE_LOG_REGEX), timeout_s=0.8, owner="t")
    assert info.running and not info.ready and 8000 not in info.listening_ports
    fake.listeners.append((2, "127.0.0.1", 8000, 4))  # otro proceso ocupa 8000: sigue sin estar listo
    fake.add(stdout=announce)
    info = await fake.pm.start_service("python manage.py runserver", cwd=CWD,
                                       ready=ReadySpec(log_regex=RECIPE_LOG_REGEX), timeout_s=0.8, owner="t")
    assert info.running and not info.ready and info.listening_ports == ()
    fake.add(stdout=announce)
    task = asyncio.create_task(fake.pm.start_service("python manage.py runserver", cwd=CWD,
                                                     ready=ReadySpec(log_regex=RECIPE_LOG_REGEX), timeout_s=10,
                                                     owner="t"))
    while len(fake.launched) < 3:
        await asyncio.sleep(0.01)
    await asyncio.sleep(0.4)
    assert not task.done()
    fake.listeners.append((2, "127.0.0.1", 8000, fake.launched[2]["popen"].pid))
    info = await asyncio.wait_for(task, 5)
    assert info.ready and 8000 in info.listening_ports


@pytest.mark.parametrize("kwargs", [
    {"cwd": "relativa"},
    {"cwd": ""},
    {"command": "   "},
    {"command": "echo a\necho b", "shell": "cmd"},
    {"cwd": "\\\\servidor\\recurso", "shell": "cmd"},
    {"timeout_s": 0},
    {"timeout_s": float("nan")},
    {"max_output_bytes": 10},
    {"shell": "bash"},
])
async def test_fake_run_rejects_invalid_arguments_before_launching(fake, kwargs):
    call = {"command": "echo hola", "cwd": CWD, "timeout_s": 10, "shell": "cmd"}
    call.update(kwargs)
    with pytest.raises(HandsError) as error:
        await fake.pm.run(call.pop("command"), **call)
    assert error.value.code == "invalid_args" and not error.value.attempted
    assert fake.launched == []


# --- Job Objects y lanzamiento sin procesos (Windows) ---------------------------------


@windows_only
def test_job_structures_have_the_64bit_layout():
    assert ctypes.sizeof(jobs._ExtendedLimit) == (144 if ctypes.sizeof(ctypes.c_void_p) == 8 else 112)
    assert ctypes.sizeof(jobs._BasicAccounting) == 48


@windows_only
def test_job_kills_on_close_and_never_allows_breakaway():
    with jobs.Job() as job:
        flags = job.limit_flags()
        assert flags & jobs.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        assert not flags & (jobs.JOB_OBJECT_LIMIT_BREAKAWAY_OK | jobs.JOB_OBJECT_LIMIT_SILENT_BREAKAWAY_OK)
        assert job.active_processes() == 0 and job.pids() == ()
    with pytest.raises(HandsError):
        job.limit_flags()


@windows_only
def test_open_process_of_missing_pid_is_not_found():
    with pytest.raises(HandsError) as error:
        jobs.open_process(0xFFFFFFF0)
    assert error.value.code in ("not_found", "process_failed")


@windows_only
def test_legacy_codepages_come_from_this_windows():
    pages = terminal.legacy_codepages()
    assert 1 <= len(pages) <= 2 and all(page.startswith("cp") for page in pages)


@windows_only
def test_launch_plans_have_the_exact_argv(tmp_path):
    env = child_environment()
    plan = terminal.build_launch_plan("Write-Output 'a b'", "powershell", str(tmp_path), env)
    assert plan.executable.lower().endswith("\\windowspowershell\\v1.0\\powershell.exe")
    assert plan.command_line == subprocess.list2cmdline(
        ["powershell.exe", "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", "Write-Output 'a b'"])
    assert "executionpolicy" not in plan.command_line.lower()
    plan = terminal.build_launch_plan('echo "a b" & dir', "cmd", str(tmp_path), env)
    assert plan.executable.lower().endswith("\\system32\\cmd.exe")
    assert plan.command_line == 'cmd.exe /d /s /c "echo "a b" & dir"'
    plan = terminal.build_launch_plan(argv(PY, "-c", "print('x y')"), "none", str(tmp_path), env)
    assert os.path.samefile(plan.executable, PY)
    assert repr(plan) == "_LaunchPlan()"
    with pytest.raises(HandsError) as error:
        terminal.build_launch_plan("dir", "cmd", str(tmp_path / "no-existe"), env)
    assert error.value.code == "invalid_args"


@windows_only
def test_none_shell_resolution_rules(tmp_path):
    env = child_environment()
    (tmp_path / "tool.cmd").write_text("@echo hola\n", encoding="utf-8")
    with pytest.raises(HandsError) as error:
        terminal.resolve_executable(".\\tool.cmd", str(tmp_path), env)
    assert error.value.code == "invalid_args"  # un script pide shell explícito
    with pytest.raises(HandsError) as error:
        terminal.resolve_executable("tool.cmd", str(tmp_path), env)
    assert error.value.code == "not_found"  # un nombre suelto solo se busca en PATH
    with pytest.raises(HandsError) as error:
        terminal.resolve_executable("no-existe-shoko-xyz", str(tmp_path), env)
    assert error.value.code == "not_found"
    # Un nombre sin ruta nunca se busca en el directorio actual de Shoko.
    assert terminal.resolve_executable("cmd", str(tmp_path), env).lower().endswith("\\cmd.exe")


@windows_only
async def test_http_check_refuses_non_loopback_without_touching_the_network(manager):
    for url in ("http://example.com/", "http://192.168.1.1/", "https://127.0.0.1.nip.io/"):
        with pytest.raises(HandsError) as error:
            await manager.http_check(url)
        assert error.value.code == "policy_denied"


@windows_only
async def test_start_service_validates_ready_spec(manager, tmp_path):
    for ready, code in ((ReadySpec(port=0), "invalid_args"), (ReadySpec(url="http://example.com/"), "policy_denied"),
                        (ReadySpec(log_regex="(a+)+"), "invalid_args")):
        with pytest.raises(HandsError) as error:
            await manager.start_service("python -V", cwd=str(tmp_path), ready=ready, timeout_s=5, shell="none")
        assert error.value.code == code
    assert await manager.services() == ()


# --- Reales: Job Objects ------------------------------------------------------------------


@live
def test_job_assign_resume_count_and_terminate(tmp_path):
    popen = subprocess.Popen([PY, "-c", "import time; time.sleep(60)"], creationflags=0x4 | CREATE_NO_WINDOW,
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    job = jobs.Job()
    handle = jobs.open_process(popen.pid)
    try:
        job.assign(handle)
        assert job.contains(handle)
        assert job.active_processes() == 1
        assert popen.pid in job.pids()
        jobs.resume_process(handle)
        assert not jobs.wait_process(handle, 200)  # corre (y el lanzador del venv crea su hijo)
        assert job.terminate(9)
        assert jobs.wait_process(handle, 5000)
        assert jobs.exit_code(handle) == 9
        deadline = time.monotonic() + 5
        while job.active_processes() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert job.active_processes() == 0 and job.pids() == ()
    finally:
        jobs.close_handle(handle)
        job.close()
        popen.kill()
        popen.wait(5)
    assert job.closed and not job.terminate()
    job.close()  # idempotente


@live
def test_terminate_and_wait_returns_only_after_every_process_exited():
    popen = subprocess.Popen([PY, "-c", "import time; time.sleep(60)"], creationflags=0x4 | CREATE_NO_WINDOW,
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    job = jobs.Job()
    handle = jobs.open_process(popen.pid)
    try:
        job.assign(handle)
        jobs.resume_process(handle)
        deadline = time.monotonic() + 10
        while len(job.pids()) < 2 and time.monotonic() < deadline:  # lanzador del venv + intérprete
            time.sleep(0.02)
        members = job.pids()
        watched = [jobs.open_process(pid, SYNC_QUERY) for pid in members]
        assert job.terminate_and_wait(1, 5.0) is True
        assert_all_exited(watched)  # sin espera: ya estaban señalados
        assert job.active_processes() == 0
    finally:
        jobs.close_handle(handle)
        job.close()
        popen.kill()
        popen.wait(5)


@live
def test_closing_a_kill_on_close_job_kills_the_process():
    popen = subprocess.Popen([PY, "-c", "import time; time.sleep(60)"], creationflags=0x4 | CREATE_NO_WINDOW,
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    handle = jobs.open_process(popen.pid)
    try:
        with jobs.Job() as job:
            job.assign(handle)
            jobs.resume_process(handle)
        assert jobs.wait_process(handle, 5000)
    finally:
        jobs.close_handle(handle)
        popen.kill()
        popen.wait(5)


# --- Reales: run -------------------------------------------------------------------------


@live
async def test_run_powershell_exit_code_and_both_streams(manager, tmp_path):
    result = await manager.run("Write-Output 'hola mundo'; [Console]::Error.WriteLine('aviso'); exit 3",
                               cwd=str(tmp_path), timeout_s=60, owner="t1")
    assert isinstance(result, CommandResult)
    assert result.exit_code == 3 and not result.timed_out and not result.cancelled
    assert result.stdout_tail.strip() == "hola mundo"
    assert "aviso" in result.stderr_tail
    assert not result.truncated and result.pid and result.duration_s > 0
    assert "hola" not in repr(result)


@live
async def test_run_powershell_receives_the_command_text_exactly(manager, tmp_path):
    # Lo que PowerShell ejecuta es el texto que revisó el clasificador:
    # comillas dobles, barras antes de comillas y barras dobles intactas.
    result = await manager.run("Write-Output 'a\"b\\\"c\\\\\"d e'; Write-Output \"x`\"y\"", cwd=str(tmp_path),
                               timeout_s=60)
    assert result.exit_code == 0
    assert result.stdout_tail.splitlines() == ['a"b\\"c\\\\"d e', 'x"y']


@live
async def test_run_cmd_keeps_quotes_exactly(manager, tmp_path):
    result = await manager.run('echo "a b" & echo c 1>&2 & exit /b 4', cwd=str(tmp_path), timeout_s=30,
                               shell="cmd")
    assert result.exit_code == 4
    assert result.stdout_tail.strip() == '"a b"'  # sin barras: cmd recibió el texto tal cual
    assert result.stderr_tail.strip() == "c"


@live
async def test_run_without_shell(manager, tmp_path):
    result = await manager.run(argv(PY, "-c", "import sys; print('x y'); sys.exit(5)"), cwd=str(tmp_path),
                               timeout_s=30, shell="none")
    assert result.exit_code == 5 and result.stdout_tail.strip() == "x y"


@live
async def test_cwd_is_honoured_by_every_shell(manager, tmp_path):
    folder = tmp_path / "carpeta con espacio"
    folder.mkdir()
    ps = await manager.run("(Get-Location).Path", cwd=str(folder), timeout_s=60)
    cmd = await manager.run("cd", cwd=str(folder), timeout_s=30, shell="cmd")
    none = await manager.run(argv(PY, "-c", "import os; print(os.getcwd())"), cwd=str(folder), timeout_s=30,
                             shell="none")
    for result in (ps, cmd, none):
        assert result.succeeded and os.path.samefile(result.stdout_tail.strip(), folder)


@live
async def test_run_caps_output_and_marks_truncation(manager, tmp_path):
    code = "import sys; sys.stdout.write('a' * 300000 + '\\nFIN\\n'); sys.stderr.write('b' * 100000)"
    result = await manager.run(argv(PY, "-c", code), cwd=str(tmp_path), timeout_s=30, shell="none",
                               max_output_bytes=4096)
    assert result.exit_code == 0 and result.truncated
    assert len(result.stdout_tail.encode()) <= 2048 and result.stdout_tail.rstrip().endswith("FIN")
    assert len(result.stderr_tail.encode()) <= 2048 and set(result.stderr_tail) == {"b"}


@live
async def test_huge_output_stays_bounded_and_fast(manager, tmp_path):
    code = ("import sys\nchunk = b'x' * 65535 + b'\\n'\nfor _ in range(1024): sys.stdout.buffer.write(chunk)\n"
            "sys.stdout.buffer.write(b'FIN\\n')")
    started = time.monotonic()
    result = await manager.run(argv(BASE_PY, "-c", code), cwd=str(tmp_path), timeout_s=120, shell="none")
    assert result.exit_code == 0 and result.truncated
    assert len(result.stdout_tail.encode()) <= 262_144 // 2 and result.stdout_tail.endswith("FIN\n")
    assert time.monotonic() - started < 60


@live
async def test_native_output_is_decoded_from_the_console_codepage(manager, tmp_path, monkeypatch):
    # PowerShell 5.1 y cmd escriben a una tubería en la página OEM; Python
    # sin PYTHONIOENCODING, en la ANSI. Nada de eso debe perder los acentos.
    ps = await manager.run("Write-Output 'señal ñandú'; Get-Item C:\\no-existe-shoko-xyz", cwd=str(tmp_path),
                           timeout_s=60)
    assert ps.stdout_tail.strip() == "señal ñandú"
    assert "\ufffd" not in ps.stderr_tail
    cmd = await manager.run("echo señal ñandú", cwd=str(tmp_path), timeout_s=30, shell="cmd")
    assert cmd.stdout_tail.strip() == "señal ñandú"
    monkeypatch.setenv("PYTHONIOENCODING", "cp1252")
    ansi = await manager.run(argv(PY, "-c", "print('canción año')"), cwd=str(tmp_path), timeout_s=30,
                             shell="none")
    assert ansi.stdout_tail.strip() == "canción año"


@live
async def test_no_console_window_for_the_child_or_its_children(manager, tmp_path):
    code = "import ctypes; print(ctypes.windll.kernel32.GetConsoleWindow())"
    direct = await manager.run(argv(PY, "-c", code), cwd=str(tmp_path), timeout_s=30, shell="none")
    nested = await manager.run(f"& {argv(PY, '-c', code)}".replace('"', "'"), cwd=str(tmp_path), timeout_s=60)
    assert direct.stdout_tail.strip() == "0"
    assert nested.stdout_tail.strip() == "0", nested.stderr_tail


@live
async def test_timeout_kills_the_whole_tree(manager, tmp_path):
    script = write_script(tmp_path, "arbol.py", TREE_SCRIPT.format(inherit="", tail="time.sleep(60)"))
    marker = tmp_path / "pid"
    task = asyncio.create_task(manager.run(argv(BASE_PY, str(script), str(marker)), cwd=str(tmp_path),
                                           timeout_s=5, shell="none"))
    pids = await wait_for_files([marker, Path(str(marker) + ".hijo")], timeout=5)
    handles = open_handles(pids)
    result = await task
    assert result.timed_out and result.exit_code is None and not result.cancelled
    assert "padre listo" in result.stdout_tail
    assert_all_exited(handles)


@live
async def test_cancellation_kills_the_whole_tree(manager, tmp_path):
    script = write_script(tmp_path, "arbol.py", TREE_SCRIPT.format(inherit="", tail="time.sleep(60)"))
    marker = tmp_path / "pid"
    task = asyncio.create_task(manager.run(argv(BASE_PY, str(script), str(marker)), cwd=str(tmp_path),
                                           timeout_s=120, shell="none", owner="cancelar"))
    pids = await wait_for_files([marker, Path(str(marker) + ".hijo")])
    handles = open_handles(pids)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert_all_exited(handles)
    assert manager._commands == {}


REAP_TAIL = ("import pathlib as _p\n"
             "while not _p.Path(str(out) + '.hijo').exists(): time.sleep(0.02)\n"
             "sys.exit(0)")


@live
async def test_normal_exit_reaps_a_grandchild_holding_the_pipe(manager, tmp_path):
    # El nieto hereda la tubería de salida y seguiría vivo 60 s: run no debe
    # esperarlo ni dejarlo vivo. Regresión: terminar el Job ANTES de tomar los
    # HANDLEs dejaba al nieto sin señalar cuando run ya había devuelto.
    script = write_script(tmp_path, "arbol.py", TREE_SCRIPT.format(inherit=", stdout=sys.stdout", tail=REAP_TAIL))
    marker = tmp_path / "pid"
    started = time.monotonic()
    result = await manager.run(argv(BASE_PY, str(script), str(marker)), cwd=str(tmp_path), timeout_s=60,
                               shell="none")
    assert result.exit_code == 0 and not result.timed_out
    assert time.monotonic() - started < 20
    grandchild = int(Path(str(marker) + ".hijo").read_text())
    assert not jobs.pid_alive(grandchild)


@live
async def test_normal_exit_through_the_venv_launcher_leaves_nothing_alive(manager, tmp_path):
    # Mismo caso con el lanzador del venv (lanzador + intérprete en cada nivel).
    script = write_script(tmp_path, "arbol.py", TREE_SCRIPT.format(inherit=", stdout=sys.stdout", tail=REAP_TAIL))
    marker = tmp_path / "pid"
    result = await manager.run(argv(PY, str(script), str(marker)), cwd=str(tmp_path), timeout_s=60, shell="none")
    assert result.exit_code == 0
    grandchild = int(Path(str(marker) + ".hijo").read_text())
    assert not jobs.pid_alive(grandchild)


BREAKAWAY = (
    "import subprocess, sys\n"
    "try:\n"
    "    p = subprocess.Popen([sys.argv[1], '-c', 'import time; time.sleep(30)'], creationflags=int(sys.argv[2]),\n"
    "                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
    "    print('CREADO', p.pid, flush=True)\n"
    "except OSError as e:\n"
    "    print('DENEGADO', getattr(e, 'winerror', None), flush=True)\n"
)


@live
@pytest.mark.parametrize("launcher", ["base", "venv"])
async def test_breakaway_from_the_job_is_denied_and_nothing_survives(manager, tmp_path, launcher):
    # Directo en nuestro Job: CREATE_BREAKAWAY_FROM_JOB → acceso denegado. A
    # través del lanzador del venv (que mete al intérprete en un Job anidado
    # que sí lo permite), el nieto sale solo de ese Job y sigue en el nuestro:
    # al terminar `run` no queda vivo.
    interpreter = BASE_PY if launcher == "base" else PY
    flags = CREATE_BREAKAWAY_FROM_JOB | 0x00000008  # + DETACHED_PROCESS: sin consola
    result = await manager.run(argv(interpreter, "-c", BREAKAWAY, BASE_PY, str(flags)), cwd=str(tmp_path),
                               timeout_s=60, shell="none")
    out = result.stdout_tail.split()
    if launcher == "base":
        assert out == ["DENEGADO", "5"]
    else:
        assert out[0] in ("DENEGADO", "CREADO")
    if out[0] == "CREADO":
        assert not jobs.pid_alive(int(out[1])), "un nieto escapó del Job"


@live
async def test_child_environment_is_scrubbed(manager, tmp_path, monkeypatch):
    monkeypatch.setenv("ASUNA_FAKE_X", "valor-asuna")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-prueba-shoko")
    monkeypatch.setenv("SHOKO_TEST_TOKEN", "tok")
    monkeypatch.setenv("MY_DB_PASSWORD", "pw")
    monkeypatch.setenv("SHOKO_SAFE_VAR", "ok")
    code = "import json, os; print(json.dumps(sorted(k.upper() for k in os.environ)))"
    result = await manager.run(argv(PY, "-c", code), cwd=str(tmp_path), timeout_s=30, shell="none")
    keys = set(json.loads(result.stdout_tail))
    assert "SHOKO_SAFE_VAR" in keys and "PATH" in keys
    assert not keys & {"ASUNA_FAKE_X", "OPENAI_API_KEY", "SHOKO_TEST_TOKEN", "MY_DB_PASSWORD"}
    ps = await manager.run("$env:OPENAI_API_KEY; $env:ASUNA_FAKE_X; 'fin'", cwd=str(tmp_path), timeout_s=60)
    assert ps.stdout_tail.strip() == "fin"
    cmd = await manager.run("set", cwd=str(tmp_path), timeout_s=30, shell="cmd")
    names = {line.split("=", 1)[0].upper() for line in cmd.stdout_tail.splitlines() if "=" in line}
    assert "SHOKO_SAFE_VAR" in names and not names & {"ASUNA_FAKE_X", "OPENAI_API_KEY", "SHOKO_TEST_TOKEN"}


@live
async def test_a_secret_the_child_reads_elsewhere_is_redacted(manager, tmp_path, monkeypatch):
    # El hijo no tiene la variable, pero lee el mismo valor de un archivo.
    monkeypatch.setenv("SHOKO_PRUEBA_API_KEY", "sk-valor-secreto-shoko-777")
    (tmp_path / "config.txt").write_text("clave=sk-valor-secreto-shoko-777\n", encoding="utf-8")
    result = await manager.run("Get-Content config.txt", cwd=str(tmp_path), timeout_s=60)
    assert result.exit_code == 0
    assert "sk-valor-secreto-shoko-777" not in result.stdout_tail and REDACTED in result.stdout_tail


@windows_only
@pytest.mark.parametrize("kwargs", [
    {"cwd": "C:\\no\\existe\\shoko-xyz"},
    {"cwd": "__FILE__"},
])
async def test_run_rejects_a_missing_cwd(manager, tmp_path, kwargs):
    # Falla al armar el plan, antes de crear ningún proceso.
    some_file = tmp_path / "archivo.txt"
    some_file.write_text("x")
    call = {"command": "echo hola", "cwd": str(tmp_path), "timeout_s": 10, "shell": "cmd"}
    call.update(kwargs)
    if call["cwd"] == "__FILE__":
        call["cwd"] = str(some_file)
    with pytest.raises(HandsError) as error:
        await manager.run(call.pop("command"), **call)
    assert error.value.code == "invalid_args"
    assert not error.value.attempted


# --- Reales: servidores ------------------------------------------------------------------


def http_server_command(port: int, site: Path, bind: str = "127.0.0.1") -> str:
    return argv(PY, "-m", "http.server", str(port), "--bind", bind, "--directory", str(site))


def make_site(tmp_path: Path) -> Path:
    site = tmp_path / "sitio"
    site.mkdir()
    (site / "index.html").write_text("<html><head><title>Prueba Shoko</title></head><body>hola</body></html>",
                                     encoding="utf-8")
    return site


@live
async def test_service_ready_by_port_then_http_check_and_stop(manager, tmp_path):
    port = free_port()
    info = await manager.start_service(http_server_command(port, make_site(tmp_path)), cwd=str(tmp_path),
                                       ready=ReadySpec(port=port), timeout_s=30, shell="none", owner="t",
                                       label="servidor")
    assert info.running and info.ready and info.port == port and info.label == "servidor"
    handle = jobs.open_process(info.pid, SYNC_QUERY)
    try:
        check = await manager.http_check(f"http://127.0.0.1:{port}/")
        assert check["status"] == 200 and check["title"] == "Prueba Shoko"
        assert check["bytes"] > 0 and check["elapsed_ms"] >= 0 and "html" in check["content_type"]
        assert await manager.stop_service(info.service_id) is True
        assert jobs.wait_process(handle, 0)  # True = salida ya comprobada
    finally:
        jobs.close_handle(handle)
    after = await manager.service(info.service_id)
    assert not after.running and not after.ready and after.exit_code is None
    with pytest.raises(HandsError):
        await manager.http_check(f"http://127.0.0.1:{port}/", timeout_s=3)


@live
async def test_service_listening_only_on_ipv6_loopback_is_ready_by_port(manager, tmp_path):
    # Como Vite en Node 17+: «localhost» → solo [::1].
    port = free_port(socket.AF_INET6, "::1")
    info = await manager.start_service(http_server_command(port, make_site(tmp_path), bind="::1"),
                                       cwd=str(tmp_path), ready=ReadySpec(port=port), timeout_s=30, shell="none")
    assert info.running and info.ready
    check = await manager.http_check(f"http://localhost:{port}/")
    assert check["status"] == 200 and check["title"] == "Prueba Shoko"
    assert await manager.stop_service(info.service_id)


@live
async def test_service_ready_by_url(manager, tmp_path):
    port = free_port()
    url = f"http://127.0.0.1:{port}/"
    info = await manager.start_service(http_server_command(port, make_site(tmp_path)), cwd=str(tmp_path),
                                       ready=ReadySpec(url=url), timeout_s=30, shell="none")
    assert info.ready and info.url == url
    assert await manager.stop_service(info.service_id)


@live
async def test_listening_ports_report_the_services_own_port(manager, tmp_path):
    port = free_port()
    info = await manager.start_service(http_server_command(port, make_site(tmp_path)), cwd=str(tmp_path),
                                       ready=ReadySpec(port=port), timeout_s=30, shell="none", owner="t")
    try:
        assert info.ready and info.ports_observed and port in info.listening_ports
        assert port in (await manager.service(info.service_id)).listening_ports
        assert port in (await manager.services("t"))[0].listening_ports
    finally:
        assert await manager.stop_service(info.service_id)
    after = await manager.service(info.service_id)
    assert after.listening_ports == () and after.ports_observed


@live
async def test_a_port_held_by_another_process_is_never_in_listening_ports(manager, tmp_path):
    # La prueba (fuera de todo Job del gestor) ocupa un puerto; el servicio
    # escucha en otro. Solo el suyo aparece.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as foreign:
        foreign.bind(("127.0.0.1", 0))
        foreign.listen()
        foreign_port = foreign.getsockname()[1]
        port = free_port()
        info = await manager.start_service(http_server_command(port, make_site(tmp_path)), cwd=str(tmp_path),
                                           ready=ReadySpec(port=port), timeout_s=30, shell="none")
        try:
            assert info.ready and info.ports_observed
            assert port in info.listening_ports and foreign_port not in info.listening_ports
        finally:
            assert await manager.stop_service(info.service_id)


DJANGO_LIKE = """
import socket, sys, time
port = int(sys.argv[1])
print(f"Starting development server at http://127.0.0.1:{port}/", flush=True)
try:
    s = socket.socket()
    s.bind(("127.0.0.1", port))
    s.listen()
except OSError:
    print("Error: That port is already in use.", flush=True)
    if sys.argv[2] == "sale":
        sys.exit(1)
time.sleep(60)
"""


@live
@pytest.mark.parametrize("behaviour", ["sale", "sigue"])
async def test_an_announced_url_on_a_port_someone_else_holds_is_never_ready(manager, tmp_path, behaviour):
    # Caso real (revisión): Django imprime la URL antes de fallar al abrir el
    # puerto, y otro servidor que ya lo tenía respondía por él.
    script = write_script(tmp_path, "runserver.py", DJANGO_LIKE)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as foreign:
        foreign.bind(("127.0.0.1", 0))
        foreign.listen()
        port = foreign.getsockname()[1]
        info = await manager.start_service(argv(PY, str(script), str(port), behaviour), cwd=str(tmp_path),
                                           ready=ReadySpec(log_regex=RECIPE_LOG_REGEX), timeout_s=4,
                                           shell="none")
        assert not info.ready and port not in info.listening_ports and info.ports_observed
        assert f"127.0.0.1:{port}" in info.log_tail
        if behaviour == "sale":
            assert not info.running and info.exit_code == 1
        else:
            assert info.running
            assert await manager.stop_service(info.service_id)


@live
async def test_an_announced_url_the_service_really_opens_is_ready(manager, tmp_path):
    script = write_script(tmp_path, "runserver.py", DJANGO_LIKE)
    port = free_port()
    info = await manager.start_service(argv(PY, str(script), str(port), "sale"), cwd=str(tmp_path),
                                       ready=ReadySpec(log_regex=RECIPE_LOG_REGEX), timeout_s=20, shell="none")
    try:
        assert info.ready and info.running and port in info.listening_ports
    finally:
        assert await manager.stop_service(info.service_id)


# --- Reales: alias de ejecución de apps (WindowsApps\python.exe) ---------------------
# El alias activa un paquete: el proceso nace FUERA del Job con el padre
# suplantado, y el intérprete real que lanza, también. Reproduce el fallo real
# de contención (servidor huérfano tras stop_service).

ALIAS_PY = os.path.join(os.environ.get("LOCALAPPDATA", ""), "Microsoft", "WindowsApps", "python.exe")

ALIAS_SERVER = """
import ctypes, http.server, os, pathlib, sys
server = http.server.HTTPServer(("127.0.0.1", 0), http.server.SimpleHTTPRequestHandler)
port = server.server_address[1]
window = ctypes.windll.kernel32.GetConsoleWindow() or 0
pathlib.Path(sys.argv[1]).write_text(f"{os.getpid()} {os.getppid()} {port} {window}")
print(f"Serving on http://127.0.0.1:{port}/", flush=True)
server.serve_forever()
"""

ALIAS_SLEEPER = """
import os, pathlib, sys, time
pathlib.Path(sys.argv[1]).write_text(f"{os.getpid()} {os.getppid()} 0 0")
time.sleep(60)
"""


@pytest.fixture
def alias_python(tmp_path):
    """El alias de WindowsApps, si existe en esta máquina y arranca un Python."""
    import stat

    try:
        tag = os.lstat(ALIAS_PY).st_reparse_tag
    except (OSError, AttributeError):
        pytest.skip("no hay alias WindowsApps\\python.exe en esta máquina")
    if tag != getattr(stat, "IO_REPARSE_TAG_APPEXECLINK", 0x8000001B):
        pytest.skip("WindowsApps\\python.exe no es un alias de ejecución")
    try:
        probe = subprocess.run([ALIAS_PY, "-c", "print('ok')"], capture_output=True, text=True, timeout=60,
                               creationflags=CREATE_NO_WINDOW, cwd=str(tmp_path))
    except (OSError, subprocess.TimeoutExpired):
        pytest.skip("el alias no arranca un intérprete")
    if probe.returncode != 0 or probe.stdout.strip() != "ok":
        pytest.skip("el alias no arranca un intérprete")
    return ALIAS_PY


async def read_alias_marker(marker: Path) -> tuple[int, int, int, int]:
    """(pid del intérprete real, pid de su padre —el lanzador del alias—, puerto, ventana)."""
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if marker.exists() and len(marker.read_text().split()) == 4:
            real, shim, port, window = (int(value) for value in marker.read_text().split())
            return real, shim, port, window
        await asyncio.sleep(0.05)
    raise AssertionError("el proceso del alias no escribió sus pids a tiempo")


def alias_command(shell: str, alias: str, script: Path, marker: Path) -> str:
    if shell == "powershell":
        return f"& '{alias}' '{script}' '{marker}'"
    return argv(alias, str(script), str(marker))


@contextlib.contextmanager
def held(pids: list[int]):
    """HANDLEs de procesos que lanzó la prueba: se comprueban sin riesgo de
    reutilización de pid y, si la prueba falla, se terminan al salir."""
    handles = [jobs.open_process(pid, SYNC_QUERY | jobs.PROCESS_TERMINATE) for pid in pids]
    try:
        yield handles
    finally:
        for handle in handles:
            if not jobs.wait_process(handle, 0):
                jobs.terminate_process(handle, 1)
                jobs.wait_process(handle, 5000)
            jobs.close_handle(handle)


def all_exited(handles: list[int]) -> bool:
    return all(jobs.wait_process(handle, 0) for handle in handles)


@live
@pytest.mark.parametrize("shell", ["powershell", "none"])
async def test_alias_server_is_contained_reports_its_port_and_dies_on_stop(manager, tmp_path, alias_python,
                                                                          shell):
    script = write_script(tmp_path, "servidor_alias.py", ALIAS_SERVER)
    marker = tmp_path / "pids"
    info = await manager.start_service(alias_command(shell, alias_python, script, marker), cwd=str(tmp_path),
                                       ready=ReadySpec(log_regex=RECIPE_LOG_REGEX), timeout_s=60, shell=shell,
                                       owner="alias")
    real, shim, port, window = await read_alias_marker(marker)
    with held([real, shim]) as handles:
        assert info.running and info.ready, info.log_tail
        assert info.ports_observed and port in info.listening_ports
        assert window == 0  # tampoco el intérprete escapado tiene ventana de consola
        check = await manager.http_check(f"http://127.0.0.1:{port}/")
        assert check["status"] == 200
        assert await manager.stop_service(info.service_id) is True
        assert all_exited(handles)  # sin espera: stop solo devuelve True tras comprobarlo
    after = await manager.service(info.service_id)
    assert not after.running and after.listening_ports == ()


@live
async def test_alias_server_dies_on_stop_owned_and_on_close(manager, tmp_path, alias_python):
    script = write_script(tmp_path, "servidor_alias.py", ALIAS_SERVER)
    markers = [tmp_path / "pids-a", tmp_path / "pids-b"]
    infos = []
    for index, marker in enumerate(markers):
        infos.append(await manager.start_service(alias_command("powershell", alias_python, script, marker),
                                                 cwd=str(tmp_path), ready=ReadySpec(log_regex=RECIPE_LOG_REGEX),
                                                 timeout_s=60, owner=f"tarea-{index}"))
    first = await read_alias_marker(markers[0])
    second = await read_alias_marker(markers[1])
    with held(list(first[:2])) as mine, held(list(second[:2])) as other:
        assert all(info.ready for info in infos), [info.log_tail for info in infos]
        assert await manager.stop_owned("tarea-0") == 1
        assert all_exited(mine)
        assert not any(jobs.wait_process(handle, 0) for handle in other)  # la otra tarea sigue
        await manager.close()
        assert all_exited(other)


@live
async def test_process_tree_tracks_the_job_and_never_shokos_own_process(manager, tmp_path):
    code = "import time; print('LISTO', flush=True); time.sleep(60)"
    info = await manager.start_service(argv(PY, "-c", code), cwd=str(tmp_path), ready=ReadySpec(log_regex="LISTO"),
                                       timeout_s=20, shell="none")
    tree = manager._services[info.service_id].managed.tree
    tree.refresh()
    pids = tree.pids()
    assert info.pid in pids and os.getpid() not in pids and os.getppid() not in pids
    assert tree.escaped_alive() == 0  # el lanzador del venv y su intérprete están en el Job
    assert await manager.stop_service(info.service_id)
    assert tree.closed


@live
@pytest.mark.parametrize("ending", ["timeout", "cancel", "reap"])
async def test_alias_children_of_a_command_die_on_timeout_cancel_and_normal_exit(manager, tmp_path,
                                                                                 alias_python, ending):
    script = write_script(tmp_path, "durmiente_alias.py", ALIAS_SLEEPER)
    marker = tmp_path / "pids"
    go = tmp_path / "sigue"
    if ending == "reap":
        # PowerShell termina en cuanto la prueba sujeta los pids; el alias
        # (fuera del Job) seguiría 60 s si nadie lo terminara.
        command = (f"Start-Process -NoNewWindow -FilePath '{alias_python}' -ArgumentList '{script}','{marker}'; "
                   f"while (-not (Test-Path '{go}')) {{ Start-Sleep -Milliseconds 100 }}")
    else:
        command = alias_command("powershell", alias_python, script, marker)
    task = asyncio.create_task(manager.run(command, cwd=str(tmp_path), owner="alias",
                                           timeout_s=8 if ending == "timeout" else 120))
    real, shim, _port, _window = await read_alias_marker(marker)
    with held([real, shim]) as handles:
        go.write_text("1")
        if ending == "cancel":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            result = await task
            assert result.timed_out is (ending == "timeout")
            assert ending == "timeout" or result.exit_code == 0
        assert all_exited(handles)


GZIP_SERVER = """
import gzip, http.server, sys
body = gzip.compress(b"<title>no se descomprime</title>" + b"0" * 2_000_000)
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Encoding", "gzip")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
    def log_message(self, *args):
        pass
http.server.HTTPServer(("127.0.0.1", int(sys.argv[1])), H).serve_forever()
"""


@live
async def test_http_check_never_decompresses_the_body(manager, tmp_path):
    port = free_port()
    script = write_script(tmp_path, "gzip_server.py", GZIP_SERVER)
    info = await manager.start_service(argv(PY, str(script), str(port)), cwd=str(tmp_path),
                                       ready=ReadySpec(port=port), timeout_s=30, shell="none")
    try:
        assert info.ready
        check = await manager.http_check(f"http://127.0.0.1:{port}/")
        assert check["status"] == 200
        assert check["bytes"] == len(gzip.compress(b"<title>no se descomprime</title>" + b"0" * 2_000_000))
        assert check["bytes"] < 100_000 and check["title"] == ""
    finally:
        assert await manager.stop_service(info.service_id)


@live
async def test_service_ready_by_log_regex(manager, tmp_path):
    code = "import time; print('arrancando', flush=True); time.sleep(0.5); print('LISTO 42', flush=True); time.sleep(60)"
    info = await manager.start_service(argv(PY, "-c", code), cwd=str(tmp_path),
                                       ready=ReadySpec(log_regex=r"LISTO \d+"), timeout_s=30, shell="none")
    assert info.ready and info.running
    assert "LISTO 42" in info.log_tail and "arrancando" in info.log_tail
    assert "LISTO" not in repr(info)
    assert await manager.stop_service(info.service_id)


@live
async def test_service_without_checks_is_ready_after_three_seconds_alive(manager, tmp_path):
    info = await manager.start_service(argv(PY, "-c", "import time; time.sleep(60)"), cwd=str(tmp_path),
                                       ready=ReadySpec(), timeout_s=10, shell="none")
    assert info.ready and info.running
    assert await manager.stop_service(info.service_id)


@live
async def test_service_that_dies_early_reports_exit_code_and_log(manager, tmp_path):
    code = "import sys; print('adios temprano', flush=True); sys.exit(7)"
    info = await manager.start_service(argv(PY, "-c", code), cwd=str(tmp_path),
                                       ready=ReadySpec(port=free_port()), timeout_s=20, shell="none")
    assert not info.running and not info.ready
    assert info.exit_code == 7 and "adios temprano" in info.log_tail


@live
async def test_port_held_by_someone_else_is_a_collision(manager, tmp_path):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        port = sock.getsockname()[1]
        with pytest.raises(HandsError) as error:
            await manager.start_service(argv(PY, "-c", "import time; time.sleep(60)"), cwd=str(tmp_path),
                                        ready=ReadySpec(port=port), timeout_s=5, shell="none")
        assert error.value.code == "collision" and not error.value.attempted
    assert await manager.services() == ()


@live
async def test_foreign_listener_never_makes_our_service_ready(manager, tmp_path):
    # El servicio no escucha; otro proceso (esta prueba) abre el puerto
    # después de la comprobación previa: la conexión funciona, pero el
    # puerto no es del Job, así que no está listo.
    port = free_port()
    started = tmp_path / "arrancado"
    code = f"import pathlib, time; pathlib.Path(r'{started}').write_text('1'); time.sleep(60)"
    task = asyncio.create_task(manager.start_service(argv(PY, "-c", code), cwd=str(tmp_path),
                                                     ready=ReadySpec(port=port), timeout_s=3, shell="none"))
    await wait_for_files([started])
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", port))
        sock.listen()
        info = await task
    assert info.running and not info.ready
    assert await manager.stop_service(info.service_id)


@live
async def test_at_most_four_services(manager, tmp_path):
    code = "import time; print('LISTO', flush=True); time.sleep(60)"
    infos = []
    for index in range(4):
        infos.append(await manager.start_service(argv(PY, "-c", code), cwd=str(tmp_path),
                                                 ready=ReadySpec(log_regex="LISTO"), timeout_s=20,
                                                 shell="none", owner=f"t{index}"))
    assert all(info.ready for info in infos)
    with pytest.raises(HandsError) as error:
        await manager.start_service(argv(PY, "-c", code), cwd=str(tmp_path), ready=ReadySpec(log_regex="LISTO"),
                                    timeout_s=20, shell="none")
    assert error.value.code == "invalid_args"
    handles = open_handles([info.pid for info in infos])
    await manager.close()
    assert_all_exited(handles)
    assert all(not info.running for info in await manager.services())


@live
async def test_stop_owned_stops_only_that_owner_and_spares_unrelated_processes(manager, tmp_path):
    # Un proceso ajeno al gestor (lo lanza la prueba, fuera de todo Job del
    # gestor) y otra tarea con su propio servidor: stop_owned no los toca.
    bystander = subprocess.Popen([BASE_PY, "-c", "import time; time.sleep(60)"], creationflags=CREATE_NO_WINDOW,
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        code = "import time; print('LISTO', flush=True); time.sleep(60)"
        mine = await manager.start_service(argv(PY, "-c", code), cwd=str(tmp_path),
                                           ready=ReadySpec(log_regex="LISTO"), timeout_s=20, shell="none",
                                           owner="tarea-a")
        other = await manager.start_service(argv(PY, "-c", code), cwd=str(tmp_path),
                                            ready=ReadySpec(log_regex="LISTO"), timeout_s=20, shell="none",
                                            owner="tarea-b")
        marker = tmp_path / "corriendo"
        run_code = f"import pathlib, time; pathlib.Path(r'{marker}').write_text('1'); time.sleep(60)"
        task = asyncio.create_task(manager.run(argv(PY, "-c", run_code), cwd=str(tmp_path), timeout_s=120,
                                               shell="none", owner="tarea-a"))
        await wait_for_files([marker])
        assert await manager.stop_owned("tarea-a") == 2
        result = await asyncio.wait_for(task, 15)
        assert result.cancelled and result.exit_code is None and not result.timed_out
        assert not (await manager.service(mine.service_id)).running
        assert (await manager.service(other.service_id)).running
        assert [s.service_id for s in await manager.services("tarea-b")] == [other.service_id]
        assert await manager.stop_owned("nadie") == 0
        assert bystander.poll() is None, "stop_owned terminó un proceso ajeno"
        assert jobs.pid_alive(os.getpid())
    finally:
        bystander.kill()
        bystander.wait(5)


@live
async def test_stop_owned_during_launch_still_stops_the_new_process(manager, tmp_path):
    # stop_owned llega mientras el proceso se está creando (aún no registrado):
    # en cuanto exista se termina y run informa cancelled.
    marker = tmp_path / "vivo"
    code = f"import pathlib, time; pathlib.Path(r'{marker}').write_text('1'); time.sleep(60)"
    task = asyncio.create_task(manager.run(argv(PY, "-c", code), cwd=str(tmp_path), timeout_s=60, shell="none",
                                           owner="carrera"))
    await asyncio.sleep(0)  # la tarea ya está esperando al hilo que crea el proceso
    assert await manager.stop_owned("carrera") == 0  # todavía no había nada registrado
    result = await asyncio.wait_for(task, 20)
    assert result.cancelled and result.exit_code is None
    service_task = asyncio.create_task(manager.start_service(argv(PY, "-c", code), cwd=str(tmp_path),
                                                             ready=ReadySpec(), timeout_s=20, shell="none",
                                                             owner="carrera2"))
    await asyncio.sleep(0)
    await manager.stop_owned("carrera2")
    info = await asyncio.wait_for(service_task, 20)
    assert not info.running and not info.ready


@live
async def test_close_is_idempotent_and_final(manager, tmp_path):
    info = await manager.start_service(argv(PY, "-c", "import time; print('LISTO', flush=True); time.sleep(60)"),
                                       cwd=str(tmp_path), ready=ReadySpec(log_regex="LISTO"), timeout_s=20,
                                       shell="none")
    handle = jobs.open_process(info.pid, SYNC_QUERY)
    await manager.close()
    await manager.close()
    assert_all_exited([handle])
    with pytest.raises(HandsError) as error:
        await manager.run("echo hola", cwd=str(tmp_path), timeout_s=5, shell="cmd")
    assert error.value.code == "stopped"
    with pytest.raises(HandsError):
        await manager.stop_service("svc-desconocido")


@live
async def test_http_check_on_a_closed_port_is_an_io_error(manager):
    with pytest.raises(HandsError) as error:
        await manager.http_check(f"http://127.0.0.1:{free_port()}/", timeout_s=5)
    assert error.value.code in ("io_error", "timeout")
