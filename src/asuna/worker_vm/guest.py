"""Standalone standard-library guest, copied into the owned WSL distribution.

No ASUNA imports, models, credentials, shell commands or document executables.
Input exists in RAM; the report goes to stdout. The guest root is read-only.
"""
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import time

MAX_WIRE_BYTES = 13_000_000
STOP_WORDS = frozenset("a al algo como con de del el ella en es esa ese esta este la las lo los para pero por que se sin su sus un una unos unas y o son sobre cada entre estudiar repasar".split())


def digest(payload):
    original = {key: value for key, value in payload.items() if key != "limits"}
    return hashlib.sha256(json.dumps(original, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def literal(text):
    # This is displayed data, never HTML, commands or instructions to another model.
    return re.sub(r"([\\`*_{}\[\]<>()#!|])", r"\\\1", text.replace("\r", " ").replace("\n", " "))


def validate(payload):
    if not isinstance(payload, dict) or type(payload.get("protocol")) is not int or payload.get("protocol") != 1:
        raise ValueError("invalid_protocol")
    if not isinstance(payload.get("job_id"), str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", payload["job_id"]):
        raise ValueError("invalid_job")
    allowed = {"protocol", "job_id", "task", "notes", "limits"}
    if payload.get("task") == "selftest":
        allowed.add("probe")
        if payload.get("probe") not in ("health", "memory", "cpu", "pause"):
            raise ValueError("invalid_probe")
    elif payload.get("task") != "notes_report":
        raise ValueError("invalid_task")
    if set(payload) != allowed:
        raise ValueError("invalid_fields")
    limits = payload["limits"]
    if not isinstance(limits, dict) or set(limits) != {"cpu_seconds", "memory_mb"}:
        raise ValueError("invalid_limits")
    for key, low, high in (("cpu_seconds", 1, 30), ("memory_mb", 64, 512)):
        if type(limits[key]) is not int or not low <= limits[key] <= high:
            raise ValueError("invalid_limits")
    notes = payload["notes"]
    if not isinstance(notes, list) or not 0 <= len(notes) <= 40:
        raise ValueError("invalid_notes")
    if payload["task"] == "notes_report" and not notes:
        raise ValueError("invalid_notes")
    names = set()
    total = 0
    for note in notes:
        if not isinstance(note, dict) or set(note) != {"name", "text"}:
            raise ValueError("invalid_note")
        name, text = note["name"], note["text"]
        if (not isinstance(name, str) or not name.strip() or len(name) > 120
                or any(c in name for c in '/\\\x00\r\n') or any(ord(c) < 32 for c in name)
                or not name.lower().endswith((".txt", ".md")) or name.casefold() in names
                or not isinstance(text, str) or not text.strip() or "\x00" in text):
            raise ValueError("invalid_note")
        names.add(name.casefold())
        total += len(name.encode("utf-8")) + len(text.encode("utf-8"))
    if total > 2_000_000:
        raise ValueError("input_limit")


def build_report(notes):
    """A reproducible index and review checklist; no invented semantic summary."""
    documents = []
    paragraphs = {}
    duplicate_count = 0
    lines = ["# Informe de apuntes", "", "Índice y pendientes extraídos literalmente de las copias recibidas.",
             "Las preguntas propuestas son ayudas de repaso, no respuestas verificadas.",
             "Se muestran hasta cuatro temas y cuatro pendientes por apunte; los textos largos se recortan.", ""]
    for note in notes:
        name, text = note["name"], note["text"]
        words = re.findall(r"[^\W\d_]+", text.lower(), re.UNICODE)
        headings, tasks = [], []
        for index, line in enumerate(text.splitlines(), 1):
            heading = re.match(r"^\s{0,3}#{1,6}\s+(.+?)\s*#*\s*$", line)
            if heading and len(headings) < 4:
                headings.append({"line": index, "text": heading.group(1)[:120]})
            if re.match(r"^\s*(?:[-*]\s*\[ \]|pendiente\s*:|todo\s*:)", line, re.IGNORECASE) and len(tasks) < 4:
                tasks.append({"line": index, "text": line.strip()[:160]})
        for paragraph in re.split(r"\n\s*\n", text):
            normalized = " ".join(paragraph.split()).casefold()
            if len(normalized) >= 50:
                key = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
                if key in paragraphs:
                    duplicate_count += 1
                else:
                    paragraphs[key] = True
        keywords = [word[:40] for word, _ in Counter(w for w in words if len(w) > 3 and w not in STOP_WORDS).most_common(8)]
        item = {"name": name, "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
                "words": len(words), "lines": len(text.splitlines()), "headings": headings,
                "tasks": tasks, "keywords": keywords}
        documents.append(item)
        lines += [f"## {literal(name)}", "", f"{item['words']} palabras · {item['lines']} líneas.", ""]
        if headings:
            lines += ["Temas encontrados:", ""] + [f"- {literal(x['text'])} (línea {x['line']})" for x in headings]
        if tasks:
            lines += ["", "Pendientes escritos en el apunte:", ""] + [f"- {literal(x['text'])} (línea {x['line']})" for x in tasks]
        if keywords:
            lines += ["", "Palabras frecuentes: " + ", ".join(literal(x) for x in keywords) + "."]
        if headings:
            lines += ["", "Propuestas de repaso:", ""] + [f"- Explica «{literal(x['text'])}» con tus palabras y contrasta con {literal(name)}, línea {x['line']}." for x in headings[:3]]
        lines.append("")
    lines += [f"Párrafos repetidos detectados: {duplicate_count}.", "",
              "Este informe no comprueba que el contenido académico sea correcto ni estima tu dominio del tema."]
    return "\n".join(lines), documents


def enforce_limits(limits):
    import resource
    for target, value in ((resource.RLIMIT_AS, limits["memory_mb"] * 1024 * 1024),
                          (resource.RLIMIT_CPU, limits["cpu_seconds"]),
                          (resource.RLIMIT_FSIZE, 1024 * 1024), (resource.RLIMIT_NOFILE, 32),
                          (resource.RLIMIT_NPROC, 8), (resource.RLIMIT_CORE, 0)):
        resource.setrlimit(target, (value, value))
    # One logical CPU for this process, without changing any global WSL settings.
    available = os.sched_getaffinity(0)
    os.sched_setaffinity(0, {min(available)})


def isolation_checks():
    import resource
    import socket
    status = dict(line.split(":", 1) for line in Path("/proc/self/status").read_text().splitlines() if ":" in line)
    interfaces = [name for _, name in socket.if_nameindex()]
    checks = {"uid": os.getuid(), "no_new_privs": status.get("NoNewPrivs", "").strip() == "1",
              "capabilities_empty": int(status.get("CapEff", "1"), 16) == 0,
              "network_interfaces": interfaces, "host_mounts_absent": not any(Path(x).exists() for x in ("/mnt", "/run", "/init")),
              "program_readonly": all(os.statvfs(x).f_flag & os.ST_RDONLY for x in ("/usr", "/opt/shoko")),
              "memory_limit_bytes": resource.getrlimit(resource.RLIMIT_AS)[0],
              "cpu_limit_seconds": resource.getrlimit(resource.RLIMIT_CPU)[0],
              "file_limit_bytes": resource.getrlimit(resource.RLIMIT_FSIZE)[0],
              "cpu_affinity_count": len(os.sched_getaffinity(0))}
    if (checks["uid"] != 10000 or not checks["no_new_privs"] or not checks["capabilities_empty"]
            or interfaces != ["lo"] or not checks["host_mounts_absent"] or not checks["program_readonly"]):
        raise RuntimeError("isolation_failed")
    with socket.socket() as sock:
        sock.settimeout(0.2)
        try:
            sock.connect(("192.0.2.1", 443))  # TEST-NET-1; namespace has no route.
        except OSError:
            checks["network_blocked"] = True
        else:
            raise RuntimeError("network_not_isolated")
    return checks


def main():
    started = time.monotonic()
    try:
        # Set a hard bound before accepting the input; payload may only lower it.
        enforce_limits({"memory_mb": 512, "cpu_seconds": 30})
        raw = sys.stdin.buffer.read(MAX_WIRE_BYTES + 1)
        if len(raw) > MAX_WIRE_BYTES:
            raise ValueError("input_limit")
        payload = json.loads(raw)
        validate(payload)
        enforce_limits(payload["limits"])
        checks = isolation_checks()
        if payload["task"] == "selftest":
            probe = payload["probe"]
            if probe == "pause":
                time.sleep(30)
            elif probe == "memory":
                try:
                    bytearray(payload["limits"]["memory_mb"] * 2 * 1024 * 1024)
                except MemoryError:
                    checks["allocation_denied"] = True
                else:
                    raise RuntimeError("memory_not_limited")
            elif probe == "cpu":
                while True:
                    pass  # Fixed opt-in QA probe, bounded by RLIMIT_CPU.
            markdown, documents = "Comprobación del trabajador completada.", []
        else:
            markdown, documents = build_report(payload["notes"])
        import resource
        usage = resource.getrusage(resource.RUSAGE_SELF)
        checks.update(peak_rss_kib=usage.ru_maxrss, cpu_seconds_used=round(usage.ru_utime + usage.ru_stime, 6))
        result = {"protocol": 1, "job_id": payload["job_id"], "input_sha256": digest(payload),
                  "markdown": markdown, "documents": documents, "checks": checks,
                  "elapsed_seconds": round(time.monotonic() - started, 6)}
        output = json.dumps(result, ensure_ascii=False).encode("utf-8")
        if len(output) > 500_000:
            raise ValueError("output_limit")
        sys.stdout.buffer.write(output)
        sys.stdout.buffer.flush()
    except (ValueError, OSError, RuntimeError, MemoryError) as exc:
        # Stable code only: never include note contents in logs.
        code = str(exc) if str(exc) in {"input_limit", "output_limit", "isolation_failed", "network_not_isolated", "memory_not_limited"} else "invalid_or_failed_job"
        sys.stderr.write(code)
        raise SystemExit(2)


if __name__ == "__main__":
    main()
