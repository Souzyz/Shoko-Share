"""Recetas de las entregas 2–4: archivos, navegador, trabajo técnico y tareas
abiertas con planificador.

Mismas reglas que `recipes.py`: todo pasa por `runner.act`, se observa antes
de actuar, se comprueba después y solo se afirma lo comprobado. En las tareas
abiertas el MODELO propone cada paso; el núcleo lo valida, aplica la política
y lo ejecuta, y un «terminado» del modelo no basta: se comprueba (p. ej.
volviendo a ejecutar las pruebas).
"""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import PurePosixPath
from typing import Any, Awaitable, Callable
from urllib.parse import urlsplit

from asuna.hands.models import ActionOutcome, ActionRequest, StepStatus, TaskIntent, SELECTED_WINDOW_APP, uses_selected_window
from asuna.hands.runner import TaskLimit, TaskRunner
from asuna.hands.tools import REGISTRY

_CATEGORIES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("Imágenes", (".jpg", ".jpeg", ".png", ".gif", ".bmp", ".webp", ".heic", ".svg", ".tif", ".tiff")),
    ("Documentos", (".pdf", ".doc", ".docx", ".odt", ".rtf", ".txt", ".md", ".epub")),
    ("Hojas de cálculo", (".xls", ".xlsx", ".csv", ".ods")),
    ("Presentaciones", (".ppt", ".pptx", ".odp", ".key")),
    ("Audio", (".mp3", ".wav", ".flac", ".m4a", ".ogg", ".aac")),
    ("Video", (".mp4", ".mkv", ".avi", ".mov", ".webm", ".wmv")),
    ("Comprimidos", (".zip", ".rar", ".7z", ".tar", ".gz", ".bz2", ".xz")),
    ("Código", (".py", ".js", ".ts", ".html", ".css", ".json", ".java", ".c", ".cpp", ".h", ".cs", ".go",
                ".rs", ".rb", ".php", ".sh", ".ps1", ".sql", ".ipynb", ".yaml", ".yml", ".toml")),
    ("Programas", (".exe", ".msi", ".msix", ".appx")),  # solo se mueven, nunca se ejecutan
)
_SKIP_NAMES = frozenset({"desktop.ini", "thumbs.db"})
_URL_IN_LOG = re.compile(r"https?://(?:localhost|127\.0\.0\.1|\[::1\]):\d{2,5}[^\s\"'<>]*")


def _a(tool: str, purpose: str = "", decided_by: str = "recipe", **params: Any) -> ActionRequest:
    return ActionRequest(tool=tool, params=params, purpose=purpose, decided_by=decided_by)


def category_for(name: str) -> str:
    suffix = PurePosixPath(name.lower()).suffix
    for category, suffixes in _CATEGORIES:
        if suffix in suffixes:
            return category
    return "Otros"


# --- archivos ---------------------------------------------------------------------

async def organize_files(r: TaskRunner, p: dict, claims: list) -> bool:
    listing = await r.act(_a("files.list", "Ver los archivos de la carpeta", workspace=1, path=""),
                          describe="Observando la carpeta")
    if listing.status is not StepStatus.OBSERVED:
        claims.append(("Leer la carpeta elegida", False))
        return False
    if (listing.observation or {}).get("truncated"):
        claims.append(("El listado de esta carpeta está incompleto. Elige una subcarpeta más pequeña; "
                       "no moví archivos para evitar organizar solo una parte sin avisarte", False))
        return False
    entries = (listing.observation or {}).get("entries", [])
    files = [e for e in entries if not e.get("dir") and "/" not in e["path"]
             and not e["path"].startswith(".") and e["path"].casefold() not in _SKIP_NAMES]
    existing_dirs = {e["path"].casefold() for e in entries if e.get("dir")}
    by_date = bool(p.get("by_date"))
    plan: dict[str, list[str]] = {}
    for f in files:
        key = category_for(f["path"])
        if by_date and f.get("mtime"):
            import datetime as _dt

            key = _dt.datetime.fromtimestamp(float(f["mtime"])).strftime("%Y-%m")
        plan.setdefault(key, []).append(f["path"])
    if not plan:
        claims.append(("No había archivos sueltos que organizar en esa carpeta", True))
        return True
    needed = sum(len(names) for names in plan.values()) + sum(
        folder.casefold() not in existing_dirs for folder in plan) + 1
    if len(r.steps) + needed > r.scope.limits.max_steps:
        claims.append((f"Organizar esta carpeta necesita {needed} pasos más y excede el límite de la tarea. "
                       "Elige una carpeta más pequeña o ajusta el límite de Manos; no moví archivos", False))
        return False
    moved, collisions, failed = 0, [], 0
    for folder, names in sorted(plan.items()):
        if folder.casefold() not in existing_dirs:
            made = await r.act(_a("files.mkdir", f"Crear la carpeta {folder}", workspace=1, path=folder),
                               describe=f"Creando {folder}")
            if made.status is not StepStatus.VERIFIED:
                failed += len(names)
                continue
        for name in names:
            out = await r.act(_a("files.move", f"Mover a {folder}", workspace=1, src=name, dst=f"{folder}/{name}"),
                              describe=f"Moviendo archivos a {folder}")
            if out.status is StepStatus.VERIFIED:
                moved += 1
            elif out.error_code == "collision":
                collisions.append(name)
            else:
                failed += 1
    after = await r.act(_a("files.list", "Comprobar la carpeta al terminar", workspace=1, path=""),
                        describe="Comprobando el resultado")
    if after.status is not StepStatus.OBSERVED or (after.observation or {}).get("truncated"):
        claims.append((f"Moví {moved} archivo(s), pero no pude comprobar el listado completo al terminar", False))
        return False
    remaining = {e["path"] for e in (after.observation or {}).get("entries", []) if not e.get("dir")}
    still = [n for names in plan.values() for n in names if n in remaining and n not in collisions]
    total = sum(len(v) for v in plan.values())
    claims.append((f"Moví {moved} de {total} archivos a {len(plan)} carpeta(s) y lo comprobé", moved == total - len(collisions)
                   and not still and failed == 0))
    if collisions:
        claims.append((f"{len(collisions)} archivo(s) no se movieron porque ya existía uno con ese nombre en destino "
                       "(no sobrescribí nada)", True))
    return failed == 0 and not still


async def download(r: TaskRunner, p: dict, claims: list) -> bool:
    params = {"url": p.get("url")}
    if p.get("button"):
        opened = await r.act(_a("browser.open"), describe="Conectando la pestaña de la descarga")
        if opened.status is not StepStatus.VERIFIED:
            claims.append(("Conectar la pestaña de la descarga", False)); return False
        snap = await r.act(_a("browser.snapshot"), describe="Localizando el botón de descarga")
        elements = (snap.observation or {}).get("elements", [])
        matches = [e for e in elements if str(e.get("name", "")).strip().casefold() == p["button"].strip().casefold()
                   and e.get("role") in ("button", "link") and not e.get("disabled")]
        if len(matches) != 1:
            claims.append((f"Encontrar un único botón visible «{_plain(p['button'], 120)}»", False)); return False
        params = {"element": matches[0]["ref"]}
    out = await r.act(_a("browser.download", "Descargar el archivo pedido", **params),
                      describe="Descargando")
    ok = out.status is StepStatus.VERIFIED
    detail = out.detail or {}
    name = _plain(str(detail.get("name") or "el archivo"), 120)
    if ok:
        # Lo comprobado es que el archivo quedó guardado; su contenido no se juzga.
        claims.append((f"Descargué «{name}» ({detail.get('size', 0)} bytes) en la carpeta autorizada y "
                       "registré su huella SHA-256; no lo abrí ni lo ejecuté", True))
    else:
        claims.append(("Descargar el archivo pedido: " + out.summary, False))
    return ok


def _plain(text: str, limit: int) -> str:
    """Texto de fuera (nombres de archivo, títulos) apto para un informe: una
    línea, sin comillas de cita que permitan fingir otra frase del núcleo."""
    return re.sub(r"[\r\n\t«»\"“”]+", " ", text).strip()[:limit]


# --- técnico -------------------------------------------------------------------------

def detect_test_command(entries: list[dict]) -> str | None:
    names = {e["path"].casefold() for e in entries}
    has = lambda n: n in names  # noqa: E731
    if has("package.json"):
        return "npm test --silent"
    if has(".venv") and (has("tests") or has("pyproject.toml") or has("pytest.ini")):
        return r".\.venv\Scripts\python.exe -m pytest -q"
    if has("pytest.ini") or has("conftest.py") or has("tox.ini") or has("pyproject.toml") or has("setup.cfg"):
        return "python -m pytest -q"
    if has("tests") or any(n.startswith("test_") and n.endswith(".py") for n in names):
        return "python -m unittest discover -s tests -v" if has("tests") else "python -m unittest -v"
    if has("cargo.toml"):
        return "cargo test"
    if has("go.mod"):
        return "go test ./..."
    if any(n.endswith((".sln", ".csproj")) for n in names):
        return "dotnet test"
    if has("pom.xml"):
        return "mvn -q test"
    if has("build.gradle") or has("build.gradle.kts"):
        return "gradle test"
    return None


def detect_start_command(entries: list[dict], package_json: str | None) -> tuple[str | None, str | None]:
    """(comando, instalación necesaria)"""
    names = {e["path"].casefold() for e in entries}
    if "package.json" in names:
        scripts = {}
        try:
            scripts = json.loads(package_json or "{}").get("scripts", {}) or {}
        except (json.JSONDecodeError, AttributeError):
            scripts = {}
        needs_install = "node_modules" not in names
        for name in ("dev", "start", "serve", "preview"):
            if name in scripts:
                return f"npm run {name}", ("npm install" if needs_install else None)
        return None, None
    python = r".\.venv\Scripts\python.exe" if ".venv" in names else "python"
    if "manage.py" in names:
        return f"{python} manage.py runserver 127.0.0.1:8000", None
    for name in ("app.py", "main.py", "server.py"):
        if name in names:
            return f"{python} {name}", None
    return None, None


async def _root_listing(r: TaskRunner) -> list[dict]:
    out = await r.act(_a("files.list", "Ver el proyecto", workspace=1, path=""), describe="Observando el proyecto")
    return (out.observation or {}).get("entries", []) if out.status is StepStatus.OBSERVED else []


# La herramienta de pruebas no existe o no arrancó: no hubo pruebas que fallaran.
_MISSING_TOOL = re.compile(
    r"No module named (?:pytest|unittest)|is not recognized as|no se reconoce como|Python was not found|"
    r"No se encontr[oó] Python|Missing script:?\s*\"?test|missing script: test|No \.NET SDKs were found|"
    r"command not found|no such command|could not find a version|Could not find command|"
    r"No se encuentra el comando|The system cannot find the path specified|El sistema no puede encontrar",
    re.IGNORECASE)
_EXIT_NOT_FOUND = frozenset({9009, 127})
_NO_TESTS = re.compile(r"\bRan\s+0\s+tests?\b|\bno tests (?:ran|found|collected)\b|"
                       r"\b0\s+passing\b|\bTest Suites:\s*0\b", re.IGNORECASE)


def test_summary(text: str) -> str:
    """Resumen de una salida de pruebas SOLO con números y palabras fijas: la
    salida es dato no confiable y nunca entra tal cual en el informe."""
    counts: dict[str, int] = {}
    for number, word in re.findall(r"\b(\d{1,6})\s+(passed|failed|errors?|skipped|xfailed|xpassed)\b", text or ""):
        key = "errors" if word.startswith("error") else word
        counts[key] = counts.get(key, 0) + int(number)
    if counts:
        names = {"passed": "pasaron", "failed": "fallaron", "errors": "con error", "skipped": "omitidas",
                 "xfailed": "fallo esperado", "xpassed": "pasaron inesperadamente"}
        return ", ".join(f"{n} {names[k]}" for k, n in counts.items())
    ran = re.search(r"\bRan (\d{1,6}) tests?\b", text or "")
    if ran:
        failed = sum(int(n) for n in re.findall(r"(?:failures|errors)=(\d{1,6})", text or ""))
        return f"{ran.group(1)} ejecutadas, {failed} con fallo o error"
    return ""


async def run_tests(r: TaskRunner, p: dict, claims: list) -> bool:
    entries = await _root_listing(r)
    command = p.get("command") or detect_test_command(entries)
    if not command:
        await r.need_help("No reconocí cómo se ejecutan las pruebas de este proyecto. "
                          "Dime el comando exacto en el chat y vuelve a pedirme la tarea, o detenla.")
        claims.append(("Saber cómo ejecutar las pruebas del proyecto", False))
        return False
    out = await r.act(_a("shell.run", "Ejecutar las pruebas del proyecto", workspace=1, command=command),
                      describe=f"Ejecutando: {command}")
    code = (out.detail or {}).get("exit_code")
    obs = out.observation or {}
    output = (obs.get("stdout", "") or "") + "\n" + (obs.get("stderr", "") or "")
    summary = test_summary(output)
    suffix = f" ({summary})" if summary else ""
    if _NO_TESTS.search(output):
        claims.append((f"El comando ({command}) no ejecutó ninguna prueba. No hay una comprobación del proyecto", False))
        return False
    if out.error_code == "process_failed" and (_MISSING_TOOL.search(output) or code in _EXIT_NOT_FOUND):
        claims.append((f"Ejecutar las pruebas ({command}): la herramienta de pruebas no está disponible o no "
                       "arrancó, así que no hubo pruebas que pasaran o fallaran", False))
        return False
    if out.status is StepStatus.VERIFIED:
        claims.append((f"Ejecuté las pruebas ({command}) y pasaron: código 0{suffix}", True))
        return True
    if out.error_code == "process_failed":
        # La tarea era EJECUTARLAS y leer el resultado: eso sí quedó comprobado.
        claims.append((f"Ejecuté las pruebas ({command}); NO pasaron: terminaron con código {code}{suffix}", True))
        return True
    claims.append((f"Ejecutar las pruebas ({command})", False))
    return False


async def start_app(r: TaskRunner, p: dict, claims: list) -> bool:
    entries = await _root_listing(r)
    package = None
    if any(e["path"].casefold() == "package.json" for e in entries):
        read = await r.act(_a("files.read", "Leer package.json", workspace=1, path="package.json"),
                           describe="Leyendo la configuración del proyecto")
        package = (read.observation or {}).get("text")
    command, install = (p.get("command"), None) if p.get("command") else detect_start_command(entries, package)
    if not command:
        await r.need_help("No reconocí cómo se inicia esta aplicación. Dime el comando para iniciarla "
                          "y vuelve a pedirme la tarea, o detenla.")
        claims.append(("Saber cómo iniciar la aplicación", False))
        return False
    if install:
        # La instalación descarga paquetes: la política pide la decisión del usuario.
        out = await r.act(_a("shell.run", "Instalar dependencias del proyecto", workspace=1, command=install),
                          describe=f"Instalando dependencias ({install})")
        if out.status is not StepStatus.VERIFIED:
            claims.append(("Instalar las dependencias del proyecto", False))
            return False
        claims.append(("Instalé las dependencias del proyecto (con tu permiso)", True))
    started = await r.act(_a("shell.start_service", "Iniciar la aplicación", workspace=1, command=command,
                             log_regex=_URL_IN_LOG.pattern), describe=f"Iniciando: {command}")
    obs = started.observation or {}
    if started.status is StepStatus.FAILED:
        claims.append((f"Iniciar la aplicación ({command}); el proceso terminó al arrancar", False))
        return False
    match = _URL_IN_LOG.search(obs.get("log", "") or "")
    raw = match.group(0).rstrip(".,)") if match else (obs.get("url") or (f"http://127.0.0.1:{obs['port']}/" if obs.get("port") else None))
    parts = urlsplit(raw) if raw else None
    if not parts or not parts.port:
        claims.append((f"Inicié la aplicación ({command}), pero no encontré en su salida la dirección local", False))
        return False
    # Solo el origen: la ruta sale de la salida del programa (dato no confiable).
    url = f"{parts.scheme}://{parts.hostname}:{parts.port}/"
    check = await r.act(_a("http.check", "Comprobar que la aplicación responde", url=url),
                        describe="Comprobando que responde")
    status = (check.observation or {}).get("status")
    answered = isinstance(status, int) and status < 400
    # ¿Ese puerto lo escucha el proceso que inicié? Otro programa del usuario podría
    # estar usando ya el mismo puerto y ser él quien responde.
    service_id = obs.get("service")
    owned: bool | None = None
    if answered and service_id:
        info = await r.act(_a("shell.service_info", "Comprobar que el puerto es del proceso iniciado",
                              service=service_id), describe="Comprobando de quién es el puerto")
        seen = info.observation or {}
        if seen.get("ports_observed"):
            owned = parts.port in (seen.get("listening_ports") or ())
        if seen.get("running") is False:
            owned = False
    if answered and owned:
        claims.append((f"La aplicación que inicié responde en {url} (HTTP {status}) y ese puerto es de su proceso", True))
    elif answered and owned is False:
        claims.append((f"{url} responde (HTTP {status}), pero no lo sirve el proceso que inicié: quizá otro "
                       "programa ya usaba ese puerto", False))
    elif answered:
        claims.append((f"{url} responde (HTTP {status}), pero no pude comprobar que ese puerto sea del proceso "
                       "que inicié", False))
    else:
        claims.append((f"La aplicación responde en {url}", False))
    ok = bool(answered and owned)
    if ok and "browser" in r.scope.routes:
        view = await r.act(_a("browser.open", "Abrir la aplicación en el navegador de Shoko", url=url),
                           describe="Abriéndola en el navegador de Shoko")
        if view.status is StepStatus.VERIFIED:
            claims.append(("La abrí en el navegador de Shoko", True))
        else:
            # La vista es un extra: su fallo no invalida la aplicación comprobada.
            claims.append((f"No confirmé que se abriera en el navegador de Shoko; puedes abrir {url} tú", True))
    return ok


async def open_project(r: TaskRunner, p: dict, claims: list) -> bool:
    root = r.scope.workspaces[0].root if r.scope.workspaces else None
    app = "explorer" if p.get("app") == "explorer" else "vscode"
    out = await r.act(_a("desktop.open_app", "Abrir la carpeta elegida", app=app, folder=root),
                      describe="Abriendo la carpeta elegida")
    if out.status is not StepStatus.VERIFIED:
        claims.append(("Abrir la ventana de la carpeta elegida", False))
        return False
    label = (out.observation or {}).get("window")
    checked = await r.act(_a("desktop.check_folder", window=label, workspace=1),
                          describe="Comprobando la carpeta mostrada")
    ok = checked.status is StepStatus.VERIFIED
    claims.append(("Abrí la carpeta elegida en " + ("el Explorador" if app == "explorer" else "Visual Studio Code")
                   + " y comprobé su ruta", ok))
    return ok


# --- tareas abiertas con planificador ---------------------------------------------------

def _short(params: dict) -> dict:
    out = {}
    for k, v in params.items():
        out[k] = (v[:120] + "…") if isinstance(v, str) and len(v) > 120 else v
    return out


def _forget_reads(seen: set[str], route: str | None = None) -> None:
    for key in tuple(seen):
        spec = REGISTRY.get(json.loads(key)[0])
        if spec is not None and spec.read_only and (route is None or spec.route == route):
            seen.discard(key)


def _refresh_after_help(r: TaskRunner, seen: set[str]) -> dict:
    # Human intervention can change controls without an agent action. Preserve
    # failed mutations in the duplicate guard, but let read-only observations run again.
    _forget_reads(seen)
    r.ctx.snapshots.clear()
    r.ctx.web = None
    r.ctx.captures.clear()
    return {}


async def model_loop(r: TaskRunner, goal: str, planner, claims: list, *, initial_obs: dict | None = None,
                     verify: Callable[[], Awaitable[bool]] | None = None, max_iter: int | None = None,
                     completion_app: str = "", completion_checks: tuple = ()) -> bool | None:
    if planner is None:
        claims.append(("Esta tarea necesita el planificador con modelo, que no está disponible", False))
        return False
    # A general step can follow a deterministic recipe (e.g. open_app). Keep
    # its verified work so the model does not open a second copy of the app.
    history: list[dict] = [{"tool": s.tool, "params": _short(s.params), "status": s.status.value,
                           "summary": s.summary, "error": s.error_code} for s in r.steps]
    obs = initial_obs or {"opened_app_windows": [
        {"app": app, "window": label} for app, labels in r.ctx.app_windows.items() for label in sorted(labels)]}
    invalid = 0
    repeats = 0
    seen: set[str] = set()
    last_obs: dict = dict(obs)
    feedback = None
    effects: list[ActionOutcome] = []
    work = None
    if getattr(planner, "work_planning", False):
        await r.wait_running()
        r.check_limits()
        r._set_current("Organizando los pasos de la tarea")
        try:
            work = await asyncio.wait_for(planner.make_work_plan(goal), timeout=max(1.0, r.remaining_s()))
        except asyncio.TimeoutError:
            raise TaskLimit("time") from None
        r.check_limits()
    # The reviewed task budget already limits actual actions and elapsed time.
    # Allow bounded corrections between actions without a hidden 30-call ceiling.
    iteration_limit = max_iter if max_iter is not None else 2 * r.scope.limits.max_steps
    for _ in range(iteration_limit):
        was_paused = not r.control.running.is_set()
        await r.wait_running()
        if was_paused:
            obs = _refresh_after_help(r, seen)
            last_obs, feedback = obs, "human_resumed"
        r.check_limits()  # parada, pasos y tiempo también entre llamadas al modelo
        r._set_current("Pensando el siguiente paso")
        if work is not None:
            work.observe(obs, [c.model_dump() for c in completion_checks])
        try:
            decision = await asyncio.wait_for(
                planner.next_action(goal=goal, scope=r.scope, history=history, observation=obs, feedback=feedback,
                                    **({"work": work} if work is not None else {}),
                                    **({"window_access": [{"window": label, "mode": "named_controls"}
                                        for label, window in r.ctx.windows.items()
                                        if any(grant.matches(window) for grant in r.scope.input_windows)]}
                                       if r.scope.input_windows else {}),
                                    **({"completion_checks": [c.model_dump() for c in completion_checks]}
                                       if completion_checks else {})),
                timeout=max(1.0, r.remaining_s()))
        except asyncio.TimeoutError:
            raise TaskLimit("time") from None
        if decision.kind == "invalid":
            invalid += 1
            if invalid >= 3:
                if not await r.need_help("El planificador no está proponiendo pasos válidos para esta tarea. "
                                         "Pulsa «Continuar» para que lo intente de nuevo, o detén la tarea."):
                    return False
                invalid = 0
                obs = _refresh_after_help(r, seen)
                last_obs, feedback = obs, "human_resumed"
                continue
            obs, feedback = last_obs, "invalid_action"
            continue
        invalid = 0
        if work is not None and type(decision.focus_index) is int and 0 <= decision.focus_index < len(work.subgoals):
            work.focus_index = decision.focus_index  # A fallible hint, never completion evidence.
        if decision.kind == "need_help":
            question = decision.question.strip() or "Necesito una indicación tuya para seguir."
            if not await r.need_help(f"El planificador pregunta: «{question[:300]}». Pulsa «Continuar» cuando "
                                     "lo hayas resuelto, o detén la tarea."):
                return False
            obs = _refresh_after_help(r, seen)
            last_obs, feedback = obs, "human_resumed"
            continue
        if decision.kind == "done":
            if completion_checks:
                from asuna.hands.completion import verify_checks
                results = await verify_checks(r, completion_app, completion_checks)
                claims.extend(results)
                if all(ok for _, ok in results):
                    claims.append(("Se cumplieron las condiciones de cierre mostradas en la propuesta", True))
                    return True
                return None  # Do not report a failed action from a missing final observation.
            if verify is not None:
                if await verify():
                    return True  # quien pasa `verify` escribe lo comprobado
                history.append({"tool": "task.done", "status": "rejected", "summary": "independent check failed"})
                obs, feedback = last_obs, "verification_failed"
                continue
            verified = [e for e in effects if e.status is StepStatus.VERIFIED]
            doubtful = [e for e in effects if e.status in (StepStatus.UNCERTAIN, StepStatus.FAILED,
                                                           StepStatus.BLOCKED)]
            for e in verified[-5:]:
                claims.append((e.summary.rstrip("."), True))
            if not verified:
                claims.append(("El planificador dio la tarea por terminada sin pasos con efecto comprobados", False))
            if doubtful:
                claims.append((f"{len(doubtful)} paso(s) quedaron sin comprobar, fallaron o no se permitieron", False))
            # Que el modelo diga «terminado» no comprueba el objetivo: sin una
            # comprobación independiente, el resultado queda incierto.
            claims.append(("Que el objetivo completo quedó cumplido: el planificador lo dio por terminado y "
                           "no tengo una comprobación independiente del resultado", False))
            return None
        action = decision.action
        key = json.dumps([action.tool, action.params], sort_keys=True, ensure_ascii=False, default=str)
        if key in seen:
            # Una lectura ya hecha, o una acción que ya falló, sin que nada
            # cambiara desde entonces: no se repite (ni gasta pasos).
            repeats += 1
            if repeats >= 4:
                if not await r.need_help("El planificador se quedó repitiendo pasos que ya hizo sin avanzar. "
                                         "Pulsa «Continuar» para que lo intente de otra forma, o detén la tarea."):
                    return False
                repeats = 0
                obs = _refresh_after_help(r, seen)
                last_obs, feedback = obs, "human_resumed"
                continue
            obs, feedback = last_obs, "duplicate_action"
            continue
        repeats = 0
        target = None
        label = action.params.get("window")
        snapshot = r.ctx.snapshots.get(label) if isinstance(label, str) else None
        if snapshot is not None:
            element = next((e for e in snapshot.elements if e.ref == action.params.get("element")), None)
            if element is not None and not element.is_password:
                target = {"role": element.role, "name": element.name[:80]}
        out = await r.act(action)
        feedback = None
        if action.tool == "desktop.read" and out.status is StepStatus.OBSERVED:
            # A field read replaces the planner's current full-tree observation.
            # It must be able to get that tree again; consecutive identical
            # reads and previously failed effects remain subject to the guard.
            seen = {key for key in seen if json.loads(key)[0] != "desktop.snapshot"}
        if out.status is StepStatus.OBSERVED or out.status in (StepStatus.FAILED, StepStatus.BLOCKED):
            seen.add(key)
        else:
            seen.clear()  # hubo un efecto: lo observado puede haber cambiado
        if out.error_code in ("target_gone", "target_changed", "navigation_changed"):
            tool_spec = REGISTRY.get(action.tool)
            if tool_spec is not None and tool_spec.route in ("desktop", "browser"):
                # A real stale-target failure is evidence that the interface
                # changed. Permit a fresh read without retrying the failed effect.
                _forget_reads(seen, tool_spec.route)
                feedback = "target_changed"
                if tool_spec.route == "desktop":
                    if isinstance(label, str):
                        r.ctx.snapshots.pop(label, None)
                    r.ctx.captures.clear()
                else:
                    r.ctx.web = None
        if not (out.status is StepStatus.OBSERVED):
            effects.append(out)
        history.append({"tool": action.tool, "params": _short(action.params), "status": out.status.value,
                        "summary": out.summary, "error": out.error_code,
                        **({"target": target} if target is not None else {})})
        obs = out.observation or {"status": out.status.value, "summary": out.summary, "error": out.error_code}
        last_obs = obs
    claims.append(("Terminar dentro del máximo de pasos del planificador", False))
    return False


async def fix_project(r: TaskRunner, p: dict, claims: list, planner) -> bool:
    entries = await _root_listing(r)
    command = p.get("command") or detect_test_command(entries)
    initial: dict[str, Any] = {"entries": entries[:80]}
    if command:
        first = await r.act(_a("shell.run", "Ejecutar las pruebas para ver el error", workspace=1, command=command),
                            describe="Reproduciendo el error")
        initial = {"test_command": command, "project_files": entries[:80], **(first.observation or {})}
        output = "\n".join(str(initial.get(k) or "") for k in ("stdout", "stderr"))
        if _NO_TESTS.search(output) or _MISSING_TOOL.search(output):
            claims.append(("La herramienta de pruebas no está disponible o no encontró pruebas. "
                           "Necesito una comprobación ejecutable antes de corregir el proyecto", False))
            return False
        if first.status is StepStatus.VERIFIED:
            claims.append((f"Las pruebas ya pasaban antes de tocar nada ({command})", True))
            return True
        if first.error_code == "process_failed":
            r.expected_failure()  # reproducir el error era el objetivo de ese paso

    async def verify() -> bool:
        if not command:
            return False
        again = await r.act(_a("shell.run", "Volver a ejecutar las pruebas para comprobar", workspace=1,
                               command=command, decided_by="core"), describe="Comprobando con las pruebas")
        output = "\n".join(str((again.observation or {}).get(k) or "") for k in ("stdout", "stderr"))
        return again.status is StepStatus.VERIFIED and not _NO_TESTS.search(output)

    goal = (p.get("goal") or "") + "\nFix the failing tests by editing project files (read them first; code.edit "
    goal += ("replaces an exact snippet). Keep el usuario's other changes. The tests and their configuration are "
             "read-only: fix the code, not the tests. Finish with task.done when you believe tests pass.")
    if command and planner is not None and hasattr(planner, "propose_edit"):
        # Primero, edición enfocada: el núcleo reúne el fallo y los archivos de
        # código implicados y el modelo SOLO propone una edición estructurada;
        # se aplica con la misma política y se comprueba con las pruebas.
        failure = "\n".join(str(initial.get(k) or "") for k in ("stdout", "stderr"))
        fixed = await _focused_fix(r, planner, p.get("goal") or r.goal, command, failure, entries, verify)
        if fixed:
            edits = [s for s in r.steps if s.tool == "code.edit" and s.status is StepStatus.VERIFIED]
            claims.append((f"Volví a ejecutar las pruebas por mi cuenta ({command}) y pasan después de "
                           f"{len(edits)} edición(es) de código", True))
            return True
    ok = await model_loop(r, goal, planner, claims, initial_obs=initial, verify=verify if command else None)
    if not command:
        claims.append(("No encontré cómo ejecutar las pruebas del proyecto, así que el arreglo no quedó "
                       "comprobado", False))
        return ok
    if ok:
        edits = [s for s in r.steps if s.tool in ("code.edit", "files.write") and s.status is StepStatus.VERIFIED]
        claims.append((f"Volví a ejecutar las pruebas por mi cuenta ({command}) y pasan después de "
                       f"{len(edits)} edición(es) de código", True))
        # Las pruebas no se pueden editar por la ruta de archivos; un comando del
        # planificador sí podría tocarlas, así que eso se dice.
        own = [s for s in r.steps if s.decided_by == "model" and s.tool in ("shell.run", "shell.start_service")
               and s.params.get("command") != command and s.attempted]
        if own:
            claims.append((f"Que las pruebas no se modificaran: el planificador ejecutó {len(own)} comando(s) "
                           "propios y no puedo garantizar que no las tocaran", False))
    return ok


_SOURCE_EXT = (".py", ".js", ".mjs", ".ts", ".tsx", ".jsx", ".go", ".rs", ".java", ".cs", ".rb", ".php", ".c",
               ".cpp", ".h")
_TRACE_FILE = re.compile(r"""(?:File\s+"|at\s+|\(|^|\s)([\w:./\\-]+\.(?:py|js|mjs|ts|tsx|jsx|go|rs|java|cs|rb|php|c|cpp|h))\b""",
                         re.MULTILINE)


def _relative_to_workspace(raw: str, root: str) -> str | None:
    """Ruta de un archivo citado en una traza → relativa al espacio, o None."""
    path = raw.replace("\\", "/")
    base = root.replace("\\", "/").rstrip("/") + "/"
    if path.casefold().startswith(base.casefold()):
        return path[len(base):]
    if ":" in path or path.startswith("/"):
        return None  # fuera del espacio (p. ej. la biblioteca estándar)
    return path.removeprefix("./")


async def _source_candidates(r: TaskRunner, failure: str, entries: list[dict]) -> list[str]:
    """Localiza código también en src/lib, con un presupuesto pequeño de lecturas."""
    from asuna.hands.policy import read_only_path
    from asuna.hands.sensitive import is_secret_file

    root = r.scope.workspaces[0].root if r.scope.workspaces else ""
    cited = re.findall(r'File\s+"([^"\r\n]+)"', failure)
    cited.extend(m.group(1) for m in _TRACE_FILE.finditer(failure))
    candidates = []
    for raw in cited:
        rel = _relative_to_workspace(raw, root)
        if rel and rel.endswith(_SOURCE_EXT) and not read_only_path(r.scope, rel) and rel not in candidates:
            candidates.append(rel)
    if candidates:
        return candidates[:8]
    skip = {"node_modules", "vendor", "dist", "build", "__pycache__", "venv", "env", "coverage", "target"}
    queue = [("", entries, 0)]
    reads = 0
    while queue and len(candidates) < 8:
        parent, children, depth = queue.pop(0)
        for entry in children:
            rel = entry["path"].replace("\\", "/")
            name = rel.rsplit("/", 1)[-1]
            if name.startswith(".") or name.casefold() in skip or is_secret_file(rel) or read_only_path(r.scope, rel):
                continue
            if not entry.get("dir") and rel.endswith(_SOURCE_EXT):
                if rel not in candidates:
                    candidates.append(rel)
                continue
            if entry.get("dir") and depth < 3 and reads < 8 and len(r.steps) + 10 < r.scope.limits.max_steps:
                listing = await r.act(_a("files.list", "Localizar el código del proyecto", workspace=1, path=rel),
                                      describe=f"Buscando código en {rel}")
                reads += 1
                if listing.status is StepStatus.OBSERVED:
                    queue.append((rel, (listing.observation or {}).get("entries", []), depth + 1))
    return candidates[:8]


async def _focused_fix(r: TaskRunner, planner, goal: str, command: str, failure: str,
                       entries: list[dict], verify: Callable[[], Awaitable[bool]], attempts: int = 3) -> bool:
    """Hasta `attempts` ediciones enfocadas, cada una comprobada con las pruebas."""
    # Candidatos: archivos de código citados en el fallo y, si no hay, los de
    # código de la raíz y sus paquetes; nunca pruebas ni su configuración.
    candidates = await _source_candidates(r, failure, entries)
    files: dict[str, str] = {}
    for rel in candidates[:5]:
        out = await r.act(_a("files.read", "Leer el código implicado en el fallo", workspace=1, path=rel),
                          describe=f"Leyendo {rel}")
        text = (out.observation or {}).get("text")
        if out.status is StepStatus.OBSERVED and isinstance(text, str) and not (out.observation or {}).get("truncated"):
            files[rel] = text
    previous: list[dict] = []
    for _ in range(attempts):
        if not files:
            return False
        r.check_limits()
        r._set_current("Pensando la corrección")
        try:
            edit = await asyncio.wait_for(planner.propose_edit(goal=goal, failure=failure, files=files,
                                                               previous=previous),
                                          timeout=max(1.0, r.remaining_s()))
        except asyncio.TimeoutError:
            raise TaskLimit("time") from None
        if edit is None:
            return False
        out = await r.act(_a("code.edit", "Corregir el código", decided_by="model", workspace=1, **edit),
                          describe=f"Editando {edit['path']}")
        if out.status is not StepStatus.VERIFIED:
            previous.append({"path": edit["path"], "result": out.summary[:200]})
            continue
        if await verify():
            return True
        # La edición se aplicó pero las pruebas siguen fallando: se relee y se
        # informa al modelo (la edición queda; «deshaz» la puede revertir).
        again = await r.act(_a("files.read", "Releer tras la edición", workspace=1, path=edit["path"]),
                            describe=f"Releyendo {edit['path']}")
        if isinstance((again.observation or {}).get("text"), str):
            files[edit["path"]] = again.observation["text"]
        last = next((s for s in reversed(r.steps) if s.tool == "shell.run"), None)
        previous.append({"path": edit["path"], "result": "applied, but the tests still fail"})
        if last is not None:
            failure = "\n".join(str((last.detail or {}).get(k) or "") for k in ("stdout_tail", "stderr_tail"))
    return False


async def revert(r: TaskRunner, p: dict, claims: list) -> bool:
    """Deshace, en orden inverso, movimientos y ediciones COMPROBADOS de otra
    tarea. Antes de cada paso comprueba que el objeto sigue siendo el mismo
    (identidad del archivo o huella del contenido); si algo cambió desde
    entonces, no lo toca y lo informa."""
    items = list(p.get("items") or [])
    undone = 0  # deshechos y comprobados
    untouched = 0  # no coincidían (otro objeto, otro contenido o ya no estaban): no se tocaron
    unclear = 0  # se intentó deshacer y el resultado no quedó comprobado
    impossible = 0  # no hay con qué deshacerlo (sin contenido anterior guardado)
    for item in reversed(items):
        if item.get("kind") == "move":
            check = await r.act(_a("files.check_move", "Comprobar que es el mismo archivo que moví", workspace=1,
                                   src=item["src"], dst=item["dst"], file_id=item["file_id"],
                                   size=int(item.get("size", 0)), is_dir=bool(item.get("is_dir"))),
                                describe="Comprobando antes de deshacer")
            if (check.observation or {}).get("verdict") != "done":
                untouched += 1  # ya no está donde lo dejé o es otro objeto: no se toca
                continue
            out = await r.act(_a("files.move", "Devolver el archivo a su lugar", workspace=1,
                                 src=item["dst"], dst=item["src"]), describe="Deshaciendo movimientos")
        elif item.get("kind") == "edit" and item.get("original") is not None:
            out = await r.act(_a("files.write", "Restaurar el contenido anterior", workspace=1,
                                 path=item["path"], text=item["original"], expected_sha256=item["new_sha256"]),
                              describe="Deshaciendo ediciones")
        else:
            impossible += 1
            continue
        if out.status is StepStatus.VERIFIED:
            undone += 1
        elif out.attempted or out.status is StepStatus.UNCERTAIN:
            unclear += 1
        else:
            untouched += 1  # colisión o el archivo cambió después: no se pisó
    if undone:
        claims.append((f"Deshice {undone} de {len(items)} cambio(s) y lo comprobé", True))
    if untouched:
        claims.append((f"No toqué {untouched} cambio(s) porque el archivo ya no coincidía con lo que dejé "
                       "(otro contenido, otro objeto o ya no estaba)", True))
    if unclear:
        claims.append((f"Intenté deshacer {unclear} cambio(s) y no pude comprobar el resultado", False))
    if impossible:
        claims.append((f"{impossible} cambio(s) no se pueden deshacer: no guardé su contenido anterior", True))
    created = p.get("created_dirs") or []
    if created:
        claims.append((f"Las {len(created)} carpeta(s) que creó la tarea siguen ahí; no las borro sin que "
                       "me lo pidas", True))
    return undone == len(items)


async def run(r: TaskRunner, intent: TaskIntent, p: dict, claims: list, planner) -> bool | None:
    if intent is TaskIntent.RESEARCH_WEB:
        from asuna.hands.research import research_web
        return await research_web(r, p, claims, planner)
    if intent is TaskIntent.READ_FILE:
        from asuna.hands.file_observation import read_file
        return await read_file(r, p, claims)
    if intent is TaskIntent.SPOTIFY:
        from asuna.hands.spotify_tasks import spotify_task
        return await spotify_task(r, p, claims)
    if intent in (TaskIntent.BROWSER_TABS, TaskIntent.ATTACH_FILE):
        from asuna.hands.browser_tasks import tab_action, attach_file
        return await (tab_action(r, p, claims) if intent is TaskIntent.BROWSER_TABS else attach_file(r, p, claims))
    if intent is TaskIntent.REVERT:
        return await revert(r, p, claims)
    if intent is TaskIntent.ORGANIZE_FILES:
        return await organize_files(r, p, claims)
    if intent is TaskIntent.DOWNLOAD:
        return await download(r, p, claims)
    if intent is TaskIntent.RUN_TESTS:
        return await run_tests(r, p, claims)
    if intent is TaskIntent.RUN_COMMAND and p.get("command"):
        out = await r.act(_a("shell.run", "Ejecutar el comando pedido", workspace=1, command=p["command"]),
                          describe=f"Ejecutando: {p['command']}")
        code = (out.detail or {}).get("exit_code")
        claims.append((f"Ejecuté «{p['command']}» (código {code})", out.status is StepStatus.VERIFIED))
        return out.status is StepStatus.VERIFIED
    if intent is TaskIntent.START_APP_SERVER:
        return await start_app(r, p, claims)
    if intent in (TaskIntent.OPEN_PROJECT, TaskIntent.OPEN_FOLDER):
        return await open_project(r, p, claims)
    if intent is TaskIntent.FIX_PROJECT:
        return await fix_project(r, {**p, "goal": p.get("goal") or r.goal}, claims, planner)
    if intent is TaskIntent.FILL_FORM and p.get("fields"):
        from asuna.hands.forms import fill_form
        return await fill_form(r, p, claims)
    # FILE_OPERATION, FILL_FORM, GENERAL, RUN_COMMAND sin comando: planificador.
    from asuna.hands.completion import parse_checks
    app = p.get("app", "")
    if intent is TaskIntent.GENERAL and uses_selected_window(p):
        from asuna.hands.window_control import locate_control_window
        if not await locate_control_window(r, p):
            claims.append(("La ventana autorizada cambió o ya no está disponible; no actué sobre otra", False))
            return False
        app = SELECTED_WINDOW_APP
    checks = parse_checks(p.get("completion_checks"), r.goal, app) if intent is TaskIntent.GENERAL else ()
    return await model_loop(r, r.goal, planner, claims, completion_app=app, completion_checks=checks)
