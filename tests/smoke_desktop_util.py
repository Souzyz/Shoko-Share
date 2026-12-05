"""Infraestructura COMPARTIDA de los smokes reales de Desktop (C10.7).

No es un archivo de pruebas (pytest no lo recolecta). Reglas comunes:

- DOBLE CANDADO: además del marker `desktop_smoke` (deseleccionado por
  `addopts`), cada smoke exige `ASUNA_SMOKE_CONFIRM=1`, comprobado EN EL
  MOMENTO DE EJECUTAR el smoke (no queda congelado al importar). El fixture
  `clean_asuna_env` conserva ÚNICAMENTE las variables de control para las
  pruebas marcadas `desktop_smoke`; toda otra ASUNA_* se elimina igual.
- El ejecutable llega por RUTA EXPLÍCITA (`ASUNA_SMOKE_EXE` = onedir) MÁS el
  PIN del artefacto aprobado (`ASUNA_SMOKE_MANIFEST_SHA256` = SHA-256 del
  manifiesto). Primero se verifica el hash del manifiesto contra el pin,
  luego su esquema (commit, versión, nombres, hashes con tipos correctos) y
  después los SHA-256 de ambos EXE. JSON roto, campos ausentes, tipos
  inválidos o manifiesto distinto ⇒ FALLO CERRADO con mensajes seguros.
- Solo perfiles/bases/claves DESECHABLES: `LOCALAPPDATA`/`APPDATA` apuntan a
  carpetas temporales, la clave maestra es generada al vuelo y el backend de
  avisos es `console`. JAMÁS se usan `%LOCALAPPDATA%\\ASUNA`, `C:\\ASUNA\\data`,
  `.env`, la Persona ni los recuerdos reales del usuario.
- ENTORNO DEL HIJO: el ejecutable congelado recibe un entorno equivalente al
  de un lanzamiento NORMAL de Windows (copia real, con PATH/SystemRoot/TEMP)
  menos una denylist cerrada de decisiones del runner (`ASUNA_*`, `QT_*`,
  `PYTEST_*`, `PYTHON{PATH,HOME,UTF8,IOENCODING}`). Heredar
  `QT_QPA_PLATFORM=offscreen` de la suite hacía que la app arrancara bien
  pero SIN dibujar jamás una ventana, y los checklists humanos eran
  imposibles.
- Timeouts FINITOS en toda espera; limpieza en `finally` con terminación del
  árbol de procesos; la evidencia es SEGURA (conteos y tamaños, jamás
  contenido descifrado).
- CAPTURA DE SALIDA: los ejecutables congelados escriben en la ANSI del
  sistema cuando su salida está redirigida a un pipe. `correr_consola`
  captura BYTES y decodifica DESPUÉS, de forma estricta y con la
  codificación real de la plataforma. Jamás se pide a `subprocess` que
  decodifique en su hilo lector: ahí el fallo aparecía como
  `UnicodeDecodeError` interno, dejaba `stdout` en `None` y provocaba un
  `TypeError` en la aserción del smoke.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import locale
import os
import re
import socket
import sqlite3
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

import pytest

CONFIRM_VAR = "ASUNA_SMOKE_CONFIRM"
EXE_VAR = "ASUNA_SMOKE_EXE"
PIN_VAR = "ASUNA_SMOKE_MANIFEST_SHA256"

# Instrucción CANÓNICA del cierre real. El diagnóstico del cierre C10.7
# demostró que ✕ / Alt+F4 / «Cerrar ventana» de la barra de tareas OCULTAN a
# la bandeja por diseño (el proceso sigue vivo): un checklist ambiguo produce
# «no-cierres» falsos. Todo paso de cierre de la matriz usa ESTE texto.
CIERRE_REAL = (
    "CIERRE REAL: área de notificación (junto al reloj) → «^» si el icono "
    "está oculto → clic derecho en el icono de Shoko → menú OSCURO que dice "
    "exactamente «Abrir Shoko» y «Cerrar Shoko» → elige «Cerrar Shoko». "
    "OJO: ✕, Alt+F4 y «Cerrar ventana» de la barra de tareas NO cierran: "
    "OCULTAN a la bandeja y el proceso sigue vivo."
)

TIMEOUT_ARRANQUE = 180  # s: el exe congelado abre base y ventana
TIMEOUT_HUMANO = 300    # s: margen para un paso manual del checklist
TIMEOUT_CIERRE = 120    # s: cierre coordinado
TIMEOUT_CONSOLA = 180   # s: cualquier comando de asuna-consola

_HEX64 = re.compile(r"[0-9a-fA-F]{64}")
_HEX40 = re.compile(r"[0-9a-fA-F]{40}")
_VERSION = re.compile(r"\d+\.\d+\.\d+")
_EJECUTABLES = ("ASUNA.exe", "asuna-consola.exe")


def confirmado(environ: dict[str, str] | None = None) -> bool:
    """¿El operador confirmó los smokes reales? Se evalúa EN RUNTIME (el
    fixture de aislamiento conserva las variables de control para pruebas
    `desktop_smoke`); PURA sobre `environ`."""
    env = os.environ if environ is None else environ
    return env.get(CONFIRM_VAR) == "1"


def requiere_doble_candado(environ: dict[str, str] | None = None) -> None:
    """Primer enunciado de TODO smoke: sin confirmación explícita EN ESTE
    MOMENTO, se salta antes de cualquier efecto (nada queda congelado del
    import: cambiar la variable después del import se respeta)."""
    if not confirmado(environ):
        pytest.skip(
            "smoke real NO confirmado: exporta ASUNA_SMOKE_CONFIRM=1 además "
            "de seleccionar -m desktop_smoke (doble candado)"
        )


def validar_manifiesto(data: bytes, pin_sha256: str) -> tuple[dict | None, list[str]]:
    """Valida el manifiesto ANTES de confiar en su contenido: primero el
    SHA-256 completo contra el pin explícito del artefacto aprobado, luego
    JSON y esquema (commit, versión, nombres y hashes con tipos correctos).
    Mensajes SEGUROS: jamás vuelcan el contenido. PURA y testeable."""
    problemas: list[str] = []
    real = hashlib.sha256(data).hexdigest()
    if real != pin_sha256.strip().lower():
        return None, ["el manifiesto NO coincide con el pin aprobado"]
    try:
        manifiesto = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None, ["manifiesto ilegible (JSON roto)"]
    if not isinstance(manifiesto, dict):
        return None, ["manifiesto con estructura inesperada"]
    commit = manifiesto.get("commit")
    if not isinstance(commit, str) or not _HEX40.fullmatch(commit):
        problemas.append("manifiesto sin commit válido")
    version = manifiesto.get("version")
    if not isinstance(version, str) or not _VERSION.fullmatch(version):
        problemas.append("manifiesto sin versión válida")
    ejecutables = manifiesto.get("ejecutables")
    if not isinstance(ejecutables, dict):
        problemas.append("manifiesto sin ejecutables")
        return None, problemas
    for nombre in _EJECUTABLES:
        entrada = ejecutables.get(nombre)
        if not isinstance(entrada, dict):
            problemas.append(f"manifiesto sin entrada de {nombre}")
            continue
        if not isinstance(entrada.get("bytes"), int):
            problemas.append(f"manifiesto con bytes inválidos de {nombre}")
        digest = entrada.get("sha256")
        if not isinstance(digest, str) or not _HEX64.fullmatch(digest):
            problemas.append(f"manifiesto con hash inválido de {nombre}")
    if problemas:
        return None, problemas
    return manifiesto, []


def validar_onedir(onedir: Path, *, pin_sha256: str) -> list[str]:
    """Problemas que impiden usar `onedir` como build APROBADO: ejecutables
    presentes, manifiesto anclado al PIN y hashes de ambos EXE coincidentes.
    Testeable con fakes; lista vacía = onedir válido."""
    problemas: list[str] = []
    for nombre in _EJECUTABLES:
        if not (onedir / nombre).is_file():
            problemas.append(f"falta {nombre}")
    manifiesto_path = onedir.parent.parent / "manifiesto_build.json"
    if not manifiesto_path.is_file():
        problemas.append("falta manifiesto_build.json junto al build")
    if problemas:
        return problemas
    manifiesto, problemas = validar_manifiesto(
        manifiesto_path.read_bytes(), pin_sha256
    )
    if problemas:
        return problemas
    assert manifiesto is not None
    for nombre in _EJECUTABLES:
        esperado = manifiesto["ejecutables"][nombre]["sha256"].lower()
        real = hashlib.sha256((onedir / nombre).read_bytes()).hexdigest()
        if real != esperado:
            problemas.append(f"{nombre} no coincide con el manifiesto")
    return problemas


def onedir_auditado(environ: dict[str, str] | None = None) -> Path:
    """Ruta del onedir APROBADO o fallo CERRADO. Exige la ruta explícita
    (`ASUNA_SMOKE_EXE`) Y el pin del manifiesto
    (`ASUNA_SMOKE_MANIFEST_SHA256`); ambos se leen EN RUNTIME."""
    env = os.environ if environ is None else environ
    declarado = env.get(EXE_VAR, "").strip()
    if not declarado:
        pytest.fail(
            f"falta {EXE_VAR}: los smokes exigen la ruta explícita del onedir "
            "del build aprobado (fail-closed)"
        )
    pin = env.get(PIN_VAR, "").strip()
    if not _HEX64.fullmatch(pin or ""):
        pytest.fail(
            f"falta {PIN_VAR}: los smokes exigen el pin SHA-256 del "
            "manifiesto aprobado (fail-closed)"
        )
    onedir = Path(declarado)
    problemas = validar_onedir(onedir, pin_sha256=pin)
    if problemas:
        pytest.fail(
            "el onedir declarado NO es el build aprobado: "
            + "; ".join(problemas)
        )
    return onedir


# Variables del proceso pytest que JAMÁS debe heredar el ejecutable
# congelado: son decisiones del runner, no de un lanzamiento normal de
# Windows. `QT_*` es la que rompía la matriz — `conftest` fija
# `QT_QPA_PLATFORM=offscreen` para la suite headless y el hijo arrancaba con
# el plugin sin pantalla: la app funcionaba pero NUNCA dibujaba ventana.
PREFIJOS_HEREDADOS_PROHIBIDOS = ("ASUNA_", "QT_", "PYTEST_")
NOMBRES_HEREDADOS_PROHIBIDOS = (
    "PYTHONPATH",
    "PYTHONHOME",
    "PYTHONUTF8",
    "PYTHONIOENCODING",
)


def _hereda(nombre: str) -> bool:
    """¿Esta variable del padre puede pasar al hijo? DENYLIST cerrada sobre
    una COPIA del entorno real: nada de allowlist mínima (rompería PATH,
    SystemRoot, la carga de DLLs o PowerShell). PURA."""
    if nombre in NOMBRES_HEREDADOS_PROHIBIDOS:
        return False
    return not nombre.startswith(PREFIJOS_HEREDADOS_PROHIBIDOS)


def entorno_hijo_limpio(environ: dict[str, str]) -> dict[str, str]:
    """Copia del entorno del padre SIN las decisiones del proceso pytest.
    PURA: no toca `os.environ` y devuelve un diccionario independiente."""
    return {
        nombre: valor for nombre, valor in environ.items() if _hereda(nombre)
    }


def entorno_desechable(base: Path) -> dict[str, str]:
    """Entorno del PROCESO HIJO equivalente a un lanzamiento NORMAL de
    Windows (PATH, SystemRoot, TEMP… se conservan) más SOLO la configuración
    desechable explícita del smoke: `LOCALAPPDATA`/`APPDATA` temporales,
    clave maestra generada al vuelo (jamás la real), avisos por consola
    (jamás toast) y proveedor `fake`. Ninguna decisión del runner de pruebas
    (`ASUNA_*`, `QT_*`, `PYTEST_*`, `PYTHON{PATH,HOME,UTF8,IOENCODING}`) se
    hereda. `os.environ` queda intacto."""
    from cryptography.fernet import Fernet

    env = entorno_hijo_limpio(dict(os.environ))
    local = base / "localappdata"
    roaming = base / "appdata"
    local.mkdir(parents=True, exist_ok=True)
    roaming.mkdir(parents=True, exist_ok=True)
    env["LOCALAPPDATA"] = str(local)
    env["APPDATA"] = str(roaming)
    env["ASUNA_MASTER_KEY"] = Fernet.generate_key().decode("ascii")
    env["ASUNA_NOTIFICATIONS__BACKEND"] = "console"
    # Proveedor EXPLÍCITO de prueba: determinista, sin red y sin gasto (el
    # smoke offline lo sobreescribe DESPUÉS con `local` + endpoint loopback
    # cerrado; el filtrado no puede impedir ese override tipado).
    env["ASUNA_LLM__PROVIDER"] = "fake"
    return env


@contextlib.contextmanager
def endpoint_loopback_cerrado():
    """Puerto loopback CONTROLADO POR EL SMOKE que rechaza conexiones de
    forma determinista: el socket queda ligado SIN listen() durante todo el
    with, así el puerto está reservado (nadie más puede tomarlo) y todo
    connect() real recibe rechazo. No depende de que Ollama esté apagado ni
    de adivinar un puerto libre."""
    reserva = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        reserva.bind(("127.0.0.1", 0))
        puerto = reserva.getsockname()[1]
        yield puerto
    finally:
        reserva.close()


def perfil_datos(env: dict[str, str]) -> Path:
    """Carpeta de datos del perfil DESECHABLE (modo instalado)."""
    return Path(env["LOCALAPPDATA"]) / "ASUNA" / "data"


def lanzar_gui(onedir: Path, env: dict[str, str]) -> subprocess.Popen:
    return subprocess.Popen(
        [str(onedir / "ASUNA.exe")], cwd=str(onedir), env=env
    )


class SalidaIlegibleError(RuntimeError):
    """La salida del ejecutable no pudo decodificarse con la codificación
    esperada. El mensaje identifica el flujo (`stdout`/`stderr`) y JAMÁS
    incluye los bytes crudos ni el contenido (podría llevar datos)."""


@dataclass(frozen=True)
class ResultadoConsola:
    """Resultado de `correr_consola` con `stdout`/`stderr` SIEMPRE `str`
    (nunca `None`), conservando args, returncode y el timeout aplicado."""

    args: list[str]
    returncode: int
    stdout: str
    stderr: str
    timeout: float


def codificacion_consola(sistema: str = os.name) -> str:
    """Codificación con la que un ejecutable de consola de Windows escribe
    cuando su salida está REDIRIGIDA a un pipe: la ANSI del sistema
    (`locale.getencoding()`, p. ej. cp1252), independiente de `chcp`,
    `PYTHONUTF8` y `PYTHONIOENCODING` del proceso padre —que solo afectan a
    Python, no al hijo congelado—. Fuera de Windows: UTF-8. PURA."""
    if sistema == "nt":
        return locale.getencoding()
    return "utf-8"


def decodificar_salida(datos: bytes, flujo: str, *, codificacion: str) -> str:
    """Decodifica ESTRICTAMENTE (sin `replace`, sin `ignore`, sin probar
    codificaciones alternativas ni fallback silencioso). Ante bytes
    inválidos falla cerrado con un error SEGURO que solo nombra el flujo y
    la codificación. PURA."""
    if datos is None:  # defensa: nunca debe llegar None desde bytes-mode
        return ""
    try:
        return datos.decode(codificacion)
    except UnicodeDecodeError as error:
        raise SalidaIlegibleError(
            f"No se pudo decodificar {flujo} del ejecutable con "
            f"{codificacion}; el contenido no se muestra por seguridad."
        ) from None


def correr_consola(
    onedir: Path,
    args: list[str],
    env: dict[str, str],
    timeout: float = TIMEOUT_CONSOLA,
) -> ResultadoConsola:
    """Ejecuta `asuna-consola.exe` capturando BYTES: `subprocess` no decodifica
    en su hilo lector (ahí el fallo salía como `UnicodeDecodeError` dentro de
    `_readerthread`, dejando `stdout` en `None` y un `TypeError` posterior en
    la aserción). La decodificación ocurre DESPUÉS de que el proceso termina,
    con la codificación real de la plataforma y de forma estricta."""
    argv = [str(onedir / "asuna-consola.exe"), *args]
    completado = subprocess.run(
        argv,
        cwd=str(onedir),
        env=env,
        capture_output=True,  # BYTES: sin modo texto ni encoding= aquí
        timeout=timeout,
    )
    codificacion = codificacion_consola()
    return ResultadoConsola(
        args=argv,
        returncode=completado.returncode,
        stdout=decodificar_salida(
            completado.stdout, "stdout", codificacion=codificacion
        ),
        stderr=decodificar_salida(
            completado.stderr, "stderr", codificacion=codificacion
        ),
        timeout=timeout,
    )


def terminar_arbol(proc: subprocess.Popen | None) -> None:
    """Limpieza de `finally`: termina el árbol completo del proceso si sigue
    vivo (taskkill /T /F en Windows; kill directo en POSIX)."""
    if proc is None or proc.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
            capture_output=True,
            timeout=60,
        )
    else:
        proc.kill()
    try:
        proc.wait(timeout=30)
    except subprocess.TimeoutExpired:  # pragma: no cover - último recurso
        pass


def esperar(condicion, timeout: float, descripcion: str) -> None:  # noqa: ANN001
    """Espera FINITA de una condición; al agotarse, el smoke falla con la
    descripción (sin rutas privadas en el mensaje)."""
    limite = time.monotonic() + timeout
    while time.monotonic() < limite:
        if condicion():
            return
        time.sleep(0.5)
    pytest.fail(f"timeout ({timeout:.0f}s) esperando: {descripcion}")


def contar_filas(db: Path, tabla: str) -> int:
    """Evidencia SEGURA: cuenta filas SIN descifrar contenido. Abre la base
    en solo-lectura; si la tabla no existe devuelve 0."""
    uri = f"file:{db.as_posix()}?mode=ro"
    with sqlite3.connect(uri, uri=True, timeout=10) as conexion:
        existe = conexion.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
            (tabla,),
        ).fetchone()
        if existe is None:
            return 0
        (n,) = conexion.execute(
            f"SELECT COUNT(*) FROM {tabla}"  # noqa: S608 - nombre validado arriba
        ).fetchone()
        return int(n)


def checklist(titulo: str, pasos: list[str]) -> None:
    """Imprime el guion humano del smoke (correr con `pytest -s`)."""
    print(f"\n=== SMOKE MANUAL: {titulo} ===")
    for numero, paso in enumerate(pasos, start=1):
        print(f"  {numero}. {paso}")
    print("=" * 40)
