"""Inspección del empaquetado Windows de ASUNA (C10.6). Solo lectura del
build (lanza los ejecutables únicamente con --version/--help, de forma no
interactiva, con LOCALAPPDATA/APPDATA apuntando a carpetas desechables para
demostrar que NO se crea nada).

Comprueba:
1. Presencia de `ASUNA.exe` y `asuna-consola.exe` en el onedir.
2. AUSENCIA de archivos prohibidos por NOMBRE: `.env`, claves, bases
   SQLite/WAL/SHM, logs, `data/`, backups, cachés, pruebas o datos
   personales.
3. CONTENIDO sin credenciales: escaneo de todos los archivos del onedir y de
   las fuentes RASTREADAS del repositorio buscando marcadores de claves
   privadas (PEM) y patrones plausibles de tokens (OpenAI/AWS/GitHub/Slack).
   Solo se admiten excepciones EXPLÍCITAS y probadas (el bundle público
   certifi/cacert.pem por nombre; las trampas deliberadas de los tests de
   privacidad por contenido). El reporte dice archivo y categoría; JAMÁS
   imprime el contenido detectado.
4. Icono realmente embebido en ambos ejecutables (los bytes del frame PNG de
   256 px del asuna.ico canónico aparecen en los recursos del PE).
5. `asuna-consola.exe --version` reporta la MISMA versión que el repositorio
   y `--help` sale limpio; `ASUNA.exe --version/--help` salen 0 sin abrir
   interfaz; nada escribe en LOCALAPPDATA/APPDATA desechables ni en el
   onedir. Lo mismo desde una COPIA en una ruta con espacios y Unicode.
6. Sin procesos hijos huérfanos al terminar.
7. VERSIONES diferenciadas y honestas: la CLI observable (salida real de
   `asuna-consola.exe --version`), la versión PE de ambos ejecutables (leída
   del recurso VS_VERSION_INFO; `ASUNA.exe` es console=False y su `print` no
   es visible) y la versión visible de la UI (tooltip de bandeja, verificado
   estáticamente en la fuente y por la suite).

Uso:  python packaging/verificar_build.py [--dist <onedir>] [--sin-lanzar]
"""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent

# Patrones PROHIBIDOS en el artefacto (nombres, sin importar mayúsculas).
FORBIDDEN_FILE_PATTERNS = (
    ".env",
    ".env.*",
    "*.sqlite",
    "*.sqlite3",
    "*.db",
    "*-wal",
    "*-shm",
    "*.wal",
    "*.shm",
    "*.log",
    "*.key",
    "*.pem",
    "cli_session",
    "conftest.py",
    "test_*.py",
)
FORBIDDEN_DIR_NAMES = (
    "data",
    "backups",
    "logs",
    "tests",
    "__pycache__",
    ".git",
    ".venv",
)

# La Persona de FÁBRICA sí viaja (defaults inertes del paquete); la persona
# REAL del usuario vive en LOCALAPPDATA y jamás debe aparecer aquí.
ALLOWED_PERSONA_SUFFIX = ("asuna", "persona", "factory")

# Marcadores de claves privadas y patrones PLAUSIBLES de credenciales. El
# reporte solo dice archivo y categoría: el contenido jamás se imprime.
CREDENTIAL_PATTERNS: tuple[tuple[str, "re.Pattern[bytes]"], ...] = (
    (
        "clave-privada-pem",
        re.compile(rb"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
    ),
    ("token-openai", re.compile(rb"sk-[A-Za-z0-9_\-]{20,}")),
    ("token-aws", re.compile(rb"AKIA[0-9A-Z]{16}")),
    ("token-github", re.compile(rb"ghp_[A-Za-z0-9]{36}")),
    ("token-slack", re.compile(rb"xox[baprs]-[A-Za-z0-9\-]{10,}")),
)

# Excepciones EXPLÍCITAS del escaneo de contenido en fuentes rastreadas:
# (ruta posix relativa, categoría). Son las TRAMPAS deliberadas de los tests
# de privacidad/redacción, que existen precisamente para probar que ASUNA
# jamás muestra una credencial. Nada más está exento.
EXCEPCIONES_CONTENIDO = {
    ("tests/test_memory_privacy.py", "token-openai"),
    ("tests/test_working_memory.py", "token-openai"),
}

# Excepciones EXPLÍCITAS del escaneo de contenido en el ONEDIR: el stack TLS
# de Qt (wheel oficial fijada PySide6==6.11.1) embebe los marcadores
# "BEGIN/END ... PRIVATE KEY" como CONSTANTES de su parser PEM (código que
# LEE claves, no que las contiene). Nada más está exento.
EXCEPCIONES_CONTENIDO_DIST = {
    ("_internal/PySide6/Qt6Network.dll", "clave-privada-pem"),
    ("_internal/PySide6/plugins/tls/qopensslbackend.dll", "clave-privada-pem"),
    ("_internal/PySide6/plugins/tls/qschannelbackend.dll", "clave-privada-pem"),
}


def credenciales_en_dist(relativa: str, data: bytes) -> list[str]:
    """Problemas de credenciales de un archivo del onedir, aplicando SOLO las
    excepciones explícitas de dist. PURA."""
    return [
        problema_credencial(relativa, categoria)
        for categoria in escanear_credenciales(data)
        if (relativa, categoria) not in EXCEPCIONES_CONTENIDO_DIST
    ]


def escanear_credenciales(data: bytes) -> list[str]:
    """Categorías de credenciales plausibles encontradas en `data`. PURA; no
    devuelve el contenido, solo las categorías."""
    return [
        categoria
        for categoria, patron in CREDENTIAL_PATTERNS
        if patron.search(data)
    ]


def problema_credencial(relativa: str, categoria: str) -> str:
    """Mensaje SEGURO del hallazgo: archivo y categoría, nunca el secreto."""
    return f"{relativa}: posible {categoria} (contenido no mostrado)"


def inspeccionar_fuentes(repo: Path) -> list[str]:
    """Escanea el CONTENIDO de las fuentes rastreadas por git en busca de
    credenciales, respetando solo las excepciones explícitas."""
    listado = subprocess.run(
        ["git", "-C", str(repo), "ls-files", "-z"],
        capture_output=True,
        check=True,
        timeout=120,
    ).stdout
    problemas: list[str] = []
    for cruda in listado.split(b"\0"):
        if not cruda:
            continue
        relativa = cruda.decode("utf-8", errors="replace")
        path = repo / relativa
        if not path.is_file():
            continue
        for categoria in escanear_credenciales(path.read_bytes()):
            if (relativa, categoria) in EXCEPCIONES_CONTENIDO:
                continue
            problemas.append(problema_credencial(relativa, categoria))
    return problemas


def version_pe(data: bytes) -> str | None:
    """Versión de producto del recurso VS_VERSION_INFO de un PE, leída de los
    bytes (UTF-16LE tras el marcador ProductVersion). None si no existe."""
    marker = "ProductVersion".encode("utf-16-le")
    idx = data.find(marker)
    if idx < 0:
        return None
    ventana = data[idx + len(marker) : idx + len(marker) + 80]
    texto = ventana.decode("utf-16-le", errors="ignore")
    match = re.search(r"\d+\.\d+\.\d+", texto)
    return match.group(0) if match else None


def tooltip_ui_versionado(repo: Path) -> bool:
    """Verificación ESTÁTICA de la versión visible en la UI: el tooltip de la
    bandeja se construye desde asuna.__version__ (la suite lo prueba en
    runtime; aquí se comprueba la fuente rastreada). El texto incluye el
    gesto de cierre real (MC bandeja tras el diagnóstico C10.7)."""
    fuente = (
        repo / "src" / "asuna" / "interfaces" / "desktop" / "app.py"
    ).read_text(encoding="utf-8")
    # Checkpoint visible Shoko: el tooltip nombra al personaje desde la
    # constante única de identidad; la versión sigue siendo asuna.__version__.
    return (
        'setToolTip(f"{NOMBRE_PERSONAJE} {__version__} · clic derecho para cerrar")'
        in fuente
        and "from asuna.identidad import NOMBRE_PERSONAJE" in fuente
    )


def es_prohibido(path: Path, dist_root: Path) -> str | None:
    """Clasifica una ruta del artefacto. Devuelve el motivo si está prohibida,
    None si es aceptable. PURA: no toca el disco.

    Única excepción de `*.pem`: `certifi/cacert.pem`, el bundle PÚBLICO de
    certificados raíz que distribuye la librería certifi (imprescindible para
    TLS). No contiene claves privadas; cualquier otro .pem sigue prohibido."""
    relative = path.relative_to(dist_root)
    if relative.name.lower() == "cacert.pem" and "certifi" in (
        p.lower() for p in relative.parts[:-1]
    ):
        return None
    for part in relative.parts[:-1] if path.suffix else relative.parts:
        if part.lower() in FORBIDDEN_DIR_NAMES:
            return f"directorio prohibido '{part}'"
    name = relative.name.lower()
    for pattern in FORBIDDEN_FILE_PATTERNS:
        if fnmatch.fnmatch(name, pattern):
            return f"patrón prohibido '{pattern}'"
    if "persona" in (p.lower() for p in relative.parts[:-1]):
        parts = tuple(p.lower() for p in relative.parts)
        if "factory" not in parts:
            return "contenido de persona fuera de la fábrica"
    return None


def version_del_repo() -> str:
    """Versión de la única fuente de verdad, SIN importar el paquete (el
    inspector puede correr desde cualquier intérprete)."""
    text = (REPO / "src" / "asuna" / "__init__.py").read_text(encoding="utf-8")
    match = re.search(r'__version__\s*=\s*"([^"]+)"', text)
    if match is None:
        raise RuntimeError("No se encontró __version__ en asuna/__init__.py")
    return match.group(1)


def frame_png_256() -> bytes:
    """Bytes EXACTOS del frame PNG de 256 px dentro del asuna.ico canónico."""
    ico = (
        REPO / "src" / "asuna" / "interfaces" / "desktop" / "assets" / "asuna.ico"
    ).read_bytes()
    count = struct.unpack_from("<H", ico, 4)[0]
    for index in range(count):
        width, _h, _c, _r, _p, _b, length, offset = struct.unpack_from(
            "<BBBBHHII", ico, 6 + 16 * index
        )
        if width == 0:  # 0 = 256 px
            return ico[offset : offset + length]
    raise RuntimeError("El asuna.ico canónico no tiene frame de 256 px")


def _entorno_desechable(base: Path) -> dict[str, str]:
    env = {
        name: value
        for name, value in os.environ.items()
        if not name.startswith("ASUNA_")
    }
    local = base / "localappdata"
    roaming = base / "appdata"
    local.mkdir(parents=True, exist_ok=True)
    roaming.mkdir(parents=True, exist_ok=True)
    env["LOCALAPPDATA"] = str(local)
    env["APPDATA"] = str(roaming)
    return env


def _lanzar(exe: Path, arg: str, env: dict[str, str]) -> tuple[int, str]:
    result = subprocess.run(
        [str(exe), arg],
        capture_output=True,
        text=True,
        cwd=str(exe.parent),
        env=env,
        timeout=180,
    )
    return result.returncode, result.stdout


def _instantanea(root: Path) -> set[str]:
    return {str(p.relative_to(root)) for p in root.rglob("*")}


def inspeccionar(dist: Path, *, lanzar: bool = True) -> list[str]:
    """Devuelve la lista de problemas encontrados (vacía = build aprobado)."""
    problemas: list[str] = []
    gui = dist / "ASUNA.exe"
    consola = dist / "asuna-consola.exe"

    # 1. Ejecutables presentes.
    for exe in (gui, consola):
        if not exe.is_file():
            problemas.append(f"falta el ejecutable {exe.name}")
    if problemas:
        return problemas

    # 2. Archivos prohibidos por nombre + 3. contenido sin credenciales.
    total = 0
    for path in dist.rglob("*"):
        if not path.is_file():
            continue
        total += 1
        motivo = es_prohibido(path, dist)
        if motivo is not None:
            problemas.append(f"{path.relative_to(dist)}: {motivo}")
        relativa = path.relative_to(dist).as_posix()
        # cacert.pem no dispara estos patrones (certificados públicos); las
        # únicas excepciones de dist son las constantes del parser TLS de Qt.
        problemas.extend(credenciales_en_dist(relativa, path.read_bytes()))
    print(f"Archivos inspeccionados: {total}")

    # 3. Icono embebido en ambos ejecutables.
    frame = frame_png_256()
    for exe in (gui, consola):
        if frame not in exe.read_bytes():
            problemas.append(f"{exe.name}: el icono de 256 px no está embebido")

    version = version_del_repo()
    if lanzar:
        with tempfile.TemporaryDirectory(prefix="asuna-verif-") as tmp:
            base = Path(tmp)
            env = _entorno_desechable(base)
            antes = _instantanea(dist)

            # 4. Lanzamiento no interactivo seguro.
            code, out = _lanzar(consola, "--version", env)
            if code != 0 or out.strip() != f"ASUNA {version}":
                problemas.append(
                    f"asuna-consola --version: código {code}, salida {out!r}"
                )
            code, out = _lanzar(consola, "--help", env)
            if code != 0 or "asuna" not in out:
                problemas.append(f"asuna-consola --help: código {code}")
            code, _out = _lanzar(gui, "--version", env)
            if code != 0:
                problemas.append(f"ASUNA.exe --version: código {code}")
            code, _out = _lanzar(gui, "--help", env)
            if code != 0:
                problemas.append(f"ASUNA.exe --help: código {code}")

            # Nada creado: ni en LOCALAPPDATA/APPDATA desechables ni en dist.
            for slot in ("localappdata", "appdata"):
                residuos = list((base / slot).rglob("*"))
                if residuos:
                    problemas.append(
                        f"{slot} desechable con residuos: {residuos[:3]}"
                    )
            if _instantanea(dist) != antes:
                problemas.append("el onedir cambió al lanzar --version/--help")

            # 5. Desde una ruta con espacios y Unicode (copia íntegra).
            espacios = base / "ASUNA con espacios ñá"
            shutil.copytree(dist, espacios)
            code, out = _lanzar(
                espacios / "asuna-consola.exe", "--version", env
            )
            if code != 0 or out.strip() != f"ASUNA {version}":
                problemas.append(
                    f"--version desde ruta con espacios: código {code}, {out!r}"
                )
            code, _out = _lanzar(espacios / "ASUNA.exe", "--version", env)
            if code != 0:
                problemas.append(
                    f"ASUNA.exe --version desde ruta con espacios: código {code}"
                )

        # 6. Sin procesos huérfanos (Windows).
        if os.name == "nt":
            listado = subprocess.run(
                ["tasklist", "/FI", "IMAGENAME eq ASUNA.exe"],
                capture_output=True,
                text=True,
                timeout=60,
            ).stdout
            if "ASUNA.exe" in listado:
                problemas.append("quedó un proceso ASUNA.exe huérfano")

    return problemas


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--dist",
        default=str(
            Path(os.environ.get("USERPROFILE", str(Path.home())))
            / "ASUNA_BUILD_C10_6"
            / "dist"
            / "ASUNA"
        ),
    )
    parser.add_argument("--sin-lanzar", action="store_true")
    args = parser.parse_args(argv)

    dist = Path(args.dist)
    problemas = inspeccionar(dist, lanzar=not args.sin_lanzar)
    problemas += inspeccionar_fuentes(REPO)
    for exe_name in ("ASUNA.exe", "asuna-consola.exe"):
        exe = dist / exe_name
        if exe.is_file():
            digest = hashlib.sha256(exe.read_bytes()).hexdigest()
            print(f"{exe_name}: {exe.stat().st_size} bytes SHA256={digest}")

    # 7. Versiones diferenciadas (contratos observables distintos y honestos).
    version = version_del_repo()
    print("\nVERSIONES:")
    gui = dist / "ASUNA.exe"
    consola = dist / "asuna-consola.exe"
    if consola.is_file():
        pe_consola = version_pe(consola.read_bytes())
        if not args.sin_lanzar:
            with tempfile.TemporaryDirectory(prefix="asuna-ver-") as tmp:
                _code, out = _lanzar(
                    consola, "--version", _entorno_desechable(Path(tmp))
                )
            print(f"- CLI observable (asuna-consola --version): {out.strip()}")
        print(f"- PE consola (VS_VERSION_INFO): {pe_consola}")
        if pe_consola != version:
            problemas.append(f"PE de asuna-consola.exe: {pe_consola} != {version}")
    if gui.is_file():
        pe_gui = version_pe(gui.read_bytes())
        print(
            f"- PE GUI (VS_VERSION_INFO): {pe_gui} "
            "(console=False: su --version no imprime de forma visible)"
        )
        if pe_gui != version:
            problemas.append(f"PE de ASUNA.exe: {pe_gui} != {version}")
    tooltip_ok = tooltip_ui_versionado(REPO)
    print(
        "- UI visible (tooltip de bandeja desde asuna.__version__): "
        f"{'presente en la fuente' if tooltip_ok else 'AUSENTE'}"
    )
    if not tooltip_ok:
        problemas.append("el tooltip de la bandeja no reporta la versión")

    if problemas:
        print("\nPROBLEMAS:")
        for item in problemas:
            print(f"- {item}")
        return 1
    print("\nBuild APROBADO: sin secretos, sin datos, ejecutables sanos.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
