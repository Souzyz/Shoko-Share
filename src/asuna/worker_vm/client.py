"""Cancelable broker for copied notes; receipts contain hashes/status, never text."""
import asyncio
import hashlib
import json
from pathlib import Path
import subprocess
import threading
import time
from uuid import uuid4

from asuna.config.worker_vm import WorkerVMSettings
from .models import NotesJob, WorkerError, WorkerReport
from .runtime import (DISTRO, atomic_json, call_wsl, exclusive, hidden_kwargs,
                      job_command, owned_manifest, terminate)


class WslStudyWorker:
    def __init__(self, settings: WorkerVMSettings):
        self.settings = settings

    def receipt(self, job_id: str) -> dict | None:
        # Validate the identifier without accepting arbitrary filesystem paths.
        import re
        if not isinstance(job_id, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", job_id):
            raise WorkerError("invalid_job", "Identificador de trabajo inválido.")
        path = Path(self.settings.root_dir) / "receipts" / f"{job_id}.json"
        try:
            return json.loads(path.read_text("utf-8"))
        except FileNotFoundError:
            return None

    def _recover_locked(self) -> list[str]:
        receipts = Path(self.settings.root_dir) / "receipts"
        interrupted = []
        if receipts.is_dir():
            for path in receipts.glob("*.json"):
                record = json.loads(path.read_text("utf-8"))
                if record.get("state") in ("running", "cleanup_failed"):
                    interrupted.append((path, record))
        if interrupted:
            terminate(self.settings)
            for path, record in interrupted:
                record.update(state="interrupted", error="host_interrupted")
                atomic_json(path, record)
        return [record["job_id"] for _, record in interrupted]

    def recover(self) -> list[str]:
        """Reconcile jobs abandoned by a crashed host, never another active client."""
        with exclusive(self.settings):
            owned_manifest(self.settings)
            return self._recover_locked()

    async def run(self, job: NotesJob) -> WorkerReport:
        if not isinstance(job, NotesJob):
            raise WorkerError("invalid_job", "Se requiere una colección de apuntes copiados.")
        if len(job.notes) > self.settings.max_files or sum(len(x.text.encode("utf-8")) + len(x.name.encode("utf-8")) for x in job.notes) > self.settings.max_input_bytes:
            raise WorkerError("input_limit", "Los apuntes superan el límite del trabajador.")
        return await self._run_payload(job.payload())

    async def diagnose(self, probe: str = "health") -> WorkerReport:
        """Explicit, fixed QA probes; never accept code, shell syntax or host paths."""
        if probe not in ("health", "memory", "cpu", "pause"):
            raise WorkerError("invalid_probe", "Comprobación del trabajador no admitida.")
        return await self._run_payload({"protocol": 1, "job_id": "probe-" + uuid4().hex,
                                        "task": "selftest", "probe": probe, "notes": []})

    async def _run_payload(self, payload: dict) -> WorkerReport:
        cancel = threading.Event()
        pending = asyncio.create_task(asyncio.to_thread(self._execute, payload, cancel))
        try:
            return await asyncio.shield(pending)
        except asyncio.CancelledError:
            cancel.set()
            # Wait for distro termination and the durable receipt before returning.
            while not pending.done():
                try:
                    await asyncio.shield(pending)
                except asyncio.CancelledError:
                    continue
                except Exception:
                    break
            if pending.done() and not pending.cancelled():
                pending.exception()
            raise

    def _execute(self, original: dict, cancel: threading.Event) -> WorkerReport:
        with exclusive(self.settings):
            manifest = owned_manifest(self.settings)
            self._recover_locked()
            if cancel.is_set():
                raise WorkerError("cancelled", "Trabajo cancelado.")
            job_id = original["job_id"]
            digest = hashlib.sha256(json.dumps(original, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
            previous = self.receipt(job_id)
            if previous and previous.get("input_sha256") != digest:
                raise WorkerError("id_conflict", "Ese trabajo ya corresponde a otros apuntes.")
            if previous and previous.get("state") == "completed":
                raise WorkerError("already_completed", "Ese trabajo ya terminó; consulta su recibo o usa otro identificador para generar otro informe.")
            identity = json.loads(call_wsl("--distribution", DISTRO, "--user", "shoko", "--cd", "/", "--exec",
                                           "/bin/cat", "/opt/shoko/identity.json", timeout=15))
            if identity != {"installation_id": manifest["installation_id"], "bundle_sha256": manifest["bundle_sha256"]}:
                raise WorkerError("ownership_mismatch", "La identidad del trabajador no coincide.")
            record = {"job_id": job_id, "input_sha256": digest, "state": "running",
                      "attempt": previous.get("attempt", 0) + 1 if previous else 1,
                      "task": original["task"], "bundle_sha256": manifest["bundle_sha256"]}
            folder = Path(self.settings.root_dir) / "receipts"
            folder.mkdir(exist_ok=True)
            path = folder / f"{job_id}.json"
            atomic_json(path, record)
            payload = dict(original, limits={"memory_mb": self.settings.memory_mb, "cpu_seconds": self.settings.cpu_seconds})
            wire = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            started = time.monotonic()
            process = None
            try:
                if cancel.is_set():
                    raise WorkerError("cancelled", "Trabajo cancelado.")
                process = subprocess.Popen(job_command(), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                           stderr=subprocess.PIPE, **hidden_kwargs())
                first = True
                while True:
                    if cancel.is_set():
                        raise WorkerError("cancelled", "Trabajo cancelado.")
                    if time.monotonic() - started > self.settings.wall_seconds:
                        raise WorkerError("timeout", "El trabajador superó el tiempo permitido.")
                    try:
                        stdout, stderr = process.communicate(input=wire if first else None, timeout=0.05)
                        break
                    except subprocess.TimeoutExpired:
                        first = False
                record["exit_code"] = process.returncode
                if cancel.is_set():
                    raise WorkerError("cancelled", "Trabajo cancelado.")
                if process.returncode:
                    raise WorkerError("job_failed", f"El trabajador terminó sin informe (código {process.returncode}).")
                if len(stdout) > 500_000 or len(stderr) > 16_000:
                    raise WorkerError("output_limit", "La salida del trabajador excede el límite.")
                value = json.loads(stdout)
                expected = {"protocol", "job_id", "input_sha256", "markdown", "documents", "checks", "elapsed_seconds"}
                if (not isinstance(value, dict) or set(value) != expected or value["protocol"] != 1
                        or value["job_id"] != job_id or value["input_sha256"] != digest
                        or not isinstance(value["markdown"], str) or not isinstance(value["documents"], list)
                        or not isinstance(value["checks"], dict)):
                    raise WorkerError("invalid_result", "El informe no corresponde al trabajo solicitado.")
                record.update(state="completed", report_sha256=hashlib.sha256(stdout).hexdigest(),
                              elapsed_seconds=round(time.monotonic() - started, 6))
                atomic_json(path, record)
                return WorkerReport(job_id, digest, value["markdown"], tuple(value["documents"]),
                                    value["checks"], record["elapsed_seconds"])
            except BaseException as exc:
                cleanup_error = None
                if process is not None and process.poll() is None:
                    try:
                        terminate(self.settings)
                    except Exception as cleanup:
                        cleanup_error = cleanup
                    finally:
                        try:
                            process.communicate(timeout=10)
                        except subprocess.TimeoutExpired:
                            process.kill()
                            process.communicate(timeout=5)
                code = exc.code if isinstance(exc, WorkerError) else "job_failed"
                record.update(state={"cancelled": "cancelled", "timeout": "timed_out"}.get(code, "failed"), error=code)
                if cleanup_error is not None:
                    record.update(state="cleanup_failed", error="termination_failed")
                atomic_json(path, record)
                if cleanup_error is not None:
                    raise WorkerError("termination_failed", "No se pudo confirmar el cierre; recupera el trabajador antes de continuar.") from cleanup_error
                raise
