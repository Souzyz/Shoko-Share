"""WSL lifecycle restricted to one owned distribution, never the default distro."""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import subprocess

from asuna.config.worker_vm import WorkerVMSettings
from .models import WorkerError

DISTRO = "ShokoWorker"
ROOTFS_URL = "https://dl-cdn.alpinelinux.org/alpine/v3.24/releases/x86_64/alpine-minirootfs-3.24.2-x86_64.tar.gz"
ROOTFS_SHA256 = "c5ca053cfe1d85c5b96dff8b9bc57045f7f184a30ffb6b65776409ca90388677"


def decode_wsl(data: bytes) -> str:
    return data.decode("utf-16-le" if b"\x00" in data[:100] else "utf-8", errors="replace").lstrip("\ufeff").strip()


def wsl_executable() -> str:
    if os.name != "nt":
        raise WorkerError("unsupported_platform", "Este trabajador requiere Windows con WSL2.")
    import ctypes
    buffer = ctypes.create_unicode_buffer(32768)
    if not ctypes.windll.kernel32.GetSystemDirectoryW(buffer, len(buffer)):
        raise WorkerError("wsl_unavailable", "No se encontró WSL.")
    executable = Path(buffer.value) / "wsl.exe"
    if not executable.is_file():
        raise WorkerError("wsl_unavailable", "Instala WSL2 para preparar el trabajador.")
    return str(executable)


def hidden_kwargs() -> dict:
    return {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}


def wsl_command(*args: str) -> list[str]:
    return [wsl_executable(), *args]


def call_wsl(*args: str, data: bytes | None = None, timeout: float = 30) -> bytes:
    try:
        result = subprocess.run(wsl_command(*args), input=data, capture_output=True,
                                timeout=timeout, **hidden_kwargs())
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise WorkerError("wsl_failed", "WSL no respondió dentro del límite.") from exc
    if result.returncode:
        # Do not expose arbitrary subprocess output or a user's input in app errors.
        raise WorkerError("wsl_failed", f"La operación de WSL falló (código {result.returncode}).")
    return result.stdout


def registration() -> dict | None:
    """Read only name/base path/version of this dedicated registration."""
    if os.name != "nt":
        raise WorkerError("unsupported_platform", "Este trabajador requiere Windows con WSL2.")
    import winreg
    try:
        root = winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Lxss")
    except FileNotFoundError:
        return None
    with root:
        for index in range(winreg.QueryInfoKey(root)[0]):
            with winreg.OpenKey(root, winreg.EnumKey(root, index)) as item:
                name = winreg.QueryValueEx(item, "DistributionName")[0]
                if name.casefold() == DISTRO.casefold():
                    return {"name": name, "base": winreg.QueryValueEx(item, "BasePath")[0],
                            "version": winreg.QueryValueEx(item, "Version")[0]}
    return None


def atomic_json(path: Path, data: dict) -> None:
    temporary = path.with_suffix(".pending")
    with temporary.open("w", encoding="utf-8", newline="\n") as stream:
        json.dump(data, stream, ensure_ascii=False, sort_keys=True, indent=2)
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(path)


def bundle_hash() -> str:
    return hashlib.sha256(Path(__file__).with_name("guest.py").read_bytes()).hexdigest()


def owned_manifest(settings: WorkerVMSettings, *, ready: bool = True) -> dict:
    root = Path(settings.root_dir)
    try:
        manifest = json.loads((root / "installation.json").read_text("utf-8"))
    except (OSError, ValueError) as exc:
        raise WorkerError("not_prepared", "Prepara primero el trabajador de Shoko.") from exc
    registered = registration()
    if (manifest.get("distro") != DISTRO or manifest.get("rootfs_sha256") != ROOTFS_SHA256
            or not registered or registered["version"] != 2
            or Path(registered["base"].removeprefix("\\\\?\\")).resolve() != (root / "distro").resolve()
            or (ready and manifest.get("state") != "ready")):
        raise WorkerError("ownership_mismatch", "La distribución no coincide con la instalación dedicada de Shoko.")
    if ready and manifest.get("bundle_sha256") != bundle_hash():
        raise WorkerError("update_required", "Vuelve a preparar el trabajador para actualizar su programa.")
    return manifest


@contextmanager
def exclusive(settings: WorkerVMSettings):
    """OS lock is released after crashes; competing clients cannot cancel each other."""
    root = Path(settings.root_dir)
    root.mkdir(parents=True, exist_ok=True)
    with (root / "worker.lock").open("a+b") as lock:
        if lock.tell() == 0:
            lock.write(b"0")
            lock.flush()
        lock.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise WorkerError("busy", "Shoko ya tiene un trabajo en curso en este entorno.") from exc
        try:
            yield
        finally:
            lock.seek(0)
            if os.name == "nt":
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(lock, fcntl.LOCK_UN)


def terminate(settings: WorkerVMSettings) -> None:
    owned_manifest(settings, ready=False)
    call_wsl("--terminate", DISTRO, timeout=15)


def job_command() -> list[str]:
    # Fixed program and allowlisted guest-only filesystems. No /mnt, /run, host home,
    # sockets, WSL interop or Windows environment is passed into the job.
    return wsl_command("--distribution", DISTRO, "--user", "shoko", "--cd", "/", "--exec",
        "/usr/bin/bwrap", "--unshare-all", "--die-with-parent", "--new-session",
        "--cap-drop", "ALL", "--uid", "10000", "--gid", "10000",
        "--ro-bind", "/usr", "/usr", "--ro-bind", "/lib", "/lib",
        "--ro-bind", "/bin", "/bin", "--ro-bind", "/opt/shoko", "/opt/shoko",
        "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp", "--dir", "/work",
        "--chdir", "/work", "--clearenv", "--setenv", "PATH", "/usr/bin:/bin",
        "--setenv", "LANG", "C.UTF-8", "--setenv", "HOME", "/tmp",
        "--", "/usr/bin/python3", "-I", "-B", "/opt/shoko/guest.py")
