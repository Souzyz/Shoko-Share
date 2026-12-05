"""Explicit installation only: official pinned rootfs and signed Alpine packages."""
import argparse
import hashlib
import json
from pathlib import Path
import platform
import urllib.request
from uuid import uuid4

from asuna.config.worker_vm import WorkerVMSettings
from .models import WorkerError
from .runtime import (DISTRO, ROOTFS_SHA256, ROOTFS_URL, atomic_json, bundle_hash,
                      call_wsl, exclusive, owned_manifest, registration, terminate)

WSL_CONFIG = """[automount]
enabled=false
mountFsTab=false
ldconfig=false
[interop]
enabled=false
appendWindowsPath=false
[gpu]
enabled=false
appendLibPath=false
[user]
default=shoko
[boot]
systemd=false
"""


def download_rootfs(destination: Path) -> Path:
    target = destination / ROOTFS_URL.rsplit("/", 1)[-1]
    if target.is_file() and hashlib.sha256(target.read_bytes()).hexdigest() == ROOTFS_SHA256:
        return target
    temporary = target.with_suffix(".partial")
    with urllib.request.urlopen(ROOTFS_URL, timeout=60) as response, temporary.open("wb") as stream:
        total = 0
        while chunk := response.read(128 * 1024):
            total += len(chunk)
            if total > 15_000_000:
                raise WorkerError("download_limit", "La imagen excede el límite de instalación.")
            stream.write(chunk)
    if hashlib.sha256(temporary.read_bytes()).hexdigest() != ROOTFS_SHA256:
        raise WorkerError("checksum_failed", "La imagen no coincide con la huella oficial fijada.")
    temporary.replace(target)
    return target


def prepare(settings: WorkerVMSettings) -> dict:
    if platform.machine().lower() not in ("amd64", "x86_64"):
        raise WorkerError("unsupported_architecture", "Esta imagen está preparada para Windows x64.")
    with exclusive(settings):
        root = Path(settings.root_dir)
        manifest_path = root / "installation.json"
        existing = registration()
        if existing:
            manifest = owned_manifest(settings, ready=False)
        else:
            # No default distro invocation, export, clone, unregister or global WSL edits.
            if manifest_path.exists() or (root / "distro").exists():
                raise WorkerError("installation_incomplete", "Hay una instalación previa sin registro; revísala antes de reimportar.")
            archive = download_rootfs(root)
            manifest = {"distro": DISTRO, "installation_id": uuid4().hex, "state": "importing",
                        "rootfs_url": ROOTFS_URL, "rootfs_sha256": ROOTFS_SHA256,
                        "rootfs_bytes": archive.stat().st_size}
            atomic_json(manifest_path, manifest)
            call_wsl("--import", DISTRO, str(root / "distro"), str(archive), "--version", "2", timeout=120)
            owned_manifest(settings, ready=False)
        manifest["state"] = "preparing"
        atomic_json(manifest_path, manifest)
        # Package signatures are checked by apk using keys from the verified rootfs.
        call_wsl("--distribution", DISTRO, "--user", "root", "--cd", "/", "--exec",
                 "/sbin/apk", "add", "--no-cache", "python3", "bubblewrap", timeout=180)
        guest = Path(__file__).with_name("guest.py").read_text("utf-8")
        payload = {"guest": guest, "wsl_config": WSL_CONFIG, "identity": manifest["installation_id"],
                   "bundle_sha256": bundle_hash()}
        bootstrap = """import json,pathlib,subprocess,sys
p=json.load(sys.stdin)
subprocess.run(['/usr/sbin/addgroup','-g','10000','shoko'],check=False,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
subprocess.run(['/usr/sbin/adduser','-D','-H','-u','10000','-G','shoko','-s','/bin/false','shoko'],check=False,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
import pwd
assert pwd.getpwnam('shoko').pw_uid == 10000
root=pathlib.Path('/opt/shoko'); root.mkdir(exist_ok=True)
(root/'guest.py').write_text(p['guest'],encoding='utf-8')
(root/'identity.json').write_text(json.dumps({'installation_id':p['identity'],'bundle_sha256':p['bundle_sha256']}),encoding='utf-8')
pathlib.Path('/etc/wsl.conf').write_text(p['wsl_config'],encoding='utf-8')
"""
        call_wsl("--distribution", DISTRO, "--user", "root", "--cd", "/", "--exec",
                 "/usr/bin/python3", "-I", "-c", bootstrap,
                 data=json.dumps(payload, ensure_ascii=False).encode("utf-8"), timeout=30)
        package_versions = call_wsl("--distribution", DISTRO, "--user", "root", "--cd", "/", "--exec",
                                    "/sbin/apk", "info", "-v", timeout=30).decode("utf-8").splitlines()
        manifest.update(state="ready", bundle_sha256=bundle_hash(), packages=package_versions)
        atomic_json(manifest_path, manifest)
        terminate(settings)  # Only the dedicated distro; apply wsl.conf without --shutdown.
        return manifest


def main():
    parser = argparse.ArgumentParser(description="Preparar explícitamente ShokoWorker; descarga una imagen mínima verificada.")
    parser.add_argument("--root-dir")
    args = parser.parse_args()
    settings = WorkerVMSettings(**({"root_dir": args.root_dir} if args.root_dir else {}))
    print(json.dumps(prepare(settings), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
