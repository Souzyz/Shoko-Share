"""Cancelable parser process. The selected path travels via stdin, not argv."""
import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys

from asuna.config.locations import is_frozen
from asuna.config.pdf import PdfSettings
from asuna.documents.models import PdfDocument, PdfError


async def extract_pdf(path: str, settings: PdfSettings) -> PdfDocument:
    process = None
    try:
        async with asyncio.timeout(settings.extraction_timeout_s):
            executable = Path(sys.executable)
            if executable.name.lower() == "pythonw.exe":
                executable = executable.with_name("python.exe")
            # The console companion has real stdin/stdout even for a GUI build.
            command = [str(executable.with_name("asuna-consola.exe")), "--pdf-worker"] if is_frozen() else [str(executable), "-B", "-m", "asuna.documents.worker"]
            env = {k: v for k, v in os.environ.items() if not k.startswith("ASUNA_") and not any(
                word in k.upper() for word in ("API_KEY", "TOKEN", "MASTER_KEY"))}
            env.update(PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
            process = await asyncio.create_subprocess_exec(*command,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL, env=env, limit=2_000_000,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            payload = json.dumps({"path": str(Path(path).absolute()), "limits": settings.model_dump()}).encode("utf-8") + b"\n"
            process.stdin.write(payload)
            await process.stdin.drain()
            process.stdin.close()
            raw = await process.stdout.readline()
            await process.wait()
            result = json.loads(raw)
            if "error" in result:
                raise PdfError(result["error"])
            pages = result["pages"]
            if not isinstance(pages, list) or not all(isinstance(page, str) for page in pages):
                raise PdfError("invalid")
            methods = result.get("methods", ["text" if page.strip() else "unreadable" for page in pages])
            if (process.returncode != 0 or not isinstance(result.get("name"), str)
                    or not isinstance(pages, list) or not 1 <= len(pages) <= settings.max_pages
                    or not all(isinstance(p, str) for p in pages)
                    or sum(map(len, pages)) > settings.max_text_chars
                    or not isinstance(methods, list) or len(methods) != len(pages)
                    or any(method not in ("text", "ocr", "unreadable") for method in methods)
                    or any((method == "unreadable") != (not page.strip()) for method, page in zip(methods, pages))):
                raise PdfError("invalid")
            return PdfDocument(result["name"][:180], tuple(pages), tuple(methods))
    except TimeoutError:
        raise PdfError("timeout") from None
    except (OSError, ValueError, KeyError, TypeError):
        raise PdfError("invalid") from None
    finally:
        if process is not None and process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            await asyncio.shield(process.wait())
