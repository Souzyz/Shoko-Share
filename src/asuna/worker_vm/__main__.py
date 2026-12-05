"""Manual production entry point for an explicitly chosen notes directory."""
import argparse
import asyncio
import json
from pathlib import Path

from asuna.config.worker_vm import WorkerVMSettings
from .client import WslStudyWorker
from .models import NoteCopy, NotesJob, WorkerError


def copy_notes(folder: Path, settings: WorkerVMSettings) -> tuple[NoteCopy, ...]:
    if not folder.is_absolute() or not folder.is_dir():
        raise WorkerError("invalid_folder", "Elige una carpeta absoluta con apuntes .txt o .md.")
    root = folder.resolve()
    notes = []
    total = 0
    for path in sorted(root.iterdir()):
        if path.suffix.lower() not in (".txt", ".md") or path.is_dir():
            continue
        # Copy only immediate regular files; never follow a link outside the choice.
        if path.is_symlink() or path.resolve().parent != root:
            raise WorkerError("linked_note", "La carpeta contiene un apunte enlazado; elige una copia normal.")
        size = path.stat().st_size
        total += size + len(path.name.encode("utf-8"))
        if total > settings.max_input_bytes or len(notes) >= settings.max_files:
            raise WorkerError("input_limit", "La carpeta supera el límite del trabajador.")
        with path.open("rb") as stream:
            raw = stream.read(settings.max_input_bytes + 1)
        if len(raw) != size:
            raise WorkerError("note_changed", "Un apunte cambió al copiarse; vuelve a intentarlo.")
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeError as exc:
            raise WorkerError("invalid_encoding", "Guarda los apuntes como texto UTF-8.") from exc
        notes.append(NoteCopy(path.name, text))
    if not notes:
        raise WorkerError("no_notes", "No hay apuntes .txt o .md en esa carpeta.")
    return tuple(notes)


async def execute(folder: Path, output: Path, settings: WorkerVMSettings, job_id: str | None = None) -> dict:
    if not output.is_absolute() or not output.parent.is_dir() or output.exists():
        raise WorkerError("invalid_output", "Elige un archivo nuevo en una carpeta existente para el informe.")
    notes = copy_notes(folder, settings)
    job = NotesJob(notes, **({"job_id": job_id} if job_id else {}))
    worker = WslStudyWorker(settings)
    report = await worker.run(job)
    # This is the only persistence of plaintext report, explicitly requested by --out.
    with output.open("x", encoding="utf-8", newline="\n") as stream:
        stream.write(report.markdown)
    return {"job_id": job.job_id, "report": str(output), "receipt": worker.receipt(job.job_id)}


def main():
    parser = argparse.ArgumentParser(description="Procesar copias de apuntes en ShokoWorker, sin red durante el trabajo.")
    parser.add_argument("--folder", type=Path)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--job-id")
    parser.add_argument("--recover", action="store_true")
    args = parser.parse_args()
    settings = WorkerVMSettings()
    try:
        if args.recover:
            result = {"interrupted": WslStudyWorker(settings).recover()}
        elif args.folder and args.out:
            result = asyncio.run(execute(args.folder, args.out, settings, args.job_id))
        else:
            parser.error("indica --folder y --out, o --recover")
        print(json.dumps(result, ensure_ascii=False, indent=2))
    except WorkerError as exc:
        parser.exit(2, f"{exc.code}: {exc}\n")


if __name__ == "__main__":
    main()
